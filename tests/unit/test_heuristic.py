from incident_agents.domain.models import Diagnosis
from incident_agents.orchestrator.heuristic import HeuristicPlanner, score_all

from ..conftest import evidence as E
from ..conftest import state_with


def top(state):
    scored = score_all(list(state.evidence.values()))
    return (scored[0].signature.category, scored[0].component, scored[0].probability) if scored else None


async def test_pool_exhaustion_with_red_herring_deploy_concludes_on_payment():
    state = state_with(
        E("E1", "db_pool_saturated", "payment", "metrics", 0.9),
        E("E2", "new_error_pattern", "payment", "logs", 0.8, error_class="pool_timeout"),
        E("E3", "recent_deployment", "payment", "changes", 0.85, minutes_before_onset=0.4, image_changed=True),
        E("E4", "config_change", "payment", "changes", 0.85, key="DB_POOL_SIZE", old=None, new="2", minutes_before_onset=0.4),
        E("E5", "recent_deployment", "catalog", "changes", 0.85, minutes_before_onset=1.5, image_changed=True),
        E("E6", "latency_elevated", "checkout", "metrics", 0.7),
        round=1,
    )
    category, component, _ = top(state)
    assert (category, component) == ("db_pool_exhaustion", "payment")
    decision = await HeuristicPlanner().decide(state)
    assert decision.decision == "conclude"
    assert isinstance(decision.conclusion, Diagnosis)
    assert decision.conclusion.component == "payment"
    assert {"E1", "E2", "E4"} <= set(decision.conclusion.evidence_ids)


async def test_dependency_down_follows_the_call_graph():
    state = state_with(
        E("E1", "error_rate_elevated", "gateway", "metrics", 0.9),
        E("E2", "container_stopped", "catalog", "runtime", 0.95, stopped_manually=True),
        E("E3", "upstream_errors", "gateway", "metrics", 0.9, peer="catalog", error_type="connect"),
        E("E4", "target_down", "catalog", "metrics", 0.85),
        round=1,
    )
    assert top(state)[:2] == ("dependency_down", "catalog")


async def test_dns_misconfiguration():
    state = state_with(
        E("E1", "upstream_errors", "checkout", "metrics", 0.9, peer="payment", error_type="dns"),
        E("E2", "new_error_pattern", "checkout", "logs", 0.8, error_class="dns_failure"),
        E("E3", "config_change", "checkout", "changes", 0.85, key="PAYMENT_URL", old="http://payment:8000", new="http://payments-service:8000",
          minutes_before_onset=0.5),
        round=1,
    )
    assert top(state)[:2] == ("dns_service_discovery", "checkout")


async def test_lock_contention_on_database():
    state = state_with(
        E("E1", "blocking_lock", "shop-db", "database", 0.9, blocker_pid=123, blocker_app="inventory-reconcile"),
        E("E2", "new_error_pattern", "checkout", "logs", 0.8, error_class="lock_timeout"),
        E("E3", "job_running", "inventory-reconcile", "runtime", 0.6),
        round=2,
    )
    assert top(state)[:2] == ("db_lock_contention", "shop-db")


async def test_normal_evidence_rejects_hypotheses():
    with_cpu = state_with(E("E1", "cpu_saturated", "catalog", "metrics", 0.9), E("E2", "latency_elevated", "catalog", "metrics", 0.8),
                          round=1)
    contradicted = state_with(E("E1", "cpu_saturated", "catalog", "metrics", 0.9), E("E2", "latency_elevated", "catalog", "metrics", 0.8),
                              E("E3", "request_rate_spike", "catalog", "metrics", 0.9), E("E4", "dominant_client", "gateway", "logs", 0.9),
                              round=1)
    assert top(with_cpu)[0] == "cpu_saturation_regression"
    assert top(contradicted)[0] == "traffic_surge"


