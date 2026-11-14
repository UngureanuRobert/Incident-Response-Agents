"""Durable queues on PostgreSQL: workflow runs, agent tasks and action executions.

All three use the same pattern: claim with `FOR UPDATE SKIP LOCKED`, hold a time-bounded lease
renewed by heartbeat, and *fence* completion on (owner, status) so a worker whose lease expired
(and whose job was taken over) can never overwrite the newer result.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from ..db import jsonb
from ..domain.models import TaskRecord, utcnow


class RunQueue:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def claim(self, owner: str, lease_seconds: int = 30) -> str | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """
                UPDATE workflow_runs SET status='running', lease_owner=%(owner)s,
                       lease_expires_at=now() + make_interval(secs => %(lease)s), wake_at=NULL,
                       claims=claims+1, updated_at=now()
                WHERE incident_id = (
                    SELECT incident_id FROM workflow_runs
                    WHERE status='ready'
                       OR (status='running' AND lease_expires_at < now())
                       OR (status='waiting' AND wake_at <= now())
                    ORDER BY updated_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1)
                RETURNING incident_id
                """,
                {"owner": owner, "lease": lease_seconds},
            )).fetchone()
        return row["incident_id"] if row else None

    async def heartbeat(self, incident_id: str, owner: str, lease_seconds: int = 30) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE workflow_runs SET lease_expires_at=now() + make_interval(secs => %s), updated_at=now() "
                "WHERE incident_id=%s AND lease_owner=%s AND status='running'",
                (lease_seconds, incident_id, owner),
            )
            return cur.rowcount == 1

    async def wait(self, incident_id: str, owner: str, wake_at: datetime) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE workflow_runs SET status='waiting', wake_at=%s, lease_owner=NULL, lease_expires_at=NULL, updated_at=now() "
                "WHERE incident_id=%s AND lease_owner=%s AND status='running'",
                (wake_at, incident_id, owner),
            )
            return cur.rowcount == 1

    async def finish(self, incident_id: str, owner: str | None = None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runs SET status='done', lease_owner=NULL, lease_expires_at=NULL, updated_at=now() WHERE incident_id=%s",
                (incident_id,),
            )

    async def release(self, incident_id: str, owner: str) -> None:
        """Give the run back immediately (e.g. on shutdown) so another orchestrator can pick it up."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runs SET status='ready', lease_owner=NULL, lease_expires_at=NULL, updated_at=now() "
                "WHERE incident_id=%s AND lease_owner=%s AND status='running'",
                (incident_id, owner),
            )

    @staticmethod
    async def wake(conn: AsyncConnection, incident_id: str) -> None:
        await conn.execute(
            "UPDATE workflow_runs SET status='ready', wake_at=NULL, updated_at=now() WHERE incident_id=%s AND status='waiting'",
            (incident_id,),
        )
        await conn.execute("SELECT pg_notify('incident_agents_runs', %s)", (incident_id,))


