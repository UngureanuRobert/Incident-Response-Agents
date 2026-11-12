"""Incident events and the reducer that folds them into IncidentState.

The event log is the source of truth; the state snapshot is a cache that can always be
rebuilt with `replay(events)`. The reducer is pure and deterministic.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from .models import (
    ActionProposal,
    Alert,
    Budget,
    Diagnosis,
    Evidence,
    Hypothesis,
    IncidentState,
    IncidentStatus,
    TaskRecord,
    Verification,
    utcnow,
)


class Event(BaseModel):
    type: str
    actor: str = "system"
    payload: dict[str, Any] = Field(default_factory=dict)
    at: datetime = Field(default_factory=utcnow)


def ev(type_: str, actor: str = "system", **payload: Any) -> Event:
    return Event(type=type_, actor=actor, payload=payload)


class ReducerError(ValueError):
    pass


def apply(state: IncidentState | None, event: Event, seq: int) -> IncidentState:
    p = event.payload
    t = event.type

    if t == "incident.created":
        if state is not None:
            raise ReducerError("incident already exists")
        state = IncidentState(
            incident_id=p["incident_id"], title=p["title"], severity=p.get("severity", "high"),
            service=p.get("service"), environment=p.get("environment", "lab"), planner=p.get("planner", "heuristic"),
            created_at=event.at, start_time=p.get("start_time") or event.at, budget=Budget(**(p.get("budget") or {})),
        )
        for raw in p.get("alerts", []):
            alert = Alert(**raw)
            state.alerts[alert.fingerprint] = alert
    elif state is None:
        raise ReducerError(f"event {t} before incident.created")
    elif t == "alert.attached":
        alert = Alert(**p["alert"])
        state.alerts[alert.fingerprint] = alert
        if alert.starts_at < state.start_time:
            state.start_time = alert.starts_at
    elif t == "alert.resolved":
        if p["fingerprint"] in state.alerts:
            alert = state.alerts[p["fingerprint"]]
            state.alerts[p["fingerprint"]] = alert.model_copy(update={
                "status": "resolved", "ends_at": datetime.fromisoformat(p["ends_at"]) if p.get("ends_at") else None})
    elif t == "status.changed":
        state.status = IncidentStatus(p["to"])
        if state.status == IncidentStatus.RESOLVED:
            state.resolved_at = event.at
        if p.get("escalation_reason"):
            state.escalation_reason = p["escalation_reason"]
        if p.get("failure"):
            state.failure = p["failure"]
    elif t == "round.started":
        state.round = p["round"]
        state.budget.used_rounds = max(state.budget.used_rounds, p["round"])
    elif t == "phase.started":
        state.phase_round = p["round"]
    elif t == "task.dispatched":
        task = TaskRecord(**{"created_at": event.at, **p["task"]})
        state.tasks[task.id] = task
    elif t == "task.started":
        task = state.tasks.get(p["task_id"])
        if task and task.status in ("queued", "running"):  # a late start from a fenced-off worker never reopens a task
            task.status = "running"
            task.attempt = p.get("attempt", task.attempt + 1)
            task.worker = p.get("worker")
            task.started_at = task.started_at or event.at
    elif t == "task.retrying":
        task = state.tasks.get(p["task_id"])
        if task:
            task.status = "queued"
            task.error = p.get("error")
    elif t == "task.completed":
        task = state.tasks.get(p["task_id"])
        if task:
            task.status = p["status"]
            task.finished_at = event.at
            task.duration_ms = p.get("duration_ms")
            task.error = p.get("error")
            task.summary = p.get("summary")
            task.evidence_ids = p.get("evidence_ids", [])
            task.tool_calls = p.get("tool_calls", 0)
    elif t == "evidence.added":
        evidence = Evidence(**{"observed_at": event.at, **p["evidence"]})
        if not evidence.id:
            evidence.id = f"E{state.next_evidence}"
        number = int(evidence.id[1:]) if evidence.id[1:].isdigit() else state.next_evidence
        state.next_evidence = max(state.next_evidence, number + 1)
        state.evidence[evidence.id] = evidence
    elif t == "tool.called":
        pass  # audit detail lives in the tool_calls table; usage is counted by budget.used
    elif t == "budget.used":
        b = state.budget
        b.used_tool_calls += p.get("tool_calls", 0)
        b.used_llm_calls += p.get("llm_calls", 0)
        b.used_tokens_in += p.get("tokens_in", 0)
        b.used_tokens_out += p.get("tokens_out", 0)
        b.used_cost_usd = round(b.used_cost_usd + p.get("cost_usd", 0.0), 6)
    elif t == "llm.called":
        pass
    elif t == "decision.made":
        decision = dict(p)
        state.decisions = [d for d in state.decisions if d.get("round") != decision["round"]] + [decision]
        # The decision carries the planner's full hypothesis set; hypotheses it dropped are kept as rejected.
        mentioned: set[str] = set()
        for raw in p.get("hypotheses", []):
            hyp = Hypothesis(**raw)
            if not hyp.id:
                hyp.id = f"H{state.next_hypothesis}"
            number = int(hyp.id[1:]) if hyp.id[1:].isdigit() else state.next_hypothesis
            state.next_hypothesis = max(state.next_hypothesis, number + 1)
            state.hypotheses[hyp.id] = hyp
            mentioned.add(hyp.id)
        for hid, hyp in state.hypotheses.items():
            if hid not in mentioned and hyp.status == "active":
                hyp.status = "rejected"
                hyp.rationale = (hyp.rationale + " | dropped by planner").strip(" |")
    elif t == "diagnosis.concluded":
        state.diagnosis = Diagnosis(**{"concluded_at": event.at, **p["diagnosis"]})
        if state.diagnosis.hypothesis_id and state.diagnosis.hypothesis_id in state.hypotheses:
            state.hypotheses[state.diagnosis.hypothesis_id].status = "confirmed"
    elif t == "action.proposed":
        action = ActionProposal(**{"created_at": event.at, **p["action"]})
        if not action.id:
            action.id = f"A{state.next_action}"
        number = int(action.id[1:]) if action.id[1:].isdigit() else state.next_action
        state.next_action = max(state.next_action, number + 1)
        state.actions[action.id] = action
    elif t in ("action.approved", "action.rejected"):
        action = state.actions[p["action_id"]]
        action.status = "approved" if t == "action.approved" else "rejected"
        action.decided_by = p.get("by")
        action.decided_at = event.at
        action.decision_reason = p.get("reason")
        if t == "action.rejected":
            state.excluded_actions = sorted(set(state.excluded_actions) | {f"{action.type}:{action.target}"})
    elif t == "action.executing":
        state.actions[p["action_id"]].status = "executing"
    elif t == "action.completed":
        action = state.actions[p["action_id"]]
        action.status = p["status"]
        action.result = p.get("result")
    elif t == "action.expired":
        state.actions[p["action_id"]].status = "expired"
    elif t == "remediation.attempted":
        state.remediation_attempts += 1
    elif t == "verification.completed":
        state.verification = Verification(**{"at": event.at, **p["verification"]})
    elif t == "note.added":
        pass
    else:
        raise ReducerError(f"unknown event type {t}")

    state.updated_at = event.at
    state.last_seq = seq
    return state


def replay(events: list[Event]) -> IncidentState:
    state: IncidentState | None = None
    for seq, event in enumerate(events, start=1):
        state = apply(state, event, seq)
    if state is None:
        raise ReducerError("no events")
    return state
