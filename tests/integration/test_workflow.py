"""Durable workflow tests on a real PostgreSQL: end-to-end, crash recovery, fencing, approvals."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from incident_agents.actions.executor import Executor
from incident_agents.agents.base import Agent, AgentReport
from incident_agents.config import Settings
from incident_agents.domain.events import ev
from incident_agents.domain.models import ActionProposal, IncidentStatus
from incident_agents.ingest import create_incident
from incident_agents.orchestrator.heuristic import HeuristicPlanner
from incident_agents.services import orchestrator as orch_mod
from incident_agents.services.context import build_context
from incident_agents.services.orchestrator import OrchestratorService
from incident_agents.services.worker import Worker
from incident_agents.tools.base import Telemetry
from incident_agents.workflow.queues import RunQueue

pytestmark = pytest.mark.integration
NO_TELEMETRY = Telemetry(metrics=None, logs=None, traces=None, lab=None, database=None)


class ScriptedAgent(Agent):
    """Returns canned evidence per focus (exercises orchestration, not telemetry)."""

    def __init__(self, name: str, script: dict, delay: float = 0.0) -> None:
        self.name = name
        self.script = script
        self.delay = delay
        self.runs: list[str] = []

    async def run(self, spec, ctx, incident):
        self.runs.append(spec.key())
        await asyncio.sleep(self.delay)
        report = AgentReport(summary=f"{spec.key()} done")
        for signal, service, attrs in self.script.get(spec.focus, []):
            report.evidence.append(self.evidence(ctx, signal, service, f"{signal} on {service}", strength=0.9, **attrs))
        if self.name == "remediation":
            report.data = {"proposals": [ActionProposal(type="rollback_deployment", target="payment", risk="medium",
                                                        rationale="roll back payment 2.3.1", params={"to_revision": 1}).model_dump(mode="json")]}
        if self.name == "verification":
            report.data = {"passed": True, "checks": [{"check": "payment 5xx", "ok": True, "detail": "0%"}]}
        return report


def agents(delay: float = 0.0) -> dict:
    return {
        "metrics": ScriptedAgent("metrics", {"golden_signals": [("error_rate_elevated", "checkout", {})],
                                             "saturation": [("db_pool_saturated", "payment", {})]}, delay),
        "logs": ScriptedAgent("logs", {"error_patterns": [("new_error_pattern", "payment", {"error_class": "pool_timeout"})]}, delay),
        "tracing": ScriptedAgent("tracing", {"error_origins": [("error_origin", "payment", {"operation": "db.pool.acquire"})]}, delay),
        "runtime": ScriptedAgent("runtime", {"workload_health": [("runtime_healthy", None, {"workloads": ["payment@2.3.1"]})]}, delay),
        "change": ScriptedAgent("change", {"recent_changes": [
            ("recent_deployment", "payment", {"minutes_before_onset": 0.5, "image_changed": True, "revision": 2}),
            ("config_change", "payment", {"key": "DB_POOL_SIZE", "old": None, "new": "2", "minutes_before_onset": 0.5})],
            "config_diff": []}, delay),
        "database": ScriptedAgent("database", {"connections": [("connections_by_app", "shop-db", {})]}, delay),
        "remediation": ScriptedAgent("remediation", {}),
        "verification": ScriptedAgent("verification", {}),
    }


class FakeBackend:
    def __init__(self) -> None:
        self.executed: list[tuple[str, str, str]] = []

    async def execute(self, type_, target, params, key, approved_by):
        self.executed.append((type_, target, key))
        return {"status": "succeeded", "replayed": False}


def settings(database_url: str, **kw) -> Settings:
    base = {"database_url": database_url, "planner": "heuristic", "llm_provider": "none", "auto_approve_max_risk": "medium",
            "task_deadline_seconds": 30, "round_deadline_seconds": 30}
    base.update(kw)
    return Settings(**base)


async def wait_for(predicate, timeout: float = 60.0, interval: float = 0.2):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = await predicate()
        if result:
            return result
        await asyncio.sleep(interval)
    raise TimeoutError("condition not reached")


@contextlib.asynccontextmanager
async def running(*services):
    tasks = [asyncio.create_task(s.run_forever()) for s in services]
    try:
        yield
    finally:
        for s in services:
            s.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_alert_to_resolution(database_url):
    ctx = await build_context(settings(database_url))
    backend = FakeBackend()
    try:
        incident = await create_incident(ctx, "checkout errors", "critical", "checkout")
        planners = {"heuristic": HeuristicPlanner()}
        async with running(OrchestratorService(ctx, planners), Worker(ctx, NO_TELEMETRY, agents(), concurrency=4), Executor(ctx, backend)):
            final = await wait_for(lambda: _terminal(ctx, incident.incident_id))
        assert final.status == IncidentStatus.RESOLVED, final.escalation_reason
        assert (final.diagnosis.category, final.diagnosis.component) == ("db_pool_exhaustion", "payment")
        assert backend.executed == [("rollback_deployment", "payment", f"incident-agents:{incident.incident_id}:A1")]
        assert final.verification and final.verification.passed
        triage = [t for t in final.tasks.values() if t.round == 1]
        assert len(triage) == 5 and all(t.status == "succeeded" for t in triage)
        async with ctx.pool.connection() as conn:
            run = await (await conn.execute("SELECT status FROM workflow_runs WHERE incident_id=%s", (incident.incident_id,))).fetchone()
        assert run["status"] == "done"
        # the snapshot equals a fresh fold of the event log
        from incident_agents.domain.events import replay
        assert replay(await ctx.store.all_events(incident.incident_id)).model_dump(exclude={"updated_at"}) == \
            final.model_dump(exclude={"updated_at"})
    finally:
        await ctx.close()


async def _terminal(ctx, incident_id):
    state = await ctx.store.get(incident_id)
    return state if state.terminal else None


async def test_orchestrator_crash_is_resumed_without_duplicates(database_url, monkeypatch):
    monkeypatch.setattr(orch_mod, "LEASE_SECONDS", 2)
    ctx = await build_context(settings(database_url))
    try:
        incident = await create_incident(ctx, "checkout errors", "critical", "checkout")
        first = OrchestratorService(ctx, {"heuristic": HeuristicPlanner()})
        task = asyncio.create_task(first.run_forever())
        await wait_for(lambda: _has_tasks(ctx, incident.incident_id))
        task.cancel()  # crash: no graceful release, the lease must expire
        with contextlib.suppress(asyncio.CancelledError):
            await task
        second = OrchestratorService(ctx, {"heuristic": HeuristicPlanner()})
        async with running(second, Worker(ctx, NO_TELEMETRY, agents(delay=0.3), concurrency=4), Executor(ctx, FakeBackend())):
            final = await wait_for(lambda: _terminal(ctx, incident.incident_id), timeout=90)
        assert final.status == IncidentStatus.RESOLVED
        async with ctx.pool.connection() as conn:
            dupes = await (await conn.execute(
                "SELECT idempotency_key, count(*) FROM agent_tasks WHERE incident_id=%s GROUP BY 1 HAVING count(*) > 1",
                (incident.incident_id,))).fetchall()
            run = await (await conn.execute("SELECT claims FROM workflow_runs WHERE incident_id=%s", (incident.incident_id,))).fetchone()
            executions = await (await conn.execute("SELECT count(*) AS n FROM action_executions WHERE incident_id=%s",
                                                   (incident.incident_id,))).fetchone()
        assert dupes == []
        assert run["claims"] >= 2
        assert executions["n"] == 1
    finally:
        await ctx.close()


async def _has_tasks(ctx, incident_id):
    return bool((await ctx.store.get(incident_id)).tasks)


async def test_stale_worker_cannot_commit_after_losing_its_lease(database_url, monkeypatch):
    ctx = await build_context(settings(database_url))
    try:
        incident = await create_incident(ctx, "checkout errors")
        commander = OrchestratorService(ctx, {"heuristic": HeuristicPlanner()}).commander
        await commander.step(await ctx.store.get(incident.incident_id), "test")  # dispatch triage
        row_a = await ctx.tasks.claim("worker-A", 30, ["metrics"])
        async with ctx.pool.connection() as conn:  # A stalls; its lease runs out
            await conn.execute("UPDATE agent_tasks SET lease_expires_at = now() - interval '1 second' WHERE id=%s", (row_a["id"],))
        row_b = await ctx.tasks.claim("worker-B", 30, ["metrics"])
        assert row_b["id"] == row_a["id"] and row_b["attempt"] == 2
        worker = Worker(ctx, NO_TELEMETRY, agents())
        worker.owner = "worker-B"
        await worker.handle(row_b)
        stale = Worker(ctx, NO_TELEMETRY, agents())
        stale.owner = "worker-A"
        await stale.handle(row_a)  # must be fenced off
        state = await ctx.store.get(incident.incident_id)
        task = state.tasks[row_a["id"]]
        assert task.status == "succeeded"
        assert len(task.evidence_ids) == len(set(task.evidence_ids))
        produced = [e for e in state.evidence.values() if e.task_id == row_a["id"]]
        assert len(produced) == len(task.evidence_ids)
    finally:
        await ctx.close()


async def test_human_approval_and_rejection(database_url):
    ctx = await build_context(settings(database_url, auto_approve_max_risk="none"))
    backend = FakeBackend()
    try:
        approve_me = await create_incident(ctx, "checkout errors A")
        reject_me = await create_incident(ctx, "checkout errors B")
        async with running(OrchestratorService(ctx, {"heuristic": HeuristicPlanner()}), Worker(ctx, NO_TELEMETRY, agents(), concurrency=6),
                           Executor(ctx, backend)):
            for incident_id in (approve_me.incident_id, reject_me.incident_id):
                await wait_for(lambda i=incident_id: _status(ctx, i, IncidentStatus.AWAITING_APPROVAL))
            async with ctx.pool.connection() as conn:
                run = await (await conn.execute("SELECT status FROM workflow_runs WHERE incident_id=%s", (approve_me.incident_id,))).fetchone()
            assert run["status"] == "waiting"  # parked: no orchestrator holds a lease while a human decides
            assert backend.executed == []
            await _decide(ctx, approve_me.incident_id, "A1", True)
            await _decide(ctx, reject_me.incident_id, "A1", False)
            approved = await wait_for(lambda: _terminal(ctx, approve_me.incident_id))
            rejected = await wait_for(lambda: _terminal(ctx, reject_me.incident_id))
        assert approved.status == IncidentStatus.RESOLVED and approved.actions["A1"].decided_by == "operator-test"
        assert rejected.status == IncidentStatus.ESCALATED
        assert all(t[1] == "payment" and approve_me.incident_id in t[2] for t in backend.executed)
        assert len(backend.executed) == 1
    finally:
        await ctx.close()


async def _status(ctx, incident_id, status):
    return (await ctx.store.get(incident_id)).status == status


async def _decide(ctx, incident_id, action_id, approve):
    async def after(conn, s):
        await RunQueue.wake(conn, incident_id)
    await ctx.store.transact(incident_id, lambda s: [ev("action.approved" if approve else "action.rejected", "operator-test",
                                                        action_id=action_id, by="operator-test", reason="test")], after)



class ObserveOncePlanner(HeuristicPlanner):
    """Asks for one re-observation after triage, then decides like the heuristic planner."""

    async def decide(self, state, budget_reason=None):
        decision = await super().decide(state, budget_reason)
        if state.round == 1 and state.observations() == 0:
            decision.decision, decision.conclusion = "observe", None
            decision.observe_after_s = 3
            decision.next_tasks = self.reobservation(state, self.rank(state))
        return decision


async def test_observe_round_waits_and_supersedes_evidence(database_url):
    ctx = await build_context(settings(database_url))
    backend = FakeBackend()
    scripted = agents()
    try:
        incident = await create_incident(ctx, "checkout errors", "critical", "checkout")
        planner = ObserveOncePlanner()
        async with running(OrchestratorService(ctx, {"heuristic": planner}), Worker(ctx, NO_TELEMETRY, scripted, concurrency=4),
                           Executor(ctx, backend)):
            final = await wait_for(lambda: _terminal(ctx, incident.incident_id))
        assert final.status == IncidentStatus.RESOLVED, final.escalation_reason
        assert final.observations() == 1
        observed = [t for t in final.tasks.values() if t.round == 2]
        assert observed and all(t.delay_s == 15 for t in observed)  # requested 3 s, clamped to the 15 s minimum
        dispatched = min(t.created_at for t in observed)
        assert all((t.started_at - dispatched).total_seconds() >= 14.5 for t in observed)  # held back by the queue
        assert scripted["metrics"].runs.count("metrics.golden_signals:*") == 2  # repeated on purpose
        stale = final.superseded_tasks()
        golden = [t for t in final.tasks.values() if t.spec.key() == "metrics.golden_signals:*"]
        assert {t.id for t in golden if t.round == 1} <= stale
        assert all(e.task_id not in stale for e in final.current_evidence())
    finally:
        await ctx.close()
