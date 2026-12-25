"""Rate limits, response cache and usage ledger.

Everything here runs on the server's single event loop and never awaits, so
each method is atomic without locks.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Clock = Callable[[], float]


class RateLimiter:
    """Token bucket: allows a burst up to the limit, then refills steadily."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}

    def wait_seconds(self, name: str, per_minute: int) -> float:
        """Take one token and return 0, or return the wait until one is available."""
        now = self._clock()
        tokens, updated = self._buckets.get(name, (float(per_minute), now))
        tokens = min(per_minute, tokens + (now - updated) * per_minute / 60)
        allowed = tokens >= 1
        self._buckets[name] = (tokens - 1 if allowed else tokens, now)
        return 0.0 if allowed else (1 - tokens) * 60 / per_minute


class Cache:
    """Least-recently-used cache whose entries expire."""

    def __init__(self, seconds: int, entries: int, clock: Clock = time.monotonic) -> None:
        self._seconds, self._entries, self._clock = seconds, entries, clock
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        item = self._items.get(key)
        if item is None:
            return None
        if self._clock() >= item[0]:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return item[1]

    def put(self, key: str, value: Any) -> None:
        self._items[key] = (self._clock() + self._seconds, value)
        self._items.move_to_end(key)
        while len(self._items) > self._entries:
            self._items.popitem(last=False)


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


class Ledger:
    """Daily usage per client and model, in integer micro-dollars."""

    def __init__(self, path: Path | str, today: Callable[[], str] = _today) -> None:
        self._today = today
        self._reserved: defaultdict[str, int] = defaultdict(int)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute(
            "create table if not exists usage (day text, client text, model text,"
            " requests int, input_tokens int, output_tokens int, cost int,"
            " primary key (day, client, model))"
        )

    def reserve(self, client: str, amount: int, budget: int) -> bool:
        """Hold the most a request could cost, so parallel requests can't overspend."""
        if self.spent(client) + self._reserved[client] + amount > budget:
            return False
        self._reserved[client] += amount
        return True

    def release(self, client: str, amount: int) -> None:
        self._reserved[client] -= amount

    def record(
        self, client: str, model: str, input_tokens: int, output_tokens: int, cost: int
    ) -> None:
        self._db.execute(
            "insert into usage values (?, ?, ?, 1, ?, ?, ?) on conflict do update set"
            " requests = requests + 1, input_tokens = input_tokens + excluded.input_tokens,"
            " output_tokens = output_tokens + excluded.output_tokens, cost = cost + excluded.cost",
            (self._today(), client, model, input_tokens, output_tokens, cost),
        )

    def spent(self, client: str) -> int:
        row = self._db.execute(
            "select coalesce(sum(cost), 0) from usage where day = ? and client = ?",
            (self._today(), client),
        ).fetchone()
        return row[0]

    def usage(self, client: str) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "select model, requests, input_tokens, output_tokens, cost from usage"
            " where day = ? and client = ? order by model",
            (self._today(), client),
        )
        names = ("model", "requests", "input_tokens", "output_tokens")
        return [dict(zip(names, row[:4], strict=True)) | {"cost_usd": row[4] / 1e6} for row in rows]
