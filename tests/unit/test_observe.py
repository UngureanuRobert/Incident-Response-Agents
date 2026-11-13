"""Watchful waiting: re-observation rounds and evidence supersession."""

from incident_agents.domain.models import TaskRecord, TaskSpec
from incident_agents.orchestrator.heuristic import HeuristicPlanner, candidate_checks

from ..conftest import evidence as E
from ..conftest import state_with


def _task(task_id: str, round_: int, agent: str, focus: str, service: str | None = None, status: str = "succeeded") -> TaskRecord:
    return TaskRecord(id=task_id, round=round_, spec=TaskSpec(agent=agent, focus=focus, service=service), status=status)


def _exhausted_ambiguous_state():
    """Weak, ambiguous symptoms after every discriminating check has already run."""
    state = state_with(E("E1", "latency_elevated", "gateway", "metrics", 0.5), round=3)
    planner = HeuristicPlanner()
    for i, (_, spec) in enumerate(candidate_checks(state, planner.rank(state))):
        state.tasks[f"t{i}"] = TaskRecord(id=f"t{i}", round=2, spec=spec, status="succeeded")
    return state


async def test_ambiguous_evidence_without_checks_left_observes_before_escalating():
    state = _exhausted_ambiguous_state()
    decision = await HeuristicPlanner(max_observations=2, observe_after_s=45).decide(state)
    assert decision.decision == "observe"
    assert decision.observe_after_s == 45
    keys = {t.key() for t in decision.next_tasks}
    assert "metrics.golden_signals:*" in keys  # completed checks are deliberately repeated
    assert len(decision.next_tasks) <= state.budget.max_tasks_per_round


async def test_observation_limit_falls_back_to_partial_conclusion_or_escalation():
    state = _exhausted_ambiguous_state()
    state.decisions = [{"round": 1, "decision": "observe"}, {"round": 2, "decision": "observe"}]
    decision = await HeuristicPlanner(max_observations=2).decide(state)
    assert decision.decision in ("escalate", "conclude")


async def test_budget_exhaustion_never_waits():
    state = _exhausted_ambiguous_state()
    decision = await HeuristicPlanner().decide(state, budget_reason="tool-call budget exhausted")
    assert decision.decision in ("escalate", "conclude")


def test_reobserved_check_supersedes_its_earlier_evidence():
    early = E("E1", "db_pool_normal", "payment", "metrics", 0.7, polarity="normal")
    early.task_id = "t1"
    late = E("E2", "db_pool_saturated", "payment", "metrics", 0.9)
    late.task_id = "t3"
    other = E("E3", "recent_deployment", "payment", "changes", 0.85)
    other.task_id = "t2"
    state = state_with(early, late, other, round=3)
    state.tasks = {
        "t1": _task("t1", 1, "metrics", "saturation", "payment"),
        "t2": _task("t2", 1, "change", "recent_changes"),
        "t3": _task("t3", 3, "metrics", "saturation", "payment"),
    }
    assert state.superseded_tasks() == {"t1"}
    assert {e.id for e in state.current_evidence()} == {"E2", "E3"}


def test_failed_reobservation_keeps_the_earlier_evidence():
    early = E("E1", "db_pool_normal", "payment", "metrics", 0.7, polarity="normal")
    early.task_id = "t1"
    state = state_with(early, round=3)
    state.tasks = {"t1": _task("t1", 1, "metrics", "saturation", "payment"),
                   "t3": _task("t3", 3, "metrics", "saturation", "payment", status="timed_out")}
    assert [e.id for e in state.current_evidence()] == ["E1"]


def _signature(category: str):
    from incident_agents.orchestrator.signatures import SIGNATURES
    return next(s for s in SIGNATURES if s.category == category)


