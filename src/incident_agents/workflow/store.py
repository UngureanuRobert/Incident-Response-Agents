"""Event store: append events + update the snapshot atomically, per-incident serialization.

`transact(incident_id, build, after)` locks the incident row, hands the current state to a pure
`build(state) -> [Event]` function, folds the events, persists them, and runs `after(conn, state)`
inside the same transaction (used to enqueue tasks/executions or move the workflow run). This is
what makes "write the decision, then act" crash-safe.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from ..db import jsonb
from ..domain.events import Event, apply
from ..domain.models import IncidentState

Build = Callable[[IncidentState], list[Event]]
After = Callable[[AsyncConnection, IncidentState], Awaitable[None]]


class IncidentNotFound(LookupError):
    pass


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


class EventStore:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    # ------------------------------------------------------------------ writes
    async def create_incident(self, created: Event, source: str = "manual",
                              after: After | None = None, conn: AsyncConnection | None = None) -> IncidentState:
        async def _do(c: AsyncConnection) -> IncidentState:
            number = (await (await c.execute("SELECT nextval('incident_number') AS n")).fetchone())["n"]
            incident_id = f"INC-{datetime.now(UTC):%Y%m%d}-{number:04d}"
            created.payload["incident_id"] = incident_id
            state = apply(None, created, 1)
            await c.execute(
                "INSERT INTO incidents (id, title, severity, service, environment, status, planner, source, last_seq, state, created_at, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
                (incident_id, state.title, state.severity, state.service, state.environment, state.status.value,
                 state.planner, source, jsonb(state), created.at, created.at),
            )
            await c.execute(
                "INSERT INTO incident_events (incident_id, seq, type, actor, payload, created_at) VALUES (%s,1,%s,%s,%s,%s)",
                (incident_id, created.type, created.actor, jsonb(created.payload), created.at),
            )
            await c.execute("INSERT INTO workflow_runs (incident_id, status) VALUES (%s, 'ready')", (incident_id,))
            if after:
                await after(c, state)
            await c.execute("SELECT pg_notify('incident_agents_runs', %s)", (incident_id,))
            await c.execute("SELECT pg_notify('incident_agents_events', %s)", (f"{incident_id}:1",))
            return state

        if conn is not None:
            return await _do(conn)
        async with self.pool.connection() as c, c.transaction():
            return await _do(c)

    async def transact(self, incident_id: str, build: Build, after: After | None = None,
                       conn: AsyncConnection | None = None) -> IncidentState:
        async def _do(c: AsyncConnection) -> IncidentState:
            row = await (await c.execute("SELECT state FROM incidents WHERE id = %s FOR UPDATE", (incident_id,))).fetchone()
            if row is None:
                raise IncidentNotFound(incident_id)
            state = IncidentState.model_validate(row["state"])
            events = build(state)
            for event in events:
                seq = state.last_seq + 1
                state = apply(state, event, seq)
                await c.execute(
                    "INSERT INTO incident_events (incident_id, seq, type, actor, payload, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
                    (incident_id, seq, event.type, event.actor, jsonb(event.payload), event.at),
                )
            if events:
                await c.execute(
                    "UPDATE incidents SET state=%s, last_seq=%s, status=%s, updated_at=%s, resolved_at=%s, diagnosis=%s, severity=%s "
                    "WHERE id=%s",
                    (jsonb(state), state.last_seq, state.status.value, state.updated_at, state.resolved_at,
                     jsonb(state.diagnosis) if state.diagnosis else None, state.severity, incident_id),
                )
            if after:
                await after(c, state)
            if events:
                await c.execute("SELECT pg_notify('incident_agents_events', %s)", (f"{incident_id}:{state.last_seq}",))
            return state

        if conn is not None:
            return await _do(conn)
        async with self.pool.connection() as c, c.transaction():
            return await _do(c)

    async def append(self, incident_id: str, *events: Event, after: After | None = None) -> IncidentState:
        return await self.transact(incident_id, lambda _s: list(events), after)

    # ------------------------------------------------------------------ reads
    async def get(self, incident_id: str) -> IncidentState:
        async with self.pool.connection() as conn:
            row = await (await conn.execute("SELECT state FROM incidents WHERE id = %s", (incident_id,))).fetchone()
        if row is None:
            raise IncidentNotFound(incident_id)
        return IncidentState.model_validate(row["state"])

    async def events(self, incident_id: str, after_seq: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(
                "SELECT seq, type, actor, payload, created_at FROM incident_events WHERE incident_id=%s AND seq>%s ORDER BY seq LIMIT %s",
                (incident_id, after_seq, limit),
            )).fetchall()
        return rows

    async def all_events(self, incident_id: str) -> list[Event]:
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(
                "SELECT type, actor, payload, created_at FROM incident_events WHERE incident_id=%s ORDER BY seq", (incident_id,)
            )).fetchall()
        return [Event(type=r["type"], actor=r["actor"], payload=r["payload"], at=r["created_at"]) for r in rows]

    async def list(self, status: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        sql = ("SELECT id, title, severity, service, environment, status, planner, source, created_at, updated_at, resolved_at, "
               "diagnosis, last_seq FROM incidents")
        params: list[Any] = []
        if status == "open":
            sql += " WHERE status NOT IN ('resolved','escalated','cancelled','failed')"
        elif status:
            sql += " WHERE status = %s"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT %s OFFSET %s"
        params += [limit, offset]
        async with self.pool.connection() as conn:
            return await (await conn.execute(sql, params)).fetchall()

    async def find_open_for_correlation(self, conn: AsyncConnection, environment: str, since: datetime) -> str | None:
        row = await (await conn.execute(
            "SELECT id FROM incidents WHERE environment=%s AND created_at >= %s "
            "AND status NOT IN ('resolved','escalated','cancelled','failed') ORDER BY created_at DESC LIMIT 1",
            (environment, since),
        )).fetchone()
        return row["id"] if row else None
