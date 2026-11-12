"""Agent worker: claims tasks, runs specialist agents with read-only tools, commits evidence atomically."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime

from opentelemetry import trace

from ..agents import REGISTRY
from ..agents.base import Agent
from ..db import jsonb
from ..domain.events import Event, ev
from ..domain.models import IncidentState, TaskSpec
from ..observability.metrics import AGENT_TASK_DURATION, AGENT_TASKS, TASK_RETRIES
from ..tools.base import Telemetry, ToolBudgetExceeded, ToolCallRecord, ToolContext, ToolTransientError
from ..workflow.queues import TaskQueue
from .context import AppContext, owner_id

log = logging.getLogger("incident_agents.worker")
tracer = trace.get_tracer("incident_agents.worker")
LEASE_SECONDS = 30
PHASE_TOOL_CALLS = 150  # remediation planning + verification have their own allowance, never starved by the investigation


class LeaseLost(RuntimeError):
    pass


class Worker:
    def __init__(self, ctx: AppContext, telemetry: Telemetry, agents: dict[str, Agent] | None = None,
                 concurrency: int | None = None) -> None:
        self.ctx = ctx
        self.telemetry = telemetry
        self.agents = agents or REGISTRY
        self.owner = owner_id("worker")
        self.concurrency = concurrency or ctx.settings.worker_concurrency
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        sem = asyncio.Semaphore(self.concurrency)
        running: set[asyncio.Task] = set()
        log.info("worker %s started (concurrency %s)", self.owner, self.concurrency)
        while not self._stop.is_set():
            await sem.acquire()
            row = None
            try:
                row = await self.ctx.tasks.claim(self.owner, LEASE_SECONDS, list(self.agents))
            except Exception:
                log.exception("claim failed")
            if row is None:
                sem.release()
                await self.ctx.notifier.wait("incident_agents_tasks_new", "*", timeout=2.0)
                continue
            task = asyncio.create_task(self._guarded(row, sem))
            running.add(task)
            task.add_done_callback(running.discard)
        for task in running:
            task.cancel()

    async def _guarded(self, row: dict, sem: asyncio.Semaphore) -> None:
        try:
            await self.handle(row)
        except Exception:
            log.exception("task %s crashed", row["id"])
        finally:
            sem.release()

    async def run_one(self) -> bool:
        """Claim and execute a single task (used by tests and the in-process runner)."""
        row = await self.ctx.tasks.claim(self.owner, LEASE_SECONDS, list(self.agents))
        if row is None:
            return False
        await self.handle(row)
        return True

    async def _heartbeat(self, task_id: str) -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            if not await self.ctx.tasks.heartbeat(task_id, self.owner, LEASE_SECONDS):
                raise LeaseLost(task_id)

    def _audit(self, incident_id: str, task_id: str, agent: str):
        async def sink(record: ToolCallRecord) -> None:
            async with self.ctx.pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO tool_calls (id, incident_id, task_id, agent, tool, operation, permission, params, status, duration_ms, "
                    "result_summary, error, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (record.id, incident_id, task_id, agent, record.tool, record.operation, record.permission, jsonb(record.params),
                     record.status, record.duration_ms, jsonb(record.summary), record.error, record.started_at),
                )
        return sink

    async def handle(self, row: dict) -> None:
        incident_id, task_id = row["incident_id"], row["id"]
        spec = TaskSpec(agent=row["agent"], focus=row["focus"], service=row["service"], hint=row["hint"])
        agent = self.agents[spec.agent]
        state = await self.ctx.store.get(incident_id)
        if state.terminal or task_id not in state.tasks:
            async with self.ctx.pool.connection() as conn, conn.transaction():
                await TaskQueue.complete(conn, task_id, self.owner, "cancelled", None, "incident closed")
            return
        await self.ctx.store.append(incident_id, ev("task.started", self.owner, task_id=task_id, attempt=row["attempt"], worker=self.owner))
        settings = self.ctx.settings
        tool_ctx = ToolContext(
            incident_id=incident_id, task_id=task_id, agent=spec.agent, telemetry=self.telemetry, onset=state.start_time,
            baseline_minutes=settings.baseline_minutes,
            budget_remaining=(PHASE_TOOL_CALLS if state.tasks[task_id].round >= 100
                              else max(0, state.budget.max_tool_calls - state.budget.used_tool_calls)),
            audit=self._audit(incident_id, task_id, spec.agent),
        )
        deadline = (row["deadline_at"] - datetime.now(UTC)).total_seconds()
        started = time.perf_counter()
        heartbeat = asyncio.create_task(self._heartbeat(task_id))
        try:
            with tracer.start_as_current_span(f"agent {spec.agent}.{spec.focus}") as span:
                span.set_attributes({"incident_agents.incident_id": incident_id, "incident_agents.task_id": task_id, "incident-agents.service": spec.service or "*"})
                work = asyncio.create_task(agent.run(spec, tool_ctx, state))
                done, _ = await asyncio.wait({work, heartbeat}, timeout=max(deadline, 1.0), return_when=asyncio.FIRST_COMPLETED)
                if heartbeat in done:
                    work.cancel()
                    heartbeat.result()  # raises LeaseLost
                if work not in done:
                    work.cancel()
                    raise TimeoutError(f"task exceeded its deadline ({deadline:.0f}s)")
                report = work.result()
        except LeaseLost:
            log.warning("lost lease on %s; another worker owns it now", task_id)
            return
        except (ToolTransientError, TimeoutError) as exc:
            heartbeat.cancel()
            await self._retry_or_fail(row, state, spec, tool_ctx, exc, time.perf_counter() - started)
            return
        except Exception as exc:
            heartbeat.cancel()
            log.exception("task %s failed", task_id)
            await self._finish(row, spec, tool_ctx, "failed", None, f"{type(exc).__name__}: {exc}"[:500], time.perf_counter() - started)
            return
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, LeaseLost):
                await heartbeat
        await self._finish(row, spec, tool_ctx, "succeeded", report, None, time.perf_counter() - started)

    async def _retry_or_fail(self, row: dict, state: IncidentState, spec: TaskSpec, tool_ctx: ToolContext, exc: Exception,
                             elapsed: float) -> None:
        error = f"{type(exc).__name__}: {exc}"[:500]
        if row["attempt"] < row["max_attempts"] and not isinstance(exc, ToolBudgetExceeded):
            delay = min(2 ** row["attempt"], 20)
            TASK_RETRIES.labels(agent=spec.agent).inc()
            if await self.ctx.tasks.retry(row["id"], self.owner, delay, error):
                await self.ctx.store.append(row["incident_id"], ev("task.retrying", self.owner, task_id=row["id"], attempt=row["attempt"],
                                                                   error=error, retry_in_s=delay))
            return
        await self._finish(row, spec, tool_ctx, "failed", None, error, elapsed)

    async def _finish(self, row: dict, spec: TaskSpec, tool_ctx: ToolContext, status: str, report, error: str | None,
                      elapsed: float) -> None:
        incident_id, task_id = row["incident_id"], row["id"]
        result = None
        if report is not None:
            result = {"summary": report.summary, "data": report.data,
                      "suggestions": [s.model_dump(mode="json") for s in report.suggestions]}

        llm_calls = (report.data.pop("llm_calls", []) if report else []) or []
        if result is not None:
            result["data"] = report.data

        def build(s: IncidentState) -> list[Event]:
            events: list[Event] = []
            for c in llm_calls:
                events.append(ev("llm.called", spec.agent, **{k: c.get(k) for k in ("purpose", "model", "input_tokens", "output_tokens",
                                                                                   "cost_usd", "latency_ms", "ok", "error")}))
            if llm_calls:
                events.append(ev("budget.used", spec.agent, llm_calls=len(llm_calls), tokens_in=sum(c.get("input_tokens", 0) for c in llm_calls),
                                 tokens_out=sum(c.get("output_tokens", 0) for c in llm_calls), cost_usd=sum(c.get("cost_usd", 0.0) for c in llm_calls)))
            next_id = s.next_evidence
            evidence_ids = []
            for evidence in (report.evidence if report else []):
                evidence.id = f"E{next_id}"
                next_id += 1
                evidence_ids.append(evidence.id)
                events.append(ev("evidence.added", spec.agent, evidence=evidence.model_dump(mode="json")))
            for call in tool_ctx.calls:
                events.append(ev("tool.called", spec.agent, call_id=call.id, task_id=task_id, tool=call.tool, operation=call.operation,
                                 status=call.status, duration_ms=call.duration_ms, summary=call.summary, params=call.params))
            if tool_ctx.calls and s.tasks[task_id].round < 100:
                events.append(ev("budget.used", spec.agent, tool_calls=len(tool_ctx.calls)))
            events.append(ev("task.completed", spec.agent, task_id=task_id, status=status, error=error,
                             duration_ms=int(elapsed * 1000), summary=report.summary[:600] if report else None,
                             evidence_ids=evidence_ids, tool_calls=len(tool_ctx.calls)))
            return events

        async def after(conn, s: IncidentState) -> None:
            if not await TaskQueue.complete(conn, task_id, self.owner, status, result, error):
                raise LeaseLost(task_id)  # fencing: roll back everything this stale worker tried to commit
            for c in llm_calls:
                await conn.execute(
                    "INSERT INTO llm_calls (id, incident_id, task_id, purpose, provider, model, input_tokens, output_tokens, cache_read_tokens, "
                    "cache_write_tokens, cost_usd, latency_ms, ok, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (f"llm-{uuid.uuid4().hex[:12]}", incident_id, task_id, c.get("purpose"), c.get("provider", "?"), c.get("model", "?"),
                     c.get("input_tokens", 0), c.get("output_tokens", 0), c.get("cache_read_tokens", 0), c.get("cache_write_tokens", 0),
                     c.get("cost_usd", 0.0), c.get("latency_ms", 0), c.get("ok", False), c.get("error")))

        try:
            await self.ctx.store.transact(incident_id, build, after)
        except LeaseLost:
            log.warning("completion of %s rejected: lease lost", task_id)
            return
        AGENT_TASKS.labels(agent=spec.agent, focus=spec.focus, status=status).inc()
        AGENT_TASK_DURATION.labels(agent=spec.agent).observe(elapsed)
