"""PostgreSQL access: pool, migrations, JSON helpers, LISTEN/NOTIFY fan-out."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb, set_json_dumps
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

log = logging.getLogger("incident_agents.db")
MIGRATIONS = Path(__file__).parent / "migrations"


def _default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, set):
        return sorted(obj)
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=_default, separators=(",", ":"))


set_json_dumps(dumps)


def jsonb(obj: Any) -> Jsonb:
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    return Jsonb(obj)


async def create_pool(url: str, min_size: int = 1, max_size: int = 10, name: str = "incident-agents") -> AsyncConnectionPool:
    pool = AsyncConnectionPool(
        url, min_size=min_size, max_size=max_size, open=False, name=name, timeout=15.0,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open(wait=True, timeout=60)
    return pool


async def migrate(pool: AsyncConnectionPool) -> list[str]:
    applied: list[str] = []
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(4242001)")
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r["version"] for r in await (await conn.execute("SELECT version FROM schema_migrations")).fetchall()}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.stem in done:
                continue
            await conn.execute(path.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
            applied.append(path.stem)
    if applied:
        log.info("applied migrations %s", applied)
    return applied


class Notifier:
    """One LISTEN connection per process, fanned out to in-process waiters.

    Waiters subscribe to (channel, key); the payload of every notification is "key" or "key:extra".
    Notifications are hints: callers always re-read state from the database after waking up.
    """

    def __init__(self, url: str, channels: list[str]) -> None:
        self.url = url
        self.channels = channels
        self._waiters: dict[tuple[str, str], set[asyncio.Event]] = defaultdict(set)
        self._task: asyncio.Task | None = None
        self.connected = asyncio.Event()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="notifier")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.connected.wait(), timeout=30)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            try:
                conn = await AsyncConnection.connect(self.url, autocommit=True)
                async with conn:
                    for channel in self.channels:
                        await conn.execute(f"LISTEN {channel}")
                    self.connected.set()
                    async for note in conn.notifies():
                        key = note.payload.split(":", 1)[0]
                        for target in ((note.channel, key), (note.channel, "*")):
                            for event in list(self._waiters.get(target, ())):
                                event.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect forever
                self.connected.clear()
                log.warning("notifier connection lost: %s", exc)
                await asyncio.sleep(2)

    async def wait(self, channel: str, key: str = "*", timeout: float = 5.0) -> bool:
        event = asyncio.Event()
        self._waiters[(channel, key)].add(event)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False
        finally:
            self._waiters[(channel, key)].discard(event)
            if not self._waiters[(channel, key)]:
                self._waiters.pop((channel, key), None)
