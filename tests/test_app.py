import json
from pathlib import Path

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from llm_gateway.app import create_app
from llm_gateway.config import Config, hash_key, load_config
from llm_gateway.limits import Ledger

BODY = {"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1000}


def make_config(**client):
    limits = {"requests_per_minute": 100, "daily_budget_usd": 1.0} | client
    return Config.model_validate(
        {
            "clients": {
                "one": {"key_sha256": hash_key("key-1"), **limits},
                "two": {"key_sha256": hash_key("key-2"), **limits},
            },
            "routes": {"default": {"models": ["big", "small"]}},
            "prices": {"big": {"input": 4, "output": 20}, "small": {"input": 2, "output": 10}},
        }
    )


class Upstream:
    """A fake Claude API behind the real SDK. failures maps a model to a status code."""

    def __init__(self, failures=None, stop_reason="end_turn"):
        self.failures, self.stop_reason, self.models = failures or {}, stop_reason, []

    def __call__(self, request):
        model = json.loads(request.content)["model"]
        self.models.append(model)
        status = self.failures.get(model)
        if status == "timeout":
            raise httpx2.ReadTimeout("slow")
        if status:
            error = {"type": "error", "error": {"type": "api_error", "message": "secret"}}
            return httpx2.Response(status, json=error)
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "Hello"}],
                "stop_reason": self.stop_reason,
                "stop_sequence": None,
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        )


@pytest.fixture
def gateway(tmp_path):
    def make(upstream, key="key-1", **client):
        sdk = anthropic.AsyncAnthropic(
            api_key="test",
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=httpx2.MockTransport(upstream)
            ),
        )
        app = create_app(make_config(**client), Ledger(tmp_path / "usage.db"), sdk)
        return TestClient(app, headers={"Authorization": f"Bearer {key}"})

    return make


def test_answers_and_records_cost(gateway):
    client = gateway(Upstream())
    result = client.post("/v1/chat", json=BODY).json()
    assert (result["text"], result["model"], result["cached"]) == ("Hello", "big", False)
    assert result["cost_usd"] == pytest.approx(0.0014)  # 100 * $4/M + 50 * $20/M
    usage = client.get("/v1/usage").json()
    assert usage["spent_usd"] == pytest.approx(0.0014)
    assert usage["models"][0]["requests"] == 1


def test_requires_a_known_key(gateway):
    client = gateway(Upstream(), key="wrong")
    assert client.post("/v1/chat", json=BODY).status_code == 401
    del client.headers["Authorization"]
    assert client.get("/v1/usage").status_code == 401
    assert client.get("/health").status_code == 200


def test_cache_is_free_private_and_optional(gateway):
    upstream = Upstream()
    client = gateway(upstream)
    client.post("/v1/chat", json=BODY)
    again = client.post("/v1/chat", json=BODY).json()
    assert again["cached"] and again["cost_usd"] == 0
    assert len(upstream.models) == 1
    client.post("/v1/chat", json=BODY | {"cache": False})
    assert len(upstream.models) == 2
    client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer key-2"})
    assert len(upstream.models) == 3


def test_incomplete_answers_are_not_cached(gateway):
    upstream = Upstream(stop_reason="max_tokens")
    client = gateway(upstream)
    for _ in range(2):
        assert client.post("/v1/chat", json=BODY).json()["stop_reason"] == "max_tokens"
    assert len(upstream.models) == 2


@pytest.mark.parametrize("failure", [429, 500, 529, "timeout"])
def test_falls_back_to_the_next_model(gateway, failure):
    upstream = Upstream({"big": failure})
    result = gateway(upstream).post("/v1/chat", json=BODY).json()
    assert result["model"] == "small"
    assert result["cost_usd"] == pytest.approx(0.0007)
    assert upstream.models == ["big", "small"]


@pytest.mark.parametrize(("failure", "status"), [(400, 400), (401, 502)])
def test_does_not_fall_back_when_it_cannot_help(gateway, failure, status):
    upstream = Upstream({"big": failure})
    response = gateway(upstream).post("/v1/chat", json=BODY)
    assert response.status_code == status and "secret" not in response.text
    assert upstream.models == ["big"]


def test_failed_requests_give_back_their_reservation(gateway):
    upstream = Upstream({"big": 500, "small": 500})
    client = gateway(upstream, daily_budget_usd=0.03)  # room for one reservation
    assert [client.post("/v1/chat", json=BODY).status_code for _ in range(3)] == [502] * 3


def test_rate_limit_and_budget(gateway):
    client = gateway(Upstream(), requests_per_minute=1)
    assert client.post("/v1/chat", json=BODY).status_code == 200
    limited = client.post("/v1/chat", json=BODY)
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0

    upstream = Upstream()
    assert gateway(upstream, daily_budget_usd=0.01).post("/v1/chat", json=BODY).status_code == 402
    assert upstream.models == []


def test_unknown_route(gateway):
    assert gateway(Upstream()).post("/v1/chat", json=BODY | {"route": "x"}).status_code == 404


def test_config(tmp_path):
    example = Path(__file__).parent.parent / "gateway.example.toml"
    assert load_config(example).routes["fast"].effort == "low"
    data = make_config().model_dump()
    data["prices"].pop("small")
    with pytest.raises(ValidationError, match="no price for: small"):
        Config.model_validate(data)
