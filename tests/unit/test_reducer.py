from datetime import UTC, datetime

import pytest

from incident_agents.domain.events import ReducerError, apply, ev, replay
from incident_agents.domain.models import IncidentStatus, TaskRecord, TaskSpec


def created(**kw):
    payload = {"incident_id": "INC-1", "title": "checkout errors", "severity": "critical", "service": "checkout",
               "start_time": "2026-11-11T10:00:00+00:00", "planner": "heuristic", "budget": {"max_rounds": 4}}
    payload.update(kw)
    return ev("incident.created", "test", **payload)


def test_replay_is_deterministic_and_assigns_ids():
    task = TaskRecord(id="t1", round=1, spec=TaskSpec(agent="metrics", focus="golden_signals"))
    events = [
        created(),
        ev("round.started", round=1),
        ev("task.dispatched", task=task.model_dump(mode="json")),
        ev("evidence.added", evidence={"source": "metrics", "agent": "metrics", "signal": "error_rate_elevated", "service": "checkout", "summary": "x"}),
        ev("evidence.added", evidence={"source": "logs", "agent": "logs", "signal": "new_error_pattern", "service": "payment", "summary": "y"}),
        ev("task.completed", task_id="t1", status="succeeded", evidence_ids=["E1", "E2"], tool_calls=3),
        ev("budget.used", tool_calls=3),
    ]
    a, b = replay(events), replay(events)
    assert a.model_dump() == b.model_dump()
    assert list(a.evidence) == ["E1", "E2"]
    assert a.tasks["t1"].status == "succeeded"
    assert a.budget.used_tool_calls == 3
    assert a.budget.max_rounds == 4
    assert a.last_seq == len(events)


def test_decision_rejects_dropped_hypotheses():
    state = replay([created()])
    state = apply(state, ev("decision.made", round=1, hypotheses=[
        {"id": "H1", "category": "db_pool_exhaustion", "component": "payment", "statement": "s", "confidence": 0.6},
        {"id": "H2", "category": "cpu_saturation_regression", "component": "payment", "statement": "s", "confidence": 0.3},
    ]), 2)
    state = apply(state, ev("decision.made", round=2, hypotheses=[
        {"id": "H1", "category": "db_pool_exhaustion", "component": "payment", "statement": "s", "confidence": 0.9},
    ]), 3)
    assert state.hypotheses["H1"].confidence == 0.9
    assert state.hypotheses["H2"].status == "rejected"
    assert len(state.decisions) == 2


def test_action_lifecycle_and_rejection_excludes_action():
    state = replay([created()])
    state = apply(state, ev("action.proposed", action={"type": "rollback_deployment", "target": "payment"}), 2)
    assert "A1" in state.actions
    state = apply(state, ev("action.rejected", action_id="A1", by="operator-key", reason="not now"), 3)
    assert state.actions["A1"].status == "rejected"
    assert "rollback_deployment:payment" in state.excluded_actions


def test_status_resolved_sets_resolved_at():
    state = replay([created(), ev("status.changed", to="resolved")])
    assert state.status == IncidentStatus.RESOLVED
    assert state.terminal and state.resolved_at is not None


def test_events_before_creation_are_rejected():
    with pytest.raises(ReducerError):
        apply(None, ev("round.started", round=1), 1)
    with pytest.raises(ReducerError):
        apply(replay([created()]), ev("no.such.event"), 2)


def test_alert_resolution_keeps_types():
    alert = {"fingerprint": "f1", "name": "GatewayErrorRateHigh", "starts_at": datetime(2026, 11, 11, 10, tzinfo=UTC).isoformat()}
    state = replay([created(alerts=[alert]), ev("alert.resolved", fingerprint="f1", ends_at="2026-11-11T10:05:00+00:00")])
    assert state.alerts["f1"].status == "resolved"
    assert isinstance(state.alerts["f1"].ends_at, datetime)
    state.model_dump_json()  # no serializer warnings/errors
