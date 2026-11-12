"""Fault-signature model used by the heuristic planner (and offered to the LLM in hybrid mode).

Each category lists clues: an evidence signal, where it must be observed relative to the candidate
component, an optional predicate, and a weight. Supporting clues add, contradicting clues
subtract (each clue counts once, scaled by the strongest matching evidence). This is a
hand-written runbook model — the deterministic baseline the LLM planner is measured against.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ..domain.models import Evidence
from ..domain.taxonomy import SERVICES

Pred = Callable[[Evidence, str], bool]

PEER_ALIASES = {"shop": "shop-db", "postgresql": "shop-db", "redis": "redis"}


def peer_of(e: Evidence) -> str | None:
    peer = e.attributes.get("peer")
    return PEER_ALIASES.get(peer, peer) if peer else None


def ec(*classes: str) -> Pred:
    return lambda e, c: e.attributes.get("error_class") in classes


def recent(max_minutes: float = 15.0) -> Pred:
    return lambda e, c: -3.0 <= float(e.attributes.get("minutes_before_onset", 99)) <= max_minutes


def image_changed(e: Evidence, c: str) -> bool:
    return bool(e.attributes.get("image_changed"))


def key_matches(pattern: str) -> Pred:
    rx = re.compile(pattern)
    return lambda e, c: bool(rx.search(str(e.attributes.get("key", ""))))


def pool_shrunk(e: Evidence, c: str) -> bool:
    if e.attributes.get("key") != "DB_POOL_SIZE":
        return False
    try:
        old = int(e.attributes.get("old") or 20)
        return int(e.attributes.get("new") or 0) < old
    except (TypeError, ValueError):
        return False


def op_contains(*needles: str) -> Pred:
    return lambda e, c: any(n.lower() in str(e.attributes.get("operation", "")).lower() for n in needles)


def error_type_in(*types: str) -> Pred:
    return lambda e, c: e.attributes.get("error_type") in types


def uniform(e: Evidence, c: str) -> bool:
    return bool(e.attributes.get("uniform"))


def statement_drops_index(e: Evidence, c: str) -> bool:
    return "DROP INDEX" in str(e.attributes.get("statement", "")).upper()


def stopped_manually(e: Evidence, c: str) -> bool:
    return bool(e.attributes.get("stopped_manually"))


def oom_reason(e: Evidence, c: str) -> bool:
    return e.attributes.get("last_reason") == "OOMKilled"


def healthy_component(e: Evidence, c: str) -> bool:
    return any(str(w).split("@")[0] == c for w in e.attributes.get("workloads", []))


def secret_consumer(e: Evidence, c: str) -> bool:
    return c in (e.attributes.get("stale_consumers") or []) or c in (e.attributes.get("consumers") or [])


def route_owner(e: Evidence, c: str) -> bool:
    return e.attributes.get("owner") == c


def peers_include(name: str) -> Pred:
    return lambda e, c: name in (e.attributes.get("peers") or []) or peer_of(e) == name


def sample_mentions_component(e: Evidence, c: str) -> bool:
    return f"{c}_user" in str(e.attributes.get("sample", "")) or e.service == c


@dataclass(frozen=True)
class Clue:
    signal: str
    weight: float
    where: str = "component"  # component | any | peer
    when: Pred | None = None

    def matches(self, e: Evidence, component: str) -> bool:
        if e.signal != self.signal:
            return False
        if self.where == "component" and e.service != component:
            return False
        if self.where == "peer" and peer_of(e) != component:
            return False
        return self.when is None or self.when(e, component)


@dataclass(frozen=True)
class Signature:
    category: str
    support: tuple[Clue, ...]
    against: tuple[Clue, ...] = ()
    components: tuple[str, ...] = tuple(SERVICES)
    checks: tuple[tuple[str, str, bool], ...] = ()  # (agent, focus, scoped_to_component)
    statement: str = "{component}: {category}"
    prior: float = 0.0
    extra: dict = field(default_factory=dict)
    # Clues of which at least one must match for the hypothesis to be considered at all: the defining symptom.
    # Without it, generic "this is healthy" evidence (collected in most investigations) could carry a hypothesis alone.
    requires: tuple[Clue, ...] = ()


SIGNATURES: tuple[Signature, ...] = (
    Signature(
        "bad_config_deploy",
        support=(Clue("startup_failure", 4.0, when=ec("config_error")), Clue("container_restarting", 2.0),
                 Clue("recent_deployment", 2.0, when=recent()), Clue("config_change", 1.0, when=recent()),
                 Clue("target_down", 1.0), Clue("upstream_errors", 1.0, "peer", error_type_in("connect")),
                 Clue("failing_edge", 0.5, "peer"), Clue("missing_server_span", 0.5, "peer")),
        against=(Clue("no_recent_changes", 2.5, "any"), Clue("runtime_healthy", 1.5, "any", healthy_component),
                 Clue("container_stopped", 1.5, when=stopped_manually)),
        checks=(("runtime", "workload_detail", True), ("logs", "service_errors", True), ("change", "config_diff", True)),
        statement="{component} was deployed with a bad configuration and cannot start",
    ),
    Signature(
        "bad_release_regression",
        support=(Clue("recent_deployment", 2.5, when=lambda e, c: recent()(e, c) and image_changed(e, c)),
                 Clue("new_error_pattern", 3.0, when=ec("unhandled_exception")), Clue("error_rate_elevated", 1.5),
                 Clue("error_origin", 1.5), Clue("error_rate_elevated", 0.5, "any", route_owner)),
        against=(Clue("startup_failure", 2.0), Clue("container_restarting", 1.0), Clue("no_recent_changes", 2.5, "any"),
                 Clue("db_pool_saturated", 1.5), Clue("new_error_pattern", 1.0, when=ec("pool_timeout")),
                 Clue("config_change", 2.0, when=key_matches(r"_(URL|HOST)$")), Clue("unknown_peer_host", 2.5),
                 Clue("pool_connections_unaccounted", 2.0), Clue("idle_connections_accumulating", 2.0)),
        checks=(("logs", "service_errors", True), ("change", "config_diff", True), ("tracing", "error_origins", False)),
        statement="a code regression in the latest {component} release causes errors",
    ),
    Signature(
        "db_pool_exhaustion",
        support=(Clue("db_pool_saturated", 3.0), Clue("new_error_pattern", 2.5, when=ec("pool_timeout")),
                 Clue("error_spike", 2.0, when=ec("pool_timeout")), Clue("slow_operation", 2.0, when=op_contains("db.pool.acquire")),
                 Clue("config_change", 3.0, when=pool_shrunk), Clue("config_change", 0.5, when=key_matches("DB_POOL")),
                 Clue("recent_deployment", 0.5, when=recent())),
        # A CPU-starved service holds each connection longer, so its pool saturates as a consequence; a pool that is
        # merely too small leaves the CPU idle while requests wait for a connection.
        against=(Clue("db_pool_normal", 3.0), Clue("idle_connections_accumulating", 2.5), Clue("pool_connections_unaccounted", 3.0),
                 Clue("blocking_lock", 2.0, "any"), Clue("cpu_saturated", 2.0),
                 Clue("new_error_pattern", 2.0, when=ec("db_auth_failed")), Clue("db_query_latency_elevated", 1.5, when=uniform)),
        checks=(("metrics", "saturation", True), ("change", "config_diff", True), ("database", "connections", False)),
        statement="{component}'s DB connection pool is too small for its load: requests queue and time out",
    ),
    Signature(
        "db_connection_leak",
        support=(Clue("db_pool_saturated", 2.0), Clue("new_error_pattern", 1.5, when=ec("pool_timeout")),
                 Clue("idle_connections_accumulating", 3.5), Clue("pool_connections_unaccounted", 4.0),
                 Clue("recent_deployment", 1.5, when=lambda e, c: recent()(e, c) and image_changed(e, c))),
        against=(Clue("db_pool_normal", 3.0), Clue("config_change", 2.0, when=pool_shrunk), Clue("blocking_lock", 1.5, "any"),
                 Clue("cpu_saturated", 2.0)),
        checks=(("database", "connections", False), ("metrics", "saturation", True), ("change", "config_diff", True)),
        statement="{component} leaks DB connections (checked out and never returned), draining its pool",
    ),
    Signature(
        "db_lock_contention",
        support=(Clue("blocking_lock", 4.0, "any"), Clue("new_error_pattern", 2.5, "any", ec("lock_timeout", "statement_timeout")),
                 Clue("error_spike", 2.0, "any", ec("lock_timeout", "statement_timeout")), Clue("long_transaction", 1.5, "any"),
                 Clue("job_running", 1.5, "any"), Clue("slow_operation", 1.0, "any", op_contains("UPDATE"))),
        against=(Clue("no_lock_contention", 3.5, "any"),),
        components=("shop-db",),
        checks=(("database", "locks", False), ("runtime", "workload_health", False)),
        statement="a long transaction holds locks in shop-db that block application queries",
    ),
    Signature(
        "slow_query_missing_index",
        support=(Clue("seq_scan_spike", 3.5, "any"), Clue("schema_migration", 3.0, "any", statement_drops_index),
                 Clue("slow_statement", 2.0, "any"), Clue("latency_elevated", 1.0, "any", lambda e, c: e.attributes.get("route") == "/api/orders"),
                 Clue("slow_operation", 0.5, "any", op_contains("SELECT"))),
        against=(Clue("table_scans_normal", 3.0, "any"), Clue("db_server_fast", 2.5, "any")),
        components=("shop-db",),
        checks=(("database", "table_scans", False), ("database", "slow_queries", False), ("change", "recent_changes", False)),
        statement="a query plan regression (missing index) makes shop-db statements slow",
    ),
    Signature(
        "memory_leak_oom",
        support=(Clue("oom_killed", 4.0), Clue("memory_growth", 2.5), Clue("container_restarting", 1.5, when=oom_reason),
                 Clue("container_restarting", 0.5), Clue("recent_deployment", 1.0, when=recent())),
        against=(Clue("memory_normal", 2.5), Clue("startup_failure", 2.0)),
        checks=(("metrics", "saturation", True), ("runtime", "workload_detail", True), ("change", "config_diff", True)),
        statement="{component} leaks memory until it is OOM-killed and restarted",
    ),
    Signature(
        "cpu_saturation_regression",
        support=(Clue("cpu_saturated", 3.0), Clue("recent_deployment", 2.0, when=lambda e, c: recent()(e, c) and image_changed(e, c)),
                 Clue("slow_operation", 1.5), Clue("latency_elevated", 1.0)),
        against=(Clue("cpu_normal", 3.0), Clue("request_rate_spike", 2.5), Clue("dominant_client", 2.0, "any")),
        checks=(("metrics", "saturation", True), ("change", "config_diff", True), ("logs", "client_activity", False)),
        statement="the latest {component} release made requests CPU-expensive; {component} saturates its CPU limit",
    ),
    Signature(
        "traffic_surge",
        support=(Clue("request_rate_spike", 3.0), Clue("request_rate_spike", 1.0, "any"), Clue("dominant_client", 2.5, "any"),
                 Clue("cpu_saturated", 1.0), Clue("latency_elevated", 0.5)),
        against=(Clue("recent_deployment", 1.0, when=lambda e, c: recent()(e, c) and image_changed(e, c)), Clue("client_mix_normal", 2.5, "any")),
        checks=(("logs", "client_activity", False), ("metrics", "saturation", True)),
        statement="a traffic surge overloads {component}",
    ),
    Signature(
        "dependency_down",
        support=(Clue("container_stopped", 4.0), Clue("target_down", 2.0), Clue("upstream_errors", 2.0, "peer", error_type_in("connect")),
                 Clue("failing_edge", 1.0, "peer"), Clue("missing_server_span", 1.0, "peer"), Clue("log_silence", 1.0)),
        against=(Clue("container_restarting", 1.5), Clue("recent_deployment", 1.0, when=recent())),
        checks=(("runtime", "workload_detail", True),),
        statement="{component} is stopped/unavailable and its callers fail",
    ),
    Signature(
        "dns_service_discovery",
        support=(Clue("upstream_errors", 4.0, when=error_type_in("dns")), Clue("new_error_pattern", 3.0, when=ec("dns_failure")),
                 Clue("unknown_peer_host", 3.5), Clue("config_change", 2.5, when=key_matches(r"_(URL|HOST)$")),
                 Clue("missing_server_span", 1.5), Clue("upstream_errors", 1.0, when=error_type_in("timeout", "connect"))),
        against=(Clue("no_recent_changes", 1.0, "any"),),
        # the defining evidence (calls to a host that is not a service) is in the component's own failing traces
        checks=(("change", "config_diff", True), ("metrics", "dependencies", True), ("logs", "service_errors", True),
                ("tracing", "error_origins", True)),
        statement="{component} targets a host name that does not resolve (service discovery/config error)",
    ),
    Signature(
        "redis_outage",
        support=(Clue("redis_down", 4.0, "any"), Clue("container_stopped", 3.5), Clue("cache_errors", 2.0, "any"),
                 Clue("new_error_pattern", 2.0, "any", ec("cache_error"))),
        against=(Clue("datastores_normal", 3.0, "any"),),
        components=("redis",),
        checks=(("metrics", "datastores", False), ("runtime", "workload_detail", True)),
        statement="Redis is unavailable",
    ),
    Signature(
        "database_outage",
        support=(Clue("database_down", 4.0, "any"), Clue("container_stopped", 3.5)),
        against=(Clue("datastores_normal", 3.0, "any"), Clue("connections_by_app", 1.0, "any")),
        components=("shop-db",),
        checks=(("metrics", "datastores", False),),
        statement="the shop database is unavailable",
    ),
    Signature(
        "expired_credential",
        support=(Clue("new_error_pattern", 3.0, "any", lambda e, c: ec("db_auth_failed")(e, c) and sample_mentions_component(e, c)),
                 Clue("new_error_pattern", 2.5, when=ec("credential_expired", "db_auth_failed")),
                 Clue("secret_rotated", 3.5, "any", secret_consumer), Clue("secret_expired", 3.5, "any", secret_consumer),
                 Clue("db_pool_saturated", 0.5)),
        against=(Clue("secrets_normal", 2.5, "any"),),
        checks=(("change", "secrets", False), ("logs", "service_errors", True)),
        statement="a credential used by {component} expired or was rotated without updating {component}",
    ),
    Signature(
        "network_latency",
        support=(Clue("db_query_latency_elevated", 3.0, when=uniform), Clue("db_server_fast", 2.0, "any"),
                 Clue("no_lock_contention", 1.0, "any"), Clue("latency_elevated", 1.0), Clue("slow_operation", 0.5, when=op_contains("SELECT", "INSERT", "UPDATE")),
                 Clue("table_scans_normal", 0.5, "any")),
        against=(Clue("blocking_lock", 2.0, "any"), Clue("seq_scan_spike", 2.0, "any"), Clue("slow_statement", 2.0, "any"),
                 Clue("recent_deployment", 1.0, when=recent()), Clue("db_query_latency_elevated", 1.5, when=lambda e, c: not uniform(e, c))),
        checks=(("metrics", "dependencies", True), ("database", "slow_queries", False), ("database", "locks", False)),
        statement="network latency on the path between {component} and its database",
        requires=(Clue("db_query_latency_elevated", 0.0, when=uniform),),
    ),
    Signature(
        "external_dependency_degradation",
        support=(Clue("upstream_latency", 3.0, "peer"), Clue("upstream_errors", 3.0, "peer", error_type_in("timeout", "http_5xx")),
                 Clue("new_error_pattern", 2.0, "any", lambda e, c: ec("timeout", "rate_limited")(e, c) and peers_include(c)(e, c)),
                 Clue("new_error_pattern", 1.5, "any", ec("rate_limited")), Clue("no_recent_changes", 1.0, "any")),
        against=(Clue("secret_expired", 2.5, "any"), Clue("new_error_pattern", 2.5, "any", ec("credential_expired")),
                 Clue("recent_deployment", 1.0, "any", recent())),
        components=("bank-gateway",),
        checks=(("metrics", "dependencies", False), ("change", "secrets", False)),
        statement="the external payment provider ({component}) is degraded",
        extra={"scope_service": "payment"},
    ),
)

BY_CATEGORY = {s.category: s for s in SIGNATURES}