def test_reobservation_retests_a_change_anchored_hypothesis_an_early_check_refuted():
    """A CPU regression ramps up after the rollout: a saturation check run right after the alert sees a normal CPU,
    the hypothesis drops out of the lead, and the re-observation must measure that component again, even when other
    change-anchored hypotheses (two bad-config ones refuted by healthy workloads) compete for the round's task cap."""
    from incident_agents.orchestrator.heuristic import Scored

    def ev(eid, signal, service, source, strength, task, **kw):
        e = E(eid, signal, service, source, strength, **kw)
        e.task_id = task
        return e

    catalog_deploy = ev("E1", "recent_deployment", "catalog", "changes", 0.85, "t1-chan", minutes_before_onset=-0.2, image_changed=True)
    checkout_deploy = ev("E2", "recent_deployment", "checkout", "changes", 0.85, "t1-chan", minutes_before_onset=1.3, image_changed=True)
    cpu_catalog = ev("E3", "cpu_normal", "catalog", "metrics", 0.8, "t2-sat-catalog", polarity="normal")
    cpu_checkout = ev("E4", "cpu_normal", "checkout", "metrics", 0.8, "t2-sat-checkout", polarity="normal")
    healthy = ev("E5", "runtime_healthy", None, "runtime", 0.6, "t1-runt", polarity="normal")
    healthy_checkout = ev("E6", "runtime_healthy", "checkout", "runtime", 0.6, "t3-detail-checkout", polarity="normal")
    healthy_catalog = ev("E7", "runtime_healthy", "catalog", "runtime", 0.6, "t3-detail-catalog", polarity="normal")
    state = state_with(catalog_deploy, checkout_deploy, cpu_catalog, cpu_checkout, healthy, healthy_checkout, healthy_catalog, round=4)
    state.tasks = {
        "t1-chan": _task("t1-chan", 1, "change", "recent_changes"),
        "t1-runt": _task("t1-runt", 1, "runtime", "workload_health"),
        "t2-sat-catalog": _task("t2-sat-catalog", 2, "metrics", "saturation", "catalog"),
        "t2-sat-checkout": _task("t2-sat-checkout", 2, "metrics", "saturation", "checkout"),
        "t3-detail-checkout": _task("t3-detail-checkout", 3, "runtime", "workload_detail", "checkout"),
        "t3-detail-catalog": _task("t3-detail-catalog", 3, "runtime", "workload_detail", "catalog"),
    }
    scored = [
        Scored(_signature("bad_release_regression"), "checkout", 2.1, support=[checkout_deploy], probability=0.22),
        Scored(_signature("bad_release_regression"), "catalog", 2.1, support=[catalog_deploy], probability=0.22),
        Scored(_signature("bad_config_deploy"), "checkout", 0.8, support=[checkout_deploy], against=[healthy, healthy_checkout], probability=0.07),
        Scored(_signature("bad_config_deploy"), "catalog", 0.8, support=[catalog_deploy], against=[healthy, healthy_catalog], probability=0.07),
        Scored(_signature("cpu_saturation_regression"), "catalog", 0.6, support=[catalog_deploy], against=[cpu_catalog], probability=0.06),
        Scored(_signature("cpu_saturation_regression"), "checkout", 0.6, support=[checkout_deploy], against=[cpu_checkout], probability=0.06),
    ]
    keys = [t.key() for t in HeuristicPlanner().reobservation(state, scored)]
    assert len(keys) <= state.budget.max_tasks_per_round
    assert {"metrics.saturation:catalog", "metrics.saturation:checkout"} <= set(keys)
    assert keys[:2] == ["metrics.golden_signals:*", "logs.error_patterns:*"]

    # without a change of its own component behind it, a refuted outsider is not re-tested
    unanchored = Scored(_signature("cpu_saturation_regression"), "catalog", 0.6, support=[E("E9", "latency_elevated", "catalog")],
                        against=[cpu_catalog], probability=0.06)
    keys = [t.key() for t in HeuristicPlanner().reobservation(state, [*scored[:2], unanchored])]
    assert "metrics.saturation:catalog" not in keys


def _commander():
    from incident_agents.orchestrator.commander import Commander

    commander = Commander.__new__(Commander)  # only the planner fallback is exercised: no store or queues needed
    commander.heuristic = HeuristicPlanner(max_observations=2)
    return commander


async def test_a_planner_fallback_runs_the_heuristic_checks_instead_of_settling_early():
    """An LLM planner that only re-proposes completed checks must not end the investigation while the heuristic
    planner still has discriminating checks to run."""
    from incident_agents.domain.models import Decision

    state = state_with(E("E1", "latency_elevated", "gateway", "metrics", 0.5), round=1)
    llm = Decision(round=1, planner="hybrid", assessment="", hypotheses=[], decision="investigate")
    decision, tasks = await _commander()._fallback(state, llm, "hybrid planner proposed no valid new checks")
    assert decision.planner == "heuristic" and decision.decision == "investigate"
    assert tasks and not {t.key() for t in tasks} & set(state.completed_checks())
    assert decision.fallback_reason == "hybrid planner proposed no valid new checks"


async def test_a_planner_fallback_with_nothing_left_to_run_settles():
    from incident_agents.domain.models import Decision

    state = _exhausted_ambiguous_state()
    state.decisions = [{"round": 1, "decision": "observe"}, {"round": 2, "decision": "observe"}]
    llm = Decision(round=3, planner="llm", assessment="", hypotheses=[], decision="observe", fallback_reason="earlier note")
    decision, tasks = await _commander()._fallback(state, llm, "observation limit reached")
    assert decision.decision in ("conclude", "escalate") and tasks == []
    assert decision.fallback_reason == "earlier note | observation limit reached"