class TaskQueue:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    @staticmethod
    async def enqueue(conn: AsyncConnection, incident_id: str, tasks: list[TaskRecord], deadline_seconds: int,
                      max_attempts: int = 3, delay_seconds: float = 0.0) -> None:
        for task in tasks:
            await conn.execute(
                "INSERT INTO agent_tasks (id, incident_id, round, agent, focus, service, hint, status, max_attempts, not_before, deadline_at, "
                "idempotency_key) VALUES (%s,%s,%s,%s,%s,%s,%s,'queued',%s, now() + make_interval(secs => %s), "
                "now() + make_interval(secs => %s), %s) ON CONFLICT (idempotency_key) DO NOTHING",
                (task.id, incident_id, task.round, task.spec.agent, task.spec.focus, task.spec.service, task.spec.hint,
                 max_attempts, delay_seconds, deadline_seconds + delay_seconds, f"{incident_id}:{task.round}:{task.spec.key()}"),
            )
        await conn.execute("SELECT pg_notify('incident_agents_tasks_new', %s)", (incident_id,))

    async def claim(self, owner: str, lease_seconds: int = 30, agents: list[str] | None = None) -> dict[str, Any] | None:
        filters = "AND agent = ANY(%(agents)s)" if agents else ""
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                f"""
                UPDATE agent_tasks SET status='running', lease_owner=%(owner)s,
                       lease_expires_at=now() + make_interval(secs => %(lease)s), attempt=attempt+1,
                       started_at=coalesce(started_at, now())
                WHERE id = (
                    SELECT id FROM agent_tasks
                    WHERE ((status='queued' AND not_before <= now()) OR (status='running' AND lease_expires_at < now()))
                    {filters}
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1)
                RETURNING *
                """,
                {"owner": owner, "lease": lease_seconds, "agents": agents},
            )).fetchone()

    async def heartbeat(self, task_id: str, owner: str, lease_seconds: int = 30) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE agent_tasks SET lease_expires_at=now() + make_interval(secs => %s) WHERE id=%s AND lease_owner=%s AND status='running'",
                (lease_seconds, task_id, owner),
            )
            return cur.rowcount == 1

    @staticmethod
    async def complete(conn: AsyncConnection, task_id: str, owner: str, status: str, result: dict | None,
                       error: str | None = None) -> bool:
        cur = await conn.execute(
            "UPDATE agent_tasks SET status=%s, result=%s, error=%s, finished_at=now(), lease_owner=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND lease_owner=%s AND status='running'",
            (status, jsonb(result) if result is not None else None, error, task_id, owner),
        )
        ok = cur.rowcount == 1
        if ok:
            await conn.execute("SELECT pg_notify('incident_agents_tasks', (SELECT incident_id FROM agent_tasks WHERE id=%s))", (task_id,))
        return ok

    async def retry(self, task_id: str, owner: str, delay_seconds: float, error: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE agent_tasks SET status='queued', lease_owner=NULL, lease_expires_at=NULL, error=%s, "
                "not_before=now() + make_interval(secs => %s) WHERE id=%s AND lease_owner=%s AND status='running'",
                (error, delay_seconds, task_id, owner),
            )
            return cur.rowcount == 1

    @staticmethod
    async def cancel(conn: AsyncConnection, task_ids: list[str], reason: str) -> list[str]:
        rows = await (await conn.execute(
            "UPDATE agent_tasks SET status='cancelled', error=%s, finished_at=now(), lease_owner=NULL "
            "WHERE id = ANY(%s) AND status IN ('queued','running') RETURNING id",
            (reason, task_ids),
        )).fetchall()
        return [r["id"] for r in rows]

    async def statuses(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not task_ids:
            return {}
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(
                "SELECT id, status, attempt, max_attempts, error, deadline_at, lease_expires_at FROM agent_tasks WHERE id = ANY(%s)",
                (task_ids,),
            )).fetchall()
        return {r["id"]: r for r in rows}

    async def expire_overdue(self) -> list[dict[str, Any]]:
        """Tasks past their deadline or out of attempts become timed_out/failed (returns them for event emission)."""
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                """
                UPDATE agent_tasks SET status = CASE WHEN deadline_at < now() THEN 'timed_out' ELSE 'failed' END,
                       finished_at=now(), lease_owner=NULL,
                       error = coalesce(error, '') || CASE WHEN deadline_at < now() THEN ' deadline exceeded' ELSE ' attempts exhausted' END
                WHERE status IN ('queued','running')
                  AND (deadline_at < now() OR (attempt >= max_attempts AND status='running' AND lease_expires_at < now()))
                RETURNING id, incident_id, status, error
                """
            )).fetchall()


class ExecutionQueue:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    @staticmethod
    async def enqueue(conn: AsyncConnection, incident_id: str, action_id: str, type_: str, target: str,
                      params: dict, approved_by: str) -> None:
        await conn.execute(
            "INSERT INTO action_executions (action_id, incident_id, type, target, params, status, idempotency_key, approved_by) "
            "VALUES (%s,%s,%s,%s,%s,'queued',%s,%s) ON CONFLICT DO NOTHING",
            (action_id, incident_id, type_, target, jsonb(params), f"incident-agents:{incident_id}:{action_id}", approved_by),
        )
        await conn.execute("SELECT pg_notify('incident_agents_actions_new', %s)", (incident_id,))

    # Longer than the executor's longest call (the lab client allows 180 s, a rollback waits for readiness): a lease that
    # expired mid-call would let another executor claim the same action while it is still being applied.
    LEASE_SECONDS = 300

    async def claim(self, owner: str, lease_seconds: int = LEASE_SECONDS) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                """
                UPDATE action_executions SET status='running', lease_owner=%(owner)s,
                       lease_expires_at=now() + make_interval(secs => %(lease)s), attempt=attempt+1
                WHERE (incident_id, action_id) = (
                    SELECT incident_id, action_id FROM action_executions
                    WHERE status='queued' OR (status='running' AND lease_expires_at < now())
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING *
                """,
                {"owner": owner, "lease": lease_seconds},
            )).fetchone()

    @staticmethod
    async def complete(conn: AsyncConnection, incident_id: str, action_id: str, owner: str, status: str,
                       result: dict | None, error: str | None) -> bool:
        cur = await conn.execute(
            "UPDATE action_executions SET status=%s, result=%s, error=%s, finished_at=now(), lease_owner=NULL "
            "WHERE incident_id=%s AND action_id=%s AND lease_owner=%s AND status='running'",
            (status, jsonb(result) if result is not None else None, error, incident_id, action_id, owner),
        )
        return cur.rowcount == 1

    async def get(self, incident_id: str, action_id: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT * FROM action_executions WHERE incident_id=%s AND action_id=%s", (incident_id, action_id)
            )).fetchone()


def deadline_in(seconds: int) -> datetime:
    return utcnow() + timedelta(seconds=seconds)