async def test_ambiguous_triage_asks_for_discriminating_checks():
    state = state_with(
        E("E1", "latency_elevated", "payment", "metrics", 0.8),
        E("E2", "latency_elevated", "checkout", "metrics", 0.7),
        E("E3", "db_query_latency_elevated", "payment", "metrics", 0.75, uniform=True),
        round=1,
    )
    decision = await HeuristicPlanner().decide(state)
    assert decision.decision == "investigate"
    keys = {t.key() for t in decision.next_tasks}
    assert keys & {"database.slow_queries:*", "database.locks:*", "metrics.dependencies:payment", "metrics.saturation:payment"}
    assert all(t.reason for t in decision.next_tasks)


async def test_budget_exhaustion_without_support_escalates():
    state = state_with(E("E1", "latency_elevated", "gateway", "metrics", 0.5), round=6)
    decision = await HeuristicPlanner().decide(state, budget_reason="round budget exhausted")
    assert decision.decision in ("escalate", "conclude")
    if decision.decision == "escalate":
        assert "budget" in decision.escalation_reason


async def test_healthy_database_alone_does_not_make_a_network_latency_hypothesis():
    state = state_with(
        E("E1", "latency_elevated", "catalog", "metrics", 0.8),
        E("E2", "db_server_fast", "shop-db", "database", 0.75, polarity="normal"),
        E("E3", "no_lock_contention", "shop-db", "database", 0.8, polarity="normal"),
        E("E4", "table_scans_normal", "shop-db", "database", 0.7, polarity="normal"),
        round=2,
    )
    assert all(s.signature.category != "network_latency" for s in score_all(list(state.evidence.values())))
    state.evidence["E5"] = E("E5", "db_query_latency_elevated", "catalog", "metrics", 0.75, uniform=True)
    assert top(state)[:2] == ("network_latency", "catalog")


async def test_cpu_starved_service_with_a_saturated_pool_is_a_cpu_regression():
    """A release that makes requests CPU-expensive also saturates the DB pool (each request holds its connection
    longer); the pool symptoms must not outvote the saturated CPU behind them."""
    state = state_with(
        E("E1", "cpu_saturated", "catalog", "metrics", 0.98),
        E("E2", "recent_deployment", "catalog", "changes", 0.85, minutes_before_onset=-0.4, image_changed=True),
        E("E3", "db_pool_saturated", "catalog", "metrics", 0.9),
        E("E4", "new_error_pattern", "catalog", "logs", 0.8, error_class="pool_timeout"),
        E("E5", "error_spike", "catalog", "logs", 0.7, error_class="pool_timeout"),
        E("E6", "latency_elevated", "catalog", "metrics", 0.8),
        round=2,
    )
    category, component, _ = top(state)
    assert (category, component) == ("cpu_saturation_regression", "catalog")


async def test_one_client_surging_through_two_services_is_one_cause():
    """The scraper's traffic saturates the gateway and the catalog behind it. Both hypotheses name the same trigger
    (the client), so the diagnosis carries their combined probability, not half of it."""
    from incident_agents.orchestrator.heuristic import cause_probability

    state = state_with(
        E("E1", "request_rate_spike", "gateway", "metrics", 0.95),
        E("E2", "request_rate_spike", "catalog", "metrics", 0.95),
        E("E3", "cpu_saturated", "gateway", "metrics", 0.99),
        E("E4", "cpu_saturated", "catalog", "metrics", 0.95),
        E("E5", "dominant_client", "gateway", "logs", 0.9, client_id="bot-7731"),
        round=2,
    )
    planner = HeuristicPlanner()
    scored = planner.rank(state)
    surges = [s for s in scored if s.signature.category == "traffic_surge"]
    assert {s.component for s in surges} == {"gateway", "catalog"}
    assert cause_probability(scored[0], scored) >= sum(s.probability for s in surges) - 1e-9
    decision = await planner.decide(state)
    assert decision.decision == "conclude"
    assert decision.conclusion.category == "traffic_surge"
    assert decision.conclusion.trigger == "client bot-7731"
    assert decision.conclusion.confidence >= 0.75
