# llm-gateway

A small HTTP service that sits between your apps and the Claude API. Apps get their own keys, and the gateway controls what they can spend.

- **Keys, rate limits and daily budgets** for each client
- **Fallback:** tries the next model when one is overloaded, failing or timing out
- **Caching:** repeated identical requests are free
- **Cost tracking** per client and model, stored in SQLite

## Quick start

Requires Python 3.11 or later.

```bash
git clone https://github.com/cleverpony329-devcom/llm-gateway.git
cd llm-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

cp gateway.example.toml gateway.toml
llm-gateway new-key        # put the hash in gateway.toml, keep the key for the client
ant auth login             # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
llm-gateway serve
```

```bash
curl http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer $GATEWAY_KEY" -H 'Content-Type: application/json' \
  -d '{"messages": [{"role": "user", "content": "Explain token buckets in one sentence."}]}'
```

## API

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat` | Send `messages`, with optional `route`, `system`, `max_tokens` and `cache` |
| `GET /v1/usage` | The caller's own usage and budget for today (UTC) |
| `GET /health` | Health check, no key needed |

| Status | Meaning |
|---|---|
| 401 | Missing or unknown key |
| 402 | The request could go over today's budget |
| 429 | Rate limit reached; see `Retry-After` |
| 502 | No model in the route could answer |

Check `stop_reason` in the response: `max_tokens` means the answer was cut off, and `refusal` means the model declined.

## Design decisions

- **Budgets are reserved up front.** Each request first holds the most it could cost, then records the actual cost. Without this, parallel requests could all pass the check and overspend together. A request may be refused while a little budget remains.
- **Cached answers are private to each client,** and incomplete answers are never cached.
- **Fallback only happens when it can help.** Invalid requests and credential problems fail at once instead of being repeated on another model.
- **Only key hashes are stored,** and provider error details are logged as types, not passed to clients.

## Limitations

- Run one process. Limits, reservations and the cache are in memory; several processes would need a shared store such as Redis.
- No streaming, tools or images.
- Input size is estimated before a request is sent, so a budget can be exceeded slightly in unusual cases.
- A request that times out may still be billed by the provider, and the gateway can't see that cost.
- Prices come from your config file and must be kept up to date.
- Serve it over HTTPS, for example behind a reverse proxy, before using it across a network.

## Development

```bash
ruff check .
pytest   # uses a fake Claude API; no key or network needed
```

It has been tested against a simulated API, not yet under real traffic.

## License

MIT
