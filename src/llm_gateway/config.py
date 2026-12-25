"""Load and check the TOML configuration."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Price(_Strict):
    """US dollars per million tokens, which equals micro-dollars per token."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        """Cost in micro-dollars."""
        return round(self.input * input_tokens + self.output * output_tokens)


class Client(_Strict):
    key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requests_per_minute: int = Field(gt=0)
    daily_budget_usd: float = Field(gt=0)


class Route(_Strict):
    models: tuple[str, ...] = Field(min_length=1)  # tried in order
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"


class Config(_Strict):
    clients: dict[str, Client] = Field(min_length=1)
    routes: dict[str, Route] = Field(min_length=1)
    prices: dict[str, Price]
    cache_seconds: int = Field(default=3600, ge=0)
    cache_entries: int = Field(default=1000, gt=0)
    timeout_seconds: float = Field(default=120, gt=0)

    @model_validator(mode="after")
    def _check(self) -> Config:
        used = {model for route in self.routes.values() for model in route.models}
        if missing := used - self.prices.keys():
            raise ValueError(f"no price for: {', '.join(sorted(missing))}")
        if len({client.key_sha256 for client in self.clients.values()}) != len(self.clients):
            raise ValueError("two clients share the same key")
        return self


def hash_key(key: str) -> str:
    # Keys are long and random, so a fast hash is enough; it isn't for passwords.
    return hashlib.sha256(key.encode()).hexdigest()


def load_config(path: Path) -> Config:
    return Config.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
