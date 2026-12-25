"""The gateway's HTTP API."""

# No "from __future__ import annotations" here: FastAPI couldn't resolve the
# annotations that refer to names defined inside create_app.

import hashlib
import logging
import math
from typing import Annotated, Any, Literal

import anthropic
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .config import Config, Route, hash_key
from .limits import Cache, Ledger, RateLimiter

log = logging.getLogger(__name__)


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    route: str = "default"
    system: str = ""
    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(default=16_000, ge=1, le=16_000)  # includes thinking
    cache: bool = True


class ChatResponse(BaseModel):
    text: str
    model: str
    stop_reason: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cached: bool = False


def _should_try_next(exc: anthropic.APIError) -> bool:
    """Another model may help with overload, outages, timeouts and per-model rate limits."""
    if isinstance(exc, anthropic.APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return isinstance(exc, anthropic.APIConnectionError)  # includes timeouts


def create_app(
    config: Config,
    ledger: Ledger,
    anthropic_client: anthropic.AsyncAnthropic | None = None,
    limiter: RateLimiter | None = None,
) -> FastAPI:
    app = FastAPI(title="LLM gateway")
    upstream = anthropic_client or anthropic.AsyncAnthropic(
        timeout=config.timeout_seconds, max_retries=1
    )
    limiter = limiter or RateLimiter()
    cache = Cache(config.cache_seconds, config.cache_entries)
    names = {client.key_sha256: name for name, client in config.clients.items()}

    async def authenticate(
        header: Annotated[
            HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
        ],
    ) -> str:
        name = names.get(hash_key(header.credentials)) if header else None
        if name is None:
            raise HTTPException(401, "Missing or unknown key", {"WWW-Authenticate": "Bearer"})
        return name

    Caller = Annotated[str, Depends(authenticate)]

    async def call(route: Route, body: ChatRequest) -> tuple[str, anthropic.types.Message]:
        """Return the first successful response, trying the route's models in order."""
        options: dict[str, Any] = {"system": body.system} if body.system else {}
        for position, model in enumerate(route.models, 1):
            try:
                return model, await upstream.messages.create(
                    model=model,
                    max_tokens=body.max_tokens,
                    messages=[message.model_dump() for message in body.messages],
                    output_config={"effort": route.effort},
                    **options,
                )
            except anthropic.BadRequestError as exc:
                raise HTTPException(400, "The model rejected this request") from exc
            except anthropic.APIError as exc:
                log.warning("%s failed: %s", model, type(exc).__name__)
                if not _should_try_next(exc) or position == len(route.models):
                    raise HTTPException(502, "No model could answer") from exc
        raise AssertionError("a route always has a model")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/usage")
    async def usage(caller: Caller) -> dict[str, Any]:
        """The caller's own usage today (UTC)."""
        return {
            "spent_usd": ledger.spent(caller) / 1e6,
            "budget_usd": config.clients[caller].daily_budget_usd,
            "models": ledger.usage(caller),
        }

    @app.post("/v1/chat")
    async def chat(body: ChatRequest, caller: Caller) -> ChatResponse:
        client = config.clients[caller]
        if wait := limiter.wait_seconds(caller, client.requests_per_minute):
            headers = {"Retry-After": str(math.ceil(wait))}
            raise HTTPException(429, "Too many requests", headers)
        route = config.routes.get(body.route)
        if route is None:
            raise HTTPException(404, "Unknown route")

        # The caller is part of the key, so one client never sees another's answers.
        content = f"{caller}\n{body.model_dump_json(exclude={'cache'})}"
        key = hashlib.sha256(content.encode()).hexdigest()
        if body.cache and (hit := cache.get(key)):
            return hit.model_copy(update={"cached": True, "cost_usd": 0.0})

        # The exact input size isn't known yet. One token per two bytes is a high estimate.
        size = len(body.model_dump_json().encode()) // 2
        most = max(config.prices[model].cost(size, body.max_tokens) for model in route.models)
        if not ledger.reserve(caller, most, round(client.daily_budget_usd * 1e6)):
            raise HTTPException(402, "This request could exceed today's budget")
        try:
            model, message = await call(route, body)
            tokens = message.usage.input_tokens, message.usage.output_tokens
            cost = config.prices[model].cost(*tokens)
            ledger.record(caller, model, *tokens, cost)
        finally:
            ledger.release(caller, most)

        response = ChatResponse(
            text="".join(block.text for block in message.content if block.type == "text"),
            model=model,
            stop_reason=message.stop_reason or "unknown",
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            cost_usd=cost / 1e6,
        )
        if body.cache and config.cache_seconds and message.stop_reason == "end_turn":
            cache.put(key, response)
        return response

    return app
