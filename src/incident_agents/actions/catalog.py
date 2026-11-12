"""Typed remediation action catalog and the diagnosis -> candidate actions mapping.

Agents and the LLM can only *propose* actions from this catalog. Policy decides whether an action
needs approval or is blocked, and only the executor (separate credentials) can apply it.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.models import ActionProposal, Diagnosis, IncidentState
from ..domain.taxonomy import DATASTORES, SERVICES


@dataclass(frozen=True)
class ActionType:
    risk: str
    description: str
    targets: tuple[str, ...]
    reversible: bool


ACTION_TYPES: dict[str, ActionType] = {
    "rollback_deployment": ActionType("medium", "Roll a service back to its previous healthy revision", tuple(SERVICES), True),
    "restart_workload": ActionType("low", "Restart a workload's container/pods", tuple(SERVICES + DATASTORES), True),
    "start_workload": ActionType("low", "Start a stopped workload", tuple(SERVICES + DATASTORES), True),
    "set_rate_limit": ActionType("low", "Add a per-client rate limit at the gateway", ("gateway",), True),
    "sync_secret": ActionType("medium", "Redeploy consumers with the current version of a secret", ("payment-db-password", "bank-api-key"), True),
    "rotate_secret": ActionType("high", "Issue a new secret version and redeploy its consumers", ("payment-db-password", "bank-api-key"), False),
    "terminate_db_session": ActionType("high", "Terminate one PostgreSQL backend (its transaction is rolled back)", ("shop-db",), False),
    "create_index": ActionType("medium", "Create an index CONCURRENTLY", ("shop-db",), True),
}

RISK_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}

ESCALATION_ONLY = {
    "network_latency": "Network path degradation between {component} and its dependency: page the network/platform team; "
                       "no safe automated action (restarting services would not fix the path).",
    "external_dependency_degradation": "Third-party provider degradation: open a vendor ticket, enable degraded mode / circuit breaker "
                                       "per runbook, communicate status; no internal change will fix the provider.",
    "expired_certificate": "Certificate renewal required for {component}: rotate the certificate through the PKI process.",
    "database_outage": "Database unavailable: follow the database failover runbook (human-driven).",
    "node_failure": "Node failure: cordon/drain and let the scheduler reschedule (human-driven).",
    "disk_full": "Free or expand the volume per the storage runbook (human-driven).",
    "unknown": "Root cause not identified with enough confidence: escalate with the collected evidence.",
}


def _first(state: IncidentState, signal: str, service: str | None = None) -> dict | None:
    candidates = [e for e in state.evidence.values() if e.signal == signal and (service is None or e.service == service)]
    if not candidates:
        return None
    best = max(candidates, key=lambda e: e.strength)
    return {"evidence_id": best.id, **best.attributes}


def candidate_actions(diagnosis: Diagnosis, state: IncidentState) -> list[ActionProposal]:
    """Category -> ordered candidate actions (first is preferred). Pure: dry-runs happen later."""
    c, comp = diagnosis.category, diagnosis.component
    out: list[ActionProposal] = []

    def add(type_: str, target: str, rationale: str, **params) -> None:
        out.append(ActionProposal(type=type_, target=target, params=params, risk=ACTION_TYPES[type_].risk,
                                  rationale=rationale, hypothesis_id=diagnosis.hypothesis_id))

    deploy_related = {"bad_config_deploy", "bad_release_regression", "db_pool_exhaustion", "db_connection_leak",
                      "memory_leak_oom", "cpu_saturation_regression", "dns_service_discovery", "bad_readiness_probe",
                      "feature_flag_misconfiguration"}
    if c in deploy_related and comp in SERVICES:
        add("rollback_deployment", comp, f"{comp}'s latest change is implicated ({c}); roll back to the previous healthy revision")
        if c in ("db_connection_leak", "memory_leak_oom"):
            add("restart_workload", comp, "temporary mitigation: a restart releases leaked resources (the leak will return)")
    elif c == "db_lock_contention":
        lock = _first(state, "blocking_lock")
        if lock:
            add("terminate_db_session", "shop-db",
                f"pid {lock['blocker_pid']} ({lock.get('blocker_app')}) holds the locks blocking application queries",
                pid=lock["blocker_pid"], application_name=lock.get("blocker_app"))
    elif c == "slow_query_missing_index":
        scan = _first(state, "seq_scan_spike") or {}
        slow = _first(state, "slow_statement") or {}
        migration = _first(state, "schema_migration") or {}
        advice = scan.get("index_advice") or slow.get("index_advice")
        name = None
        statement = migration.get("statement") or ""
        if "DROP INDEX" in statement.upper():
            name = statement.split()[-1]
        if advice:
            add("create_index", "shop-db", f"recreate the index on {advice['table']} that the slow statement needs",
                name=name or f"idx_{advice['table']}_{advice['columns'][0].split()[0]}", table=advice["table"], columns=advice["columns"])
    elif c == "traffic_surge":
        client = _first(state, "dominant_client")
        if client and client.get("client_id"):
            add("set_rate_limit", "gateway", f"client {client['client_id']} dominates traffic; cap it at the gateway",
                client_id=client["client_id"], rps=5)
    elif c in ("dependency_down", "redis_outage"):
        target = "redis" if c == "redis_outage" else comp
        stopped = _first(state, "container_stopped", target)
        add("start_workload" if stopped else "restart_workload", target,
            f"{target} is {'stopped' if stopped else 'unavailable'}; bring it back")
    elif c == "expired_credential":
        rotated = _first(state, "secret_rotated")
        expired = _first(state, "secret_expired")
        if rotated:
            add("sync_secret", rotated["secret"], f"consumers of {rotated['secret']} still use an old version; redeploy them with the current one")
        elif expired:
            add("rotate_secret", expired["secret"], f"{expired['secret']} has expired; issue a new version and redeploy consumers")
    return [a for a in out if f"{a.type}:{a.target}" not in state.excluded_actions]


def escalation_recommendation(diagnosis: Diagnosis) -> str | None:
    template = ESCALATION_ONLY.get(diagnosis.category)
    return template.format(component=diagnosis.component) if template else None
