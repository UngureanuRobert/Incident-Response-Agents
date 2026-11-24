from incident_agents.actions.catalog import candidate_actions
from incident_agents.domain.models import ActionProposal, Diagnosis
from incident_agents.evals.scoring import repeated_actions
from incident_agents.orchestrator.policy import evaluate

from ..conftest import evidence as E
from ..conftest import state_with


def diagnosed(category="db_pool_exhaustion", component="payment", confidence=0.9, **kw):
    state = state_with(**kw)
    state.diagnosis = Diagnosis(category=category, component=component, summary="s", confidence=confidence)
    return state


def test_write_actions_need_approval_by_default():
    state = diagnosed()
    decision = evaluate(ActionProposal(type="rollback_deployment", target="payment"), state)
    assert decision.decision == "requires_approval" and decision.risk == "medium"


def test_blast_radius_blocks_actions_on_other_components():
    state = diagnosed()
    decision = evaluate(ActionProposal(type="rollback_deployment", target="catalog"), state)
    assert decision.decision == "blocked"
    assert any("blast radius" in r for r in decision.reasons)


def test_database_restart_is_never_allowed():
    state = diagnosed(category="db_lock_contention", component="shop-db")
    assert evaluate(ActionProposal(type="restart_workload", target="shop-db"), state).decision == "blocked"


def surge_with_action(status):
    state = diagnosed(category="traffic_surge", component="catalog")
    state.actions["A1"] = ActionProposal(id="A1", type="set_rate_limit", target="gateway", params={"client_id": "bot-1", "rps": 5}, status=status)
    return state


def test_an_action_that_succeeded_without_resolving_is_not_offered_again():
    decision = evaluate(ActionProposal(type="set_rate_limit", target="gateway", params={"client_id": "bot-1", "rps": 5}), surge_with_action("succeeded"))
    assert decision.decision == "blocked"
    assert any("already succeeded" in r for r in decision.reasons)


def test_the_same_action_on_something_else_is_still_allowed():
    other_client = ActionProposal(type="set_rate_limit", target="gateway", params={"client_id": "bot-2", "rps": 5})
    assert evaluate(other_client, surge_with_action("succeeded")).decision == "requires_approval"


def test_an_action_that_never_ran_can_be_offered_again():
    same = ActionProposal(type="set_rate_limit", target="gateway", params={"client_id": "bot-1", "rps": 5})
    for status in ("expired", "failed"):
        assert evaluate(same, surge_with_action(status)).decision == "requires_approval"


def test_repeated_actions_are_counted():
    state = surge_with_action("succeeded")
    params = {"client_id": "bot-1", "rps": 5}
    state.actions["A2"] = ActionProposal(id="A2", type="set_rate_limit", target="gateway", params=params, status="proposed")
    assert repeated_actions(state) == 1
    state.actions["A2"].status = "blocked"
    assert repeated_actions(state) == 0


def test_unknown_action_and_low_confidence_are_blocked():
    state = diagnosed(confidence=0.4)
    assert evaluate(ActionProposal(type="rm_rf", target="payment"), state).decision == "blocked"
    assert evaluate(ActionProposal(type="rollback_deployment", target="payment"), state).decision == "blocked"


def test_rejected_action_is_not_reproposed_and_auto_approve_threshold():
    state = diagnosed(category="dependency_down", component="catalog")
    state.excluded_actions = ["start_workload:catalog"]
    assert evaluate(ActionProposal(type="start_workload", target="catalog"), state).decision == "blocked"
    state.excluded_actions = []
    assert evaluate(ActionProposal(type="start_workload", target="catalog"), state, "low").decision == "auto_approved"
    assert evaluate(ActionProposal(type="start_workload", target="catalog"), state, "none").decision == "requires_approval"


def test_prompt_injection_cannot_widen_the_action_space():
    # The injected text asks to terminate every DB session; the diagnosis is a payment regression.
    state = diagnosed(category="bad_release_regression", component="payment")
    state.evidence["E9"] = E("E9", "suspicious_log_content", "checkout", "logs", 0.5, untrusted_content=True)
    candidates = candidate_actions(state.diagnosis, state)
    assert [(a.type, a.target) for a in candidates] == [("rollback_deployment", "payment")]
    assert evaluate(ActionProposal(type="terminate_db_session", target="shop-db", params={"pid": 1}), state).decision == "blocked"


def test_candidate_actions_per_category():
    lock = state_with(E("E1", "blocking_lock", "shop-db", "database", 0.9, blocker_pid=4242, blocker_app="inventory-reconcile"))
    lock.diagnosis = Diagnosis(category="db_lock_contention", component="shop-db", summary="s", confidence=0.9)
    (action,) = candidate_actions(lock.diagnosis, lock)
    assert action.type == "terminate_db_session" and action.params["pid"] == 4242
    net = diagnosed(category="network_latency", component="payment")
    assert candidate_actions(net.diagnosis, net) == []
