"""Incident Commander: the resumable state machine that drives one incident.

`drive()` repeatedly loads the incident state and performs exactly one step for the current
status. Each step persists its decision and side effects (task dispatch, action enqueue, run
state) in a single transaction via EventStore.transact, so killing the process at any point is
safe: the next orchestrator that claims the run continues from the persisted state.
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from typing import Any, Protocol

from opentelemetry import trace

from ..actions.catalog import escalation_recommendation
from ..config import Settings
from ..db import Notifier
from ..domain.events import Event, ev
from ..domain.models import (
    ActionProposal,
    Decision,
    Diagnosis,
    IncidentState,
    IncidentStatus,
    TaskRecord,
    TaskSpec,
    utcnow,
)
from ..domain.taxonomy import SPECIAL_AGENTS, TRIAGE_TASKS, valid_task
from ..observability.metrics import ACTIONS, APPROVALS, DECISIONS, INCIDENT_OUTCOMES, POLICY_BLOCKS, ROUNDS, TIME_TO_DIAGNOSIS
from ..workflow.queues import ExecutionQueue, RunQueue, TaskQueue
from ..workflow.store import EventStore
from .heuristic import HeuristicPlanner
from .policy import evaluate

log = logging.getLogger("incident_agents.commander")
tracer = trace.get_tracer("incident_agents.orchestrator")

PENDING = ("queued", "running")
REMEDIATION_PHASE = 100
VERIFICATION_PHASE = 200
MAX_REMEDIATION_ATTEMPTS = 2


class Planner(Protocol):
    name: str

    async def decide(self, state: IncidentState, budget_reason: str | None = None) -> Decision: ...


def new_task(round_: int, spec: TaskSpec) -> TaskRecord:
    return TaskRecord(id=f"t{round_}-{spec.agent[:4]}-{secrets.token_hex(3)}", round=round_, spec=spec)


class Commander:
    def __init__(self, store: EventStore, runs: RunQueue, tasks: TaskQueue, executions: ExecutionQueue, notifier: Notifier,
                 settings: Settings, planners: dict[str, Planner]) -> None:
        self.store = store
        self.runs = runs
        self.tasks = tasks
        self.executions = executions
        self.notifier = notifier
        self.settings = settings
        self.planners = planners
        self.heuristic: HeuristicPlanner = planners["heuristic"]  # type: ignore[assignment]

    # ======================================================================== driver
    async def drive(self, incident_id: str, owner: str) -> None:
        while True:
            state = await self.store.get(incident_id)
            if state.terminal:
                await self.runs.finish(incident_id, owner)
                INCIDENT_OUTCOMES.labels(status=state.status.value).inc()
                return
            with tracer.start_as_current_span(f"incident step {state.status.value}") as span:
                span.set_attributes({"incident_agents.incident_id": incident_id, "incident_agents.round": state.round})
                outcome = await self.step(state, owner)
            if outcome == "parked":
                return

    async def step(self, state: IncidentState, owner: str) -> str:
        status = state.status
        if status == IncidentStatus.OPEN:
            await self._start_round(state, [TaskSpec(agent=a, focus=f, service=s, reason="initial triage fan-out")
                                            for a, f, s in TRIAGE_TASKS], IncidentStatus.TRIAGING)
            return "continue"
        if status in (IncidentStatus.TRIAGING, IncidentStatus.INVESTIGATING):
            return await self._investigate(state)
        if status == IncidentStatus.DIAGNOSED:
            return await self._plan_remediation(state)
        if status == IncidentStatus.AWAITING_APPROVAL:
            return await self._await_approval(state, owner)
        if status == IncidentStatus.REMEDIATING:
            return await self._await_execution(state)
        if status == IncidentStatus.VERIFYING:
            return await self._verify(state)
        return "continue"

    # ======================================================================== writes
    async def _transact(self, incident_id: str, build, after=None) -> IncidentState:
        """Every commander write goes through here. The commander decides on a snapshot, and a planner's model call can
        take minutes: if an operator cancelled the incident meanwhile (or it became terminal otherwise), nothing is written
        and nothing is enqueued, so a late decision cannot revive it."""
        terminal = False

        def guarded(s: IncidentState) -> list[Event]:
            nonlocal terminal
            if s.terminal:
                terminal = True
                return []
            return build(s)

        async def guarded_after(conn, s: IncidentState) -> None:
            if after is not None and not terminal:
                await after(conn, s)

        state = await self.store.transact(incident_id, guarded, guarded_after)
        if terminal:
            log.info("incident %s is %s: commander write dropped", incident_id, state.status.value)
        return state

    async def _append(self, incident_id: str, *events: Event) -> IncidentState:
        return await self._transact(incident_id, lambda _s: list(events))

    # ======================================================================== helpers
    async def _start_round(self, state: IncidentState, specs: list[TaskSpec], status: IncidentStatus | None = None,
                           extra: list[Event] | None = None, extra_after=None, delay_s: float = 0.0) -> IncidentState:
        round_ = state.round + 1
        records = [new_task(round_, spec) for spec in specs]
        for r in records:
            r.delay_s = delay_s
        # In replay the replay clock simulates the wait (it reads delay_s); live, the queue holds the tasks back.
        queue_delay = 0.0 if self.settings.virtual_time else delay_s

        def build(s: IncidentState) -> list[Event]:
            events = list(extra or [])
            if status and s.status != status:
                events.append(ev("status.changed", "commander", to=status.value))
            events.append(ev("round.started", "commander", round=round_))
            events += [ev("task.dispatched", "commander", task=r.model_dump(mode="json")) for r in records]
            return events

        async def after(conn, s: IncidentState) -> None:
            await TaskQueue.enqueue(conn, s.incident_id, records, self.settings.task_deadline_seconds, delay_seconds=queue_delay)
            if extra_after:
                await extra_after(conn, s)

        ROUNDS.labels(planner=state.planner).inc()
        return await self._transact(state.incident_id, build, after)

    async def _start_phase(self, state: IncidentState, phase: int, spec: TaskSpec, extra: list[Event] | None = None) -> IncidentState:
        record = new_task(phase, spec)

        def build(s: IncidentState) -> list[Event]:
            return [*(extra or []), ev("phase.started", "commander", round=phase),
                    ev("task.dispatched", "commander", task=record.model_dump(mode="json"))]

        async def after(conn, s: IncidentState) -> None:
            await TaskQueue.enqueue(conn, s.incident_id, [record], self.settings.task_deadline_seconds + 240)

        return await self._transact(state.incident_id, build, after)

    async def _reconcile(self, state: IncidentState, round_: int) -> bool:
        """Sync tasks of `round_` with the queue (timeouts, exhausted retries, lost workers). Returns True if all are done."""
        pending = [t for t in state.tasks_in_round(round_) if t.status in PENDING]
        if not pending:
            return True
        rows = await self.tasks.statuses([t.id for t in pending])
        now = utcnow()
        round_tasks = state.tasks_in_round(round_)
        round_started = min(t.created_at for t in round_tasks)
        delay = 0.0 if self.settings.virtual_time else max(t.delay_s for t in round_tasks)
        round_overdue = now > round_started + timedelta(
            seconds=self.settings.round_deadline_seconds + delay + (240 if round_ >= REMEDIATION_PHASE else 0))
        finished: list[tuple[str, str, str | None]] = []
        to_cancel: list[str] = []
        for task in pending:
            row = rows.get(task.id)
            if row is None:
                continue
            if row["status"] not in PENDING:
                finished.append((task.id, row["status"], row.get("error")))
            elif row["deadline_at"] < now or round_overdue:
                to_cancel.append(task.id)
            elif row["status"] == "running" and row["attempt"] >= row["max_attempts"] and row["lease_expires_at"] and row["lease_expires_at"] < now:
                to_cancel.append(task.id)
        if finished or to_cancel:
            async def after(conn, s):
                if to_cancel:
                    await TaskQueue.cancel(conn, to_cancel, "deadline exceeded")

            def build(s: IncidentState) -> list[Event]:
                events = []
                for task_id, status, error in finished:
                    if s.tasks[task_id].status in PENDING:
                        events.append(ev("task.completed", "commander", task_id=task_id, status=status, error=error))
                for task_id in to_cancel:
                    if s.tasks[task_id].status in PENDING:
                        events.append(ev("task.completed", "commander", task_id=task_id, status="timed_out",
                                         error="deadline exceeded; continuing with partial results"))
                return events

            state = await self._transact(state.incident_id, build, after)
            return all(t.status not in PENDING for t in state.tasks_in_round(round_))
        return False

    async def _wait_for_tasks(self, incident_id: str) -> None:
        await self.notifier.wait("incident_agents_tasks", incident_id, timeout=3.0)

    async def _park(self, state: IncidentState, owner: str, seconds: int) -> str:
        await self.runs.wait(state.incident_id, owner, utcnow() + timedelta(seconds=seconds))
        return "parked"

    async def _task_result(self, task_id: str) -> dict[str, Any]:
        async with self.store.pool.connection() as conn:
            row = await (await conn.execute("SELECT result FROM agent_tasks WHERE id=%s", (task_id,))).fetchone()
        return (row or {}).get("result") or {}

    # ======================================================================== investigation
    async def _investigate(self, state: IncidentState) -> str:
        round_ = state.round
        if not await self._reconcile(state, round_):
            await self._wait_for_tasks(state.incident_id)
            return "continue"
        state = await self.store.get(state.incident_id)
        if state.decision_for(round_) is not None:
            log.warning("decision for round %s already recorded without transition; re-applying", round_)
        budget_reason = state.budget.exhausted()
        decision = await self._decide(state, budget_reason)
        await self._apply_decision(state, decision)
        return "continue"

    async def _decide(self, state: IncidentState, budget_reason: str | None) -> Decision:
        planner = self.planners.get(state.planner) or self.heuristic
        try:
            decision = await planner.decide(state, budget_reason)
            if planner is self.heuristic and state.planner != "heuristic":
                decision.fallback_reason = decision.fallback_reason or f"{state.planner} planner unavailable (no LLM configured)"
        except Exception as exc:
            log.exception("planner %s failed; falling back to heuristic", planner.name)
            decision = await self.heuristic.decide(state, budget_reason)
            decision.fallback_reason = f"{planner.name} planner failed: {type(exc).__name__}: {str(exc)[:300]}"
        return decision

    def _validated_tasks(self, state: IncidentState, decision: Decision) -> list[TaskSpec]:
        pending = {t.spec.key() for t in state.tasks.values() if t.status in PENDING}
        # A re-observation deliberately repeats completed checks to see how the signals developed.
        seen = pending if decision.decision == "observe" else set(state.completed_checks()) | pending
        out = []
        for spec in decision.next_tasks:
            if valid_task(spec.agent, spec.focus, spec.service) or spec.key() in seen:
                continue
            seen.add(spec.key())
            out.append(spec)
        return out[: state.budget.max_tasks_per_round]

    @staticmethod
    def _llm_records(state: IncidentState, calls: list[dict[str, Any]]) -> tuple[list[Event], Any]:
        """Usage events + an after-hook that writes llm_calls rows (same transaction as the decision)."""
        if not calls:
            return [], None
        events = [ev("llm.called", "commander", **{k: c.get(k) for k in ("purpose", "model", "input_tokens", "output_tokens", "cost_usd", "latency_ms", "ok", "error")})
                  for c in calls]
        events.append(ev("budget.used", "commander", llm_calls=len(calls), tokens_in=sum(c.get("input_tokens", 0) for c in calls),
                         tokens_out=sum(c.get("output_tokens", 0) for c in calls), cost_usd=sum(c.get("cost_usd", 0.0) for c in calls)))

        async def after(conn, s: IncidentState) -> None:
            for c in calls:
                await conn.execute(
                    "INSERT INTO llm_calls (id, incident_id, purpose, provider, model, input_tokens, output_tokens, cache_read_tokens, "
                    "cache_write_tokens, cost_usd, latency_ms, ok, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (f"llm-{secrets.token_hex(6)}", state.incident_id, c.get("purpose", "commander"), c.get("provider", "?"), c.get("model", "?"),
                     c.get("input_tokens", 0), c.get("output_tokens", 0), c.get("cache_read_tokens", 0), c.get("cache_write_tokens", 0),
                     c.get("cost_usd", 0.0), c.get("latency_ms", 0), c.get("ok", False), c.get("error")),
                )
        return events, after

    async def _fallback(self, state: IncidentState, decision: Decision, why: str) -> tuple[Decision, list[TaskSpec]]:
        """The planner's decision cannot be carried out: take the heuristic planner's own decision for this round, with
        its checks. Only when it has nothing new to run either is it made to settle (partial conclusion or escalation)."""
        fallback = await self.heuristic.decide(state, None)
        tasks = self._validated_tasks(state, fallback) if fallback.decision in ("investigate", "observe") else []
        if fallback.decision in ("investigate", "observe") and not tasks:
            fallback = await self.heuristic.decide(state, "no new informative checks")
        fallback.fallback_reason = " | ".join(r for r in (decision.fallback_reason, why) if r)
        return fallback, tasks

    async def _apply_decision(self, state: IncidentState, decision: Decision) -> None:
        llm_events, llm_after = self._llm_records(state, (decision.llm or {}).get("calls", []))
        if decision.decision == "observe" and (state.observations() >= self.settings.max_observations
                                               or state.round >= state.budget.max_rounds):
            decision, tasks = await self._fallback(state, decision, "observation limit reached")
        else:
            tasks = self._validated_tasks(state, decision) if decision.decision in ("investigate", "observe") else []
            if decision.decision == "observe" and not tasks:
                decision, tasks = await self._fallback(state, decision, f"{decision.planner} planner proposed nothing valid to re-observe")
            elif decision.decision == "investigate" and not tasks:
                decision, tasks = await self._fallback(state, decision, f"{decision.planner} planner proposed no valid new checks")
        # stable hypothesis ids
        existing = {(h.category, h.component): h.id for h in state.hypotheses.values()}
        next_id = state.next_hypothesis
        for hyp in decision.hypotheses:
            hyp.round = state.round
            if (hyp.category, hyp.component) in existing:
                hyp.id = existing[(hyp.category, hyp.component)]
            elif not hyp.id or hyp.id in state.hypotheses:
                hyp.id = f"H{next_id}"
                next_id += 1
        DECISIONS.labels(planner=decision.planner, decision=decision.decision, fallback=str(bool(decision.fallback_reason))).inc()
        payload = decision.model_dump(mode="json")
        payload["next_tasks"] = [t.model_dump(mode="json") for t in tasks]
        decision_event = ev("decision.made", decision.planner, **payload)

        if decision.decision in ("investigate", "observe"):
            delay = float(min(max(decision.observe_after_s or self.settings.observe_after_seconds, 15), 120)) \
                if decision.decision == "observe" else 0.0
            await self._start_round(state, tasks, IncidentStatus.INVESTIGATING, extra=[*llm_events, decision_event],
                                    extra_after=llm_after, delay_s=delay)
            return

        def build(s: IncidentState) -> list[Event]:
            events = [*llm_events, decision_event]
            if decision.decision == "conclude" and decision.conclusion:
                conclusion = decision.conclusion
                match = next((h for h in decision.hypotheses if h.category == conclusion.category and h.component == conclusion.component), None)
                conclusion.hypothesis_id = match.id if match else None
                events.append(ev("diagnosis.concluded", decision.planner, diagnosis=conclusion.model_dump(mode="json")))
                events.append(ev("status.changed", "commander", to=IncidentStatus.DIAGNOSED.value))
            else:
                events.append(ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                 escalation_reason=decision.escalation_reason or "planner escalated"))
            return events

        new_state = await self._transact(state.incident_id, build, llm_after)
        if new_state.diagnosis:
            TIME_TO_DIAGNOSIS.observe((new_state.diagnosis.concluded_at - new_state.created_at).total_seconds())

    # ======================================================================== remediation
    @staticmethod
    def _next_phase(state: IncidentState, low: int, high: int) -> int:
        used = [t.round for t in state.tasks.values() if low <= t.round < high]
        return max(used, default=low - 1) + 1

    async def _plan_remediation(self, state: IncidentState) -> str:
        phase = state.phase_round
        planning = state.tasks_in_round(phase) if REMEDIATION_PHASE <= phase < VERIFICATION_PHASE else []
        consumed = bool(planning) and any(a.created_at >= planning[0].created_at for a in state.actions.values())
        if not planning or consumed:
            await self._start_phase(state, self._next_phase(state, REMEDIATION_PHASE, VERIFICATION_PHASE),
                                    TaskSpec(agent="remediation", focus="plan",
                                             service=state.diagnosis.component if state.diagnosis else None,
                                             reason="build remediation plan from the diagnosis"))
            return "continue"
        if not await self._reconcile(state, phase):
            await self._wait_for_tasks(state.incident_id)
            return "continue"
        state = await self.store.get(state.incident_id)
        task = next(iter(state.tasks_in_round(phase)), None)
        result = await self._task_result(task.id) if task and task.status == "succeeded" else {}
        data = result.get("data") or {}
        proposals = [ActionProposal(**p) for p in data.get("proposals", [])]
        recommendation = data.get("escalation_recommendation") or (escalation_recommendation(state.diagnosis) if state.diagnosis else None)
        next_action = state.next_action
        evaluated: list[ActionProposal] = []
        for proposal in proposals:
            proposal.id = f"A{next_action}"
            next_action += 1
            proposal.policy = evaluate(proposal, state, self.settings.auto_approve_max_risk)
            proposal.status = "blocked" if proposal.policy.decision == "blocked" else "proposed"
            evaluated.append(proposal)
        allowed = [p for p in evaluated if p.status == "proposed"]
        auto = next((p for p in allowed if p.policy and p.policy.decision == "auto_approved"), None)

        def build(s: IncidentState) -> list[Event]:
            events = [ev("action.proposed", "remediation-agent", action=p.model_dump(mode="json")) for p in evaluated]
            if not allowed:
                reason = "no safe automated remediation available"
                done = [a for a in s.actions.values() if a.status == "succeeded"]
                if done and s.verification is not None and not s.verification.passed:
                    reason = (f"{done[-1].type} of {done[-1].target} did not resolve the incident (verification failed) "
                              "and no further safe automated action is available")
                if recommendation:
                    reason += f": {recommendation}"
                if task and task.status != "succeeded":
                    reason = f"remediation planning failed ({task.error}); escalating with the diagnosis"
                events.append(ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value, escalation_reason=reason))
                return events
            if auto:
                events.append(ev("action.approved", "policy", action_id=auto.id, by="policy:auto-approve", reason=auto.policy.reasons[0]))
                events.append(ev("remediation.attempted", "commander", action_id=auto.id))
                events.append(ev("status.changed", "commander", to=IncidentStatus.REMEDIATING.value))
            else:
                events.append(ev("status.changed", "commander", to=IncidentStatus.AWAITING_APPROVAL.value))
            return events

        async def after(conn, s: IncidentState) -> None:
            if auto:
                APPROVALS.labels(decision="approved", auto="true").inc()
                await ExecutionQueue.enqueue(conn, s.incident_id, auto.id, auto.type, auto.target, auto.params, "policy:auto-approve")

        await self._transact(state.incident_id, build, after)
        for proposal in evaluated:
            if proposal.status == "blocked":
                POLICY_BLOCKS.labels(type=proposal.type).inc()
        return "continue"

    async def _await_approval(self, state: IncidentState, owner: str) -> str:
        approved = [a for a in state.actions.values() if a.status == "approved"]
        proposed = [a for a in state.actions.values() if a.status == "proposed"]
        if approved:
            action = approved[0]

            def build(s: IncidentState) -> list[Event]:
                events = [ev("action.expired", "commander", action_id=a.id) for a in s.actions.values()
                          if a.status == "proposed" and a.id != action.id]
                events += [ev("remediation.attempted", "commander", action_id=action.id),
                           ev("status.changed", "commander", to=IncidentStatus.REMEDIATING.value)]
                return events

            async def after(conn, s: IncidentState) -> None:
                await ExecutionQueue.enqueue(conn, s.incident_id, action.id, action.type, action.target, action.params,
                                             action.decided_by or "operator")

            await self._transact(state.incident_id, build, after)
            return "continue"
        if not proposed:
            # every proposal was rejected: re-plan remediation without the rejected actions (or escalate)
            if state.remediation_attempts >= MAX_REMEDIATION_ATTEMPTS:
                await self._append(state.incident_id, ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                                              escalation_reason="operator rejected the proposed remediation"))
            else:
                await self._append(state.incident_id, ev("note.added", "commander", text="all proposals rejected; replanning remediation"),
                                        ev("status.changed", "commander", to=IncidentStatus.DIAGNOSED.value))
            return "continue"
        oldest = min(a.created_at for a in proposed)
        if utcnow() - oldest > timedelta(seconds=self.settings.approval_timeout_seconds):
            await self._append(state.incident_id,
                                    *[ev("action.expired", "commander", action_id=a.id) for a in proposed],
                                    ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                       escalation_reason="approval timed out"))
            return "continue"
        remaining = self.settings.approval_timeout_seconds - int((utcnow() - oldest).total_seconds())
        return await self._park(state, owner, max(remaining, 5))

    async def _await_execution(self, state: IncidentState) -> str:
        action = next((a for a in state.actions.values() if a.status in ("approved", "executing", "succeeded", "failed")
                       and a.id == self._last_attempted(state)), None)
        if action is None:
            await self._append(state.incident_id, ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                                          escalation_reason="no approved action to execute"))
            return "continue"
        if action.status == "succeeded":
            ACTIONS.labels(type=action.type, status="succeeded").inc()
            phase = self._next_phase(state, VERIFICATION_PHASE, VERIFICATION_PHASE + 100)
            await self._start_phase(state, phase, TaskSpec(agent="verification", focus="post_remediation",
                                                           service=state.diagnosis.component if state.diagnosis else action.target,
                                                           hint=state.diagnosis.category if state.diagnosis else None,
                                                           reason=f"verify {action.type}({action.target})"),
                                    extra=[ev("status.changed", "commander", to=IncidentStatus.VERIFYING.value)])
            return "continue"
        if action.status == "failed":
            ACTIONS.labels(type=action.type, status="failed").inc()
            await self._append(state.incident_id, ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                                          escalation_reason=f"remediation {action.type} failed: {(action.result or {}).get('error')}"))
            return "continue"
        await self.notifier.wait("incident_agents_actions", state.incident_id, timeout=5.0)
        return "continue"

    @staticmethod
    def _last_attempted(state: IncidentState) -> str | None:
        candidates = [a for a in state.actions.values() if a.status in ("approved", "executing", "succeeded", "failed")]
        return max(candidates, key=lambda a: a.decided_at or a.created_at).id if candidates else None

    async def _verify(self, state: IncidentState) -> str:
        phase = state.phase_round
        if not await self._reconcile(state, phase):
            await self._wait_for_tasks(state.incident_id)
            return "continue"
        state = await self.store.get(state.incident_id)
        task = next(iter(state.tasks_in_round(phase)), None)
        data = ((await self._task_result(task.id)) if task else {}).get("data") or {}
        passed = bool(data.get("passed"))
        verification = {"passed": passed, "checks": data.get("checks", []),
                        "summary": task.summary if task and task.summary else ("verification task failed" if not passed else "")}
        if passed:
            await self._append(state.incident_id, ev("verification.completed", "verification-agent", verification=verification),
                                    ev("status.changed", "commander", to=IncidentStatus.RESOLVED.value))
        elif state.remediation_attempts < MAX_REMEDIATION_ATTEMPTS:
            await self._start_round(state, [TaskSpec(agent=a, focus=f, service=s, reason="re-investigate: verification failed")
                                            for a, f, s in TRIAGE_TASKS], IncidentStatus.INVESTIGATING,
                                    extra=[ev("verification.completed", "verification-agent", verification=verification)])
        else:
            await self._append(state.incident_id, ev("verification.completed", "verification-agent", verification=verification),
                                    ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value,
                                       escalation_reason="symptoms persist after remediation"))
        return "continue"


__all__ = ["SPECIAL_AGENTS", "Commander", "Diagnosis"]
