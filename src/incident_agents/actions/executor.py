"""Action executor: the only component holding write credentials.

It re-checks approval in the event-sourced state (never trusting the queue alone), executes the
action with an idempotency key (so a crash/replay never applies it twice), records the result and
wakes the workflow run.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from ..domain.events import ev
from ..domain.models import IncidentState
from ..services.context import AppContext, owner_id
from ..workflow.queues import ExecutionQueue, RunQueue

log = logging.getLogger("incident_agents.executor")


LAB_CALL_TIMEOUT_S = 180.0


class ActionFailed(RuntimeError):
    pass


def replayed_outcome(body: dict[str, Any]) -> dict[str, Any]:
    """The lab answers a key it has already seen with 200 and the stored outcome (`replayed: true`). A replay is a success
    only if that first attempt succeeded: one that failed (its 5xx is what made us retry) is a failure, and one still in
    progress is retried later, never reported as done."""
    if not body.get("replayed"):
        return body
    status = body.get("status")
    if status == "failed":
        raise ActionFailed(f"first attempt failed: {str(body.get('result'))[:300]}")
    if status != "succeeded":
        raise ConnectionError(f"operation {body.get('idempotency_key')} still {status} in the lab platform")
    return body


class LabActionBackend:
    """Write operations against the lab platform (write token, idempotent endpoints)."""

    def __init__(self, url: str, write_token: str) -> None:
        # must stay below ExecutionQueue.LEASE_SECONDS
        self.client = httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {write_token}"}, timeout=LAB_CALL_TIMEOUT_S)

    async def execute(self, type_: str, target: str, params: dict[str, Any], key: str, approved_by: str) -> dict[str, Any]:
        body: dict[str, Any] = {"idempotency_key": key, "requested_by": f"incident-agents-executor (approved by {approved_by})",
                                "reason": f"Incident Response Agents remediation {type_}"}
        if type_ == "rollback_deployment":
            path = f"/v1/workloads/{target}/rollback"
            body["to_revision"] = params.get("to_revision")
        elif type_ == "restart_workload":
            path = f"/v1/workloads/{target}/restart"
        elif type_ == "start_workload":
            path = f"/v1/workloads/{target}/start"
        elif type_ == "set_rate_limit":
            path = "/v1/workloads/gateway/env"
            body["env"] = {"RATE_LIMITS": params.get("env_value") or f"{params['client_id']}={params['rps']}"}
        elif type_ == "sync_secret":
            path = f"/v1/secrets/{target}/sync"
        elif type_ == "rotate_secret":
            path = f"/v1/secrets/{target}/rotate"
        elif type_ == "terminate_db_session":
            path = f"/v1/db/sessions/{int(params['pid'])}/terminate"
        elif type_ == "create_index":
            path = "/v1/db/indexes"
            body.update({"name": params["name"], "table": params["table"], "columns": params["columns"]})
        else:
            raise ActionFailed(f"unsupported action type {type_}")
        try:
            response = await self.client.post(path, json=body)
        except httpx.HTTPError as exc:
            raise ConnectionError(f"lab platform unreachable: {exc}") from exc
        if response.status_code >= 500:
            raise ConnectionError(f"lab platform error {response.status_code}: {response.text[:300]}")
        if response.status_code >= 400:
            raise ActionFailed(f"HTTP {response.status_code}: {response.text[:300]}")
        return replayed_outcome(response.json())


class Executor:
    def __init__(self, ctx: AppContext, backend: Any) -> None:
        self.ctx = ctx
        self.backend = backend
        self.owner = owner_id("executor")
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        log.info("executor %s started", self.owner)
        while not self._stop.is_set():
            if not await self.run_one():
                await self.ctx.notifier.wait("incident_agents_actions_new", "*", timeout=2.0)

    async def run_one(self) -> bool:
        row = await self.ctx.executions.claim(self.owner)
        if row is None:
            return False
        await self.handle(row)
        return True

    async def handle(self, row: dict) -> None:
        incident_id, action_id = row["incident_id"], row["action_id"]
        state: IncidentState = await self.ctx.store.get(incident_id)
        action = state.actions.get(action_id)
        if action is None or action.status not in ("approved", "executing") or not action.decided_by:
            await self._complete(row, "failed", None, "refused: action is not approved in the incident record")
            return
        if state.terminal and action.status == "approved":
            # approved, then the incident was cancelled (or closed) before execution started: do not act on it
            await self._complete(row, "failed", None, f"refused: incident is {state.status.value}")
            return
        if action.status == "approved":
            await self.ctx.store.append(incident_id, ev("action.executing", self.owner, action_id=action_id))
        try:
            result = await self.backend.execute(row["type"], row["target"], row["params"], row["idempotency_key"], row["approved_by"])
            await self._complete(row, "succeeded", result, None)
        except ConnectionError as exc:
            if row["attempt"] < 4:
                log.warning("transient failure executing %s/%s: %s (will retry)", incident_id, action_id, exc)
                async with self.ctx.pool.connection() as conn:
                    await conn.execute("UPDATE action_executions SET status='queued', lease_owner=NULL "
                                       "WHERE incident_id=%s AND action_id=%s AND lease_owner=%s",
                                       (incident_id, action_id, self.owner))
                await asyncio.sleep(2 ** row["attempt"])
                return
            await self._complete(row, "failed", None, str(exc)[:500])
        except Exception as exc:  # noqa: BLE001
            await self._complete(row, "failed", None, f"{type(exc).__name__}: {exc}"[:500])

    async def _complete(self, row: dict, status: str, result: dict | None, error: str | None) -> None:
        incident_id, action_id = row["incident_id"], row["action_id"]

        def build(s: IncidentState):
            if action_id not in s.actions or s.actions[action_id].status in ("succeeded", "failed"):
                return []
            return [ev("action.completed", self.owner, action_id=action_id, status=status,
                       result={"response": result, "error": error, "idempotency_key": row["idempotency_key"]})]

        async def after(conn, s: IncidentState) -> None:
            await ExecutionQueue.complete(conn, incident_id, action_id, self.owner, status, result, error)
            await RunQueue.wake(conn, incident_id)
            await conn.execute("SELECT pg_notify('incident_agents_actions', %s)", (incident_id,))

        await self.ctx.store.transact(incident_id, build, after)
        log.info("action %s/%s %s", incident_id, action_id, status)
