"""Command line: llm-gateway serve | new-key."""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

from pydantic import ValidationError

from .config import hash_key, load_config
from .limits import Ledger


def main() -> None:
    parser = argparse.ArgumentParser(prog="llm-gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new-key", help="create a client key and its hash")
    serve = commands.add_parser("serve", help="run the gateway")
    serve.add_argument("--config", type=Path, default=Path("gateway.toml"))
    serve.add_argument("--usage-db", type=Path, default=Path("usage.sqlite3"))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    if args.command == "new-key":
        key = f"gw_{secrets.token_urlsafe(32)}"
        print(f"Give this to the client (shown once): {key}")
        print(f'Put this in gateway.toml:              key_sha256 = "{hash_key(key)}"')
        return

    try:
        config = load_config(args.config)
    except (OSError, ValueError, ValidationError) as exc:
        sys.exit(f"error in {args.config}: {exc}")

    import uvicorn

    from .app import create_app

    # One worker only: limits, reservations and the cache live in this process.
    uvicorn.run(create_app(config, Ledger(args.usage_db)), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
