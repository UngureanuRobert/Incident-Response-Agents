"""Specialist agent logic on synthetic telemetry (no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from incident_agents.agents.change_agent import ChangeAgent
from incident_agents.agents.database_agent import DatabaseAgent
from incident_agents.agents.remediation_agent import RemediationAgent
from incident_agents.agents.tracing_agent import TracingAgent
from incident_agents.agents.verification_agent import VerificationAgent
from incident_agents.analysis.traces import unknown_hosts
from incident_agents.domain.models import ActionProposal, Diagnosis, TaskSpec
from incident_agents.orchestrator.policy import evaluate
from incident_agents.tools.base import Telemetry, ToolContext
from incident_agents.tools.sources import Span, TraceSummary

from ..conftest import evidence, make_state, state_with

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
ONSET = NOW - timedelta(minutes=2)


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class Metrics:
    def __init__(self, series: dict[str, dict[tuple, list[tuple[float, float]]]]) -> None:
        self.series = series

    async def range(self, metric_id, start, end, step=15):
        return self.series.get(metric_id, {})


class Database:
    """Returns successive samples per query name (the last one repeats)."""

    def __init__(self, samples: dict[str, list[list[dict]]]) -> None:
        self.samples = samples
        self.calls: dict[str, int] = {}

    async def query(self, name: str):
        n = self.calls.get(name, 0)
        self.calls[name] = n + 1
        options = self.samples.get(name, [[]])
        return options[min(n, len(options) - 1)]


class Lab:
    def __init__(self, changes: list[dict] | None = None, history: dict[str, list[dict]] | None = None,
                 events: list[dict] | None = None) -> None:
        self._changes = changes or []
        self._history = history or {}
        self._events = events or []

    async def events(self, since, until=None, workload=None):
        return [e for e in self._events if e["at"] >= since.timestamp() and (not workload or e["workload"] == workload)]

    async def dry_run_rollback(self, workload, to_revision=None):
        history = self._history[workload]
        current = history[-1]
        target = next(r for r in reversed(history[:-1])
                      if (to_revision is None and (r["image"], r["env"]) != (current["image"], current["env"])) or r["revision"] == to_revision)
        same = (target["image"], target["env"]) == (current["image"], current["env"])
        return {"workload": workload, "current": current, "target": target, "diff": {} if same else {"image": [current["image"], target["image"]]}}

    async def changes(self, since, until=None):
        return self._changes

    async def history(self, workload):
        return self._history.get(workload, [])

    async def secrets(self):
        return []


class Traces:
    def __init__(self, traces: dict[str, list[Span]]) -> None:
        self.traces = traces

    async def search(self, start, end, service=None, errors_only=False, min_duration_ms=None, limit=20):
        return [TraceSummary(tid, "gateway", "POST /api/checkout", NOW, 2000.0) for tid in self.traces][:limit]

    async def get(self, trace_id):
        return self.traces[trace_id]


def ctx(agent: str, *, metrics=None, database=None, lab=None, traces=None) -> ToolContext:
    telemetry = Telemetry(metrics=metrics or Metrics({}), logs=None, traces=traces, lab=lab or Lab(),  # type: ignore[arg-type]
                          database=database or Database({}), clock=Clock())
    return ToolContext(incident_id="INC-T", task_id="t1", agent=agent, telemetry=telemetry, onset=ONSET, budget_remaining=50)


def at(minutes_before_onset: float) -> float:
    return (ONSET - timedelta(minutes=minutes_before_onset)).timestamp()


# ------------------------------------------------------------------------------------------------ database agent
async def test_pool_full_but_no_server_sessions_is_a_leak():
    points = [(NOW.timestamp(), 20.0)]
    metrics = Metrics({"pool_in_use": {("payment",): points}, "pool_max": {("payment",): points}})
    db = Database({"connections_by_app": [[{"application_name": "checkout-service", "usename": "checkout", "state": "idle",
                                            "connections": 4, "max_state_age_s": 1}]],
                   "settings": [[{"max_connections": 150}]]})
    report = await DatabaseAgent().run(TaskSpec(agent="database", focus="connections"), ctx("database", metrics=metrics, database=db),
                                       make_state())
    leak = [e for e in report.evidence if e.signal == "pool_connections_unaccounted"]
    assert leak and leak[0].service == "payment" and leak[0].attributes["server_sessions"] == 0


async def test_small_pool_at_capacity_with_matching_sessions_is_not_a_leak():
    metrics = Metrics({"pool_in_use": {("payment",): [(NOW.timestamp(), 2.0)]}, "pool_max": {("payment",): [(NOW.timestamp(), 2.0)]}})
    db = Database({"connections_by_app": [[{"application_name": "payment-service", "usename": "payment", "state": "active",
                                            "connections": 2, "max_state_age_s": 1}]],
                   "settings": [[{"max_connections": 150}]]})
    report = await DatabaseAgent().run(TaskSpec(agent="database", focus="connections"), ctx("database", metrics=metrics, database=db),
                                       make_state())
    assert not [e for e in report.evidence if e.signal == "pool_connections_unaccounted"]


async def test_recent_statement_regression_is_found_despite_a_low_lifetime_mean():
    query = "SELECT id FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT $2"
    first = [{"queryid": "1", "query": query, "calls": 1000, "mean_ms": 0.1, "total_ms": 100.0, "rows": 1}]
    second = [{"queryid": "1", "query": query, "calls": 1010, "mean_ms": 0.5, "total_ms": 4100.0, "rows": 1}]  # 10 calls x 400 ms
    db = Database({"top_statements": [first, second], "active_queries": [[]]})
    report = await DatabaseAgent().run(TaskSpec(agent="database", focus="slow_queries"), ctx("database", database=db), make_state())
    slow = [e for e in report.evidence if e.signal == "slow_statement"]
    assert slow and abs(slow[0].value - 0.4) < 1e-6
    assert slow[0].attributes["index_advice"] == {"table": "orders", "columns": ["customer_id", "created_at DESC"]}


async def test_seq_scans_on_a_big_table_are_found_after_a_statistics_reset():
    def row(seq, read, at_s):
        return {"relname": "orders", "seq_scan": seq, "seq_tup_read": read, "idx_scan": 5, "n_live_tup": 1500,
                "reltuples": 3_000_000, "sampled_at": at_s}

    db = Database({"table_stats": [[row(10, 30_000_000, 100.0)], [row(28, 84_000_000, 106.0)]],
                   "indexes": [[{"tablename": "orders", "indexname": "orders_pkey", "indexdef": "..."}]], "top_statements": [[]]})
    report = await DatabaseAgent().run(TaskSpec(agent="database", focus="table_scans"), ctx("database", database=db), make_state())
    scans = [e for e in report.evidence if e.signal == "seq_scan_spike"]
    assert scans and scans[0].attributes["rows"] == 3_000_000 and abs(scans[0].value - 3.0) < 1e-6


# ------------------------------------------------------------------------------------------------ change agent
def _deploy(kind, target, minutes_before_onset, revision, version, env_diff=None):
    return {"kind": kind, "target": target, "at": at(minutes_before_onset), "actor": "ci", "summary": f"{target} -> {version}",
            "details": {"revision": revision, "version": version, "change_cause": f"{kind} {version}",
                        "diff": {"image": ["old", "new"], "env": env_diff or {}}}}


async def test_deployments_replaced_before_the_incident_are_not_suspects():
    lab = Lab(changes=[
        _deploy("deployment", "payment", 20, 16, "2.3.1", {"DB_POOL_SIZE": [None, "2"]}),
        _deploy("rollback", "payment", 19, 17, "2.3.0"),
        _deploy("deployment", "payment", -0.5, 18, "2.5.0"),
    ])
    report = await ChangeAgent().run(TaskSpec(agent="change", focus="recent_changes"), ctx("change", lab=lab), make_state())
    by_signal = {}
    for e in report.evidence:
        by_signal.setdefault(e.signal, []).append(e)
    assert [e.attributes["revision"] for e in by_signal["recent_deployment"]] == [18]
    assert "config_change" not in by_signal  # the pool-size change was rolled back before the incident
    assert [e.attributes["revision"] for e in by_signal["superseded_change"]] == [16]
    # the rollback was what ran when the incident began (it was only replaced after the onset): reported, weakly
    assert [(e.attributes["revision"], e.strength) for e in by_signal["recent_rollback"]] == [(17, 0.3)]


async def test_restoring_an_older_version_is_classified_as_a_rollback():
    history = [{"revision": 1, "version": "3.1.0", "deployed_at": at(60), "change_cause": "initial"},
               {"revision": 2, "version": "3.3.0", "deployed_at": at(20), "change_cause": "release 3.3.0"},
               {"revision": 3, "version": "3.1.0", "deployed_at": at(3), "change_cause": "restore baseline (revision 1)"}]
    report = await ChangeAgent().run(TaskSpec(agent="change", focus="config_diff", service="catalog"),
                                     ctx("change", lab=Lab(history={"catalog": history})), make_state())
    assert [e.signal for e in report.evidence] == ["recent_rollback"]


async def test_redeploying_a_release_that_ran_before_is_still_a_deployment():
    history = [{"revision": 1, "version": "1.4.0", "deployed_at": at(60), "change_cause": "initial"},
               {"revision": 2, "version": "1.4.1", "deployed_at": at(50), "change_cause": "release 1.4.1: move JWT key"},
               {"revision": 3, "version": "1.4.0", "deployed_at": at(40), "change_cause": "rollback to revision 1"},
               {"revision": 4, "version": "1.4.1", "deployed_at": at(0.5), "change_cause": "release 1.4.1: move JWT key"}]
    report = await ChangeAgent().run(TaskSpec(agent="change", focus="config_diff", service="auth"),
                                     ctx("change", lab=Lab(history={"auth": history})), make_state())
    assert report.evidence[0].signal == "recent_deployment" and report.evidence[0].attributes["revision"] == 4


# ------------------------------------------------------------------------------------------------ traces
def test_calls_to_an_unknown_host_are_reported_from_the_url():
    spans = [Span("t1", "a", None, "checkout", "POST /checkout", "server", 0, 900.0, True),
             Span("t1", "b", "a", "checkout", "POST", "client", 0, 800.0, True, "ConnectTimeout",
                  {"http.url": "http://payments-service:8000/charge"}),
             Span("t1", "c", "a", "checkout", "SELECT", "client", 0, 2.0, False, "", {"db.system": "postgresql"})]
    assert unknown_hosts({"t1": spans}) == {"payments-service": ("checkout", 1)}


def test_kubernetes_service_names_and_ips_are_not_unknown_hosts():
    def call(url):
        return [Span("t", "a", None, "checkout", "POST", "client", 0, 5.0, True, "timeout", {"http.url": url})]

    traces = {"1": call("http://payment.incident-agents-lab.svc.cluster.local:8000/charge"), "2": call("http://10.0.3.7:8000/x"),
              "3": call("http://catalog:8000/prices")}
    assert unknown_hosts(traces) == {}


async def test_failures_that_also_happened_before_the_onset_are_not_error_origins():
    def series(before: float, now: float):
        return ([(at(m), before) for m in (4, 3.5, 3, 2.5, 2, 1.5, 1)]
                + [((ONSET + timedelta(seconds=s)).timestamp(), now) for s in range(0, 121, 15)])

    # declined cards fail payment -> bank-gateway calls all day long; the incident is checkout calling a renamed host
    metrics = Metrics({"client_error_rps": {("payment", "bank-gateway", "http_4xx"): series(0.3, 0.1),
                                            ("checkout", "payment", "timeout"): series(0.0, 4.0)}})
    declined = [Span("d", "r", None, "gateway", "POST /api/checkout", "server", 0, 400.0, True),
                Span("d", "p", "r", "payment", "POST", "client", 0, 300.0, True, "", {"http.url": "http://bank-gateway:8080/charge"})]
    renamed = [Span("n", "r", None, "gateway", "POST /api/checkout", "server", 0, 2000.0, True),
               Span("n", "c", "r", "checkout", "POST", "client", 0, 1998.0, True, "ConnectTimeout",
                    {"http.url": "http://payments-service:8000/charge"})]
    report = await TracingAgent().run(TaskSpec(agent="tracing", focus="error_origins"),
                                      ctx("tracing", metrics=metrics, traces=Traces({"d": declined, "n": renamed})), make_state())
    assert [(e.service, e.attributes.get("peer")) for e in report.evidence if e.signal == "error_origin"] == [("checkout", "payments-service")]
    assert [e.attributes["peer"] for e in report.evidence if e.signal == "unknown_peer_host"] == ["payments-service"]
    assert not [e for e in report.evidence if e.signal == "missing_server_span" and e.service == "payment"]


# ------------------------------------------------------------------------------------------------ remediation, verification
GOOD_ENV, BAD_ENV = {"JWT_KEY_PATH": "/run/secrets/auth/jwt.key"}, {"JWT_KEY_PATH": "/run/secrets/auth/jwt-signing.key"}


def _rev(revision: int, version: str, env: dict, minutes_before_onset: float, cause: str = "") -> dict:
    return {"workload": "auth", "revision": revision, "version": version, "image": f"incident-agents-lab/auth:{version}", "env": env,
            "change_cause": cause or f"release {version}", "deployed_at": at(minutes_before_onset)}


def _diagnosed_bad_auth_release():
    state = state_with(evidence("E1", "recent_deployment", "auth", source="changes", strength=0.9, revision=16),
                       evidence("E2", "startup_failure", "auth", source="logs", strength=0.9))
    state.diagnosis = Diagnosis(category="bad_config_deploy", component="auth", summary="bad config", confidence=0.98,
                                evidence_ids=["E1", "E2"])
    return state


async def test_rollback_targets_the_revision_that_ran_before_the_blamed_change():
    history = [_rev(14, "1.3.0", GOOD_ENV, 90), _rev(15, "1.4.0", GOOD_ENV, 60), _rev(16, "1.4.1", BAD_ENV, -0.5)]
    report = await RemediationAgent().run(TaskSpec(agent="remediation", focus="plan", service="auth"),
                                          ctx("remediation", lab=Lab(history={"auth": history})), _diagnosed_bad_auth_release())
    proposal = report.data["proposals"][0]
    assert proposal["type"] == "rollback_deployment" and proposal["params"]["to_revision"] == 15
    assert all(c["ok"] for c in proposal["preconditions"])


async def test_after_a_rollback_the_bad_release_is_never_the_next_rollback_target():
    # Incident Response Agents already rolled auth back (revision 17 = revision 15's spec). "Roll back to the previous revision" would now
    # re-deploy the bad release 16; the proposal must fail its preconditions and the policy must block it.
    history = [_rev(15, "1.4.0", GOOD_ENV, 60), _rev(16, "1.4.1", BAD_ENV, -0.5),
               _rev(17, "1.4.0", GOOD_ENV, -1.5, "rollback to revision 15")]
    state = _diagnosed_bad_auth_release()
    report = await RemediationAgent().run(TaskSpec(agent="remediation", focus="plan", service="auth"),
                                          ctx("remediation", lab=Lab(history={"auth": history})), state)
    proposal = report.data["proposals"][0]
    assert proposal["params"]["to_revision"] == 15
    failed = {c["check"] for c in proposal["preconditions"] if not c["ok"]}
    assert {"the blamed change is still running", "rollback reverts the suspicious change"} <= failed
    assert evaluate(ActionProposal(**proposal), state).decision == "blocked"


async def test_restarts_of_the_replaced_container_during_the_rollout_do_not_fail_verification():
    def event(seconds_after_remediation: float, type_: str = "restart"):
        return {"workload": "auth", "type": type_, "at": (NOW + timedelta(seconds=seconds_after_remediation)).timestamp()}

    during_rollout = Lab(events=[event(-5), event(-3, "die")])
    assert await VerificationAgent()._restarts_since(ctx("verification", lab=during_rollout), "auth", NOW) == 0
    after = Lab(events=[event(-5), event(20)])
    assert await VerificationAgent()._restarts_since(ctx("verification", lab=after), "auth", NOW) == 1
