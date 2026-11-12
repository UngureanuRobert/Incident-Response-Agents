"""Root-cause taxonomy, the agents' typed action space and the signal vocabulary.

The taxonomy is intentionally broader than the benchmark scenarios so that the planner
(heuristic or LLM) has to discriminate between plausible causes, not pick from a short list.
"""

from __future__ import annotations

CATEGORIES: dict[str, str] = {
    "bad_config_deploy": "A deployment changed configuration (env var, path, flag value) so the service fails to start or misbehaves.",
    "bad_release_regression": "New code in a release introduced a bug: errors or wrong behaviour that start right after the deploy.",
    "db_pool_exhaustion": "The application's DB connection pool is too small for demand (often a config change), requests queue and time out.",
    "db_connection_leak": "The application acquires DB connections and never returns them; the pool drains over time.",
    "db_lock_contention": "A transaction (job, migration, long query) holds locks that block application queries.",
    "slow_query_missing_index": "A query plan regressed (dropped/missing index, stats) and statements became slow.",
    "memory_leak_oom": "Memory grows until the container is OOM-killed and restarts.",
    "cpu_saturation_regression": "Per-request CPU cost increased (code change) and the service saturates its CPU limit.",
    "traffic_surge": "Request volume increased (bots, campaign, retry storm) beyond capacity; per-request cost unchanged.",
    "dependency_down": "An internal service or process is stopped/unavailable and its callers fail.",
    "dns_service_discovery": "A service resolves or targets the wrong host name, so calls fail before reaching the dependency.",
    "redis_outage": "The cache/queue datastore (Redis) is unavailable.",
    "database_outage": "The primary database is unavailable or refusing connections.",
    "expired_credential": "A credential (DB password, API key, token) expired or was rotated without updating its consumers.",
    "expired_certificate": "A TLS certificate expired or is invalid, so TLS handshakes fail.",
    "network_latency": "Latency or packet loss on a network path between a service and its dependency; both ends are healthy.",
    "external_dependency_degradation": "A third-party provider is slow, rate-limiting or failing; nothing changed internally.",
    "bad_readiness_probe": "Readiness/health probes are misconfigured so healthy instances receive no traffic.",
    "feature_flag_misconfiguration": "A runtime feature flag change (no deployment) broke behaviour.",
    "disk_full": "A volume ran out of space.",
    "node_failure": "The host/node running workloads failed.",
    "unknown": "None of the above explains the evidence.",
}

# Components the agents may reason about (services, datastores, external dependencies, jobs).
SERVICES = ["gateway", "auth", "catalog", "checkout", "payment"]
DATASTORES = ["shop-db", "redis"]
EXTERNAL = ["bank-gateway"]
COMPONENTS = SERVICES + DATASTORES + EXTERNAL

# Static call graph of the lab (also discoverable from the trace service graph).
DEPENDENCIES: dict[str, list[str]] = {
    "gateway": ["auth", "catalog", "checkout"],
    "auth": ["shop-db"],
    "catalog": ["shop-db", "redis"],
    "checkout": ["catalog", "payment", "shop-db"],
    "payment": ["shop-db", "redis", "bank-gateway"],
}
ROUTE_OWNER = {
    "/api/products": "catalog",
    "/api/products/{product_id}": "catalog",
    "/api/login": "auth",
    "/api/checkout": "checkout",
    "/api/orders": "checkout",
}

# Typed action space for the commander: agent -> focus -> (description, signals it can reveal, needs_service)
AGENT_FOCUSES: dict[str, dict[str, tuple[str, list[str], bool]]] = {
    "metrics": {
        "golden_signals": ("Request rate, error ratio and p95 latency per service and route vs. baseline.",
                           ["error_rate_elevated", "latency_elevated", "request_rate_spike", "request_rate_drop", "target_down", "golden_signals_normal"], False),
        "saturation": ("CPU vs limit, memory trend vs limit, DB pool usage/wait/timeouts for one service.",
                       ["cpu_saturated", "cpu_normal", "memory_growth", "memory_normal", "db_pool_saturated", "db_pool_normal", "oom_killed"], True),
        "dependencies": ("Client-side errors and latency per downstream peer, DB query latency, for one service.",
                         ["upstream_errors", "upstream_latency", "db_query_latency_elevated", "dependencies_normal"], True),
        "datastores": ("Health of PostgreSQL and Redis: up, connections, cache errors.",
                       ["redis_down", "database_down", "cache_errors", "db_connections_high", "datastores_normal"], False),
    },
    "logs": {
        "error_patterns": ("New or spiking error/warning patterns per service vs. baseline (template mining + classification).",
                           ["new_error_pattern", "error_spike", "startup_failure", "log_silence"], False),
        "service_errors": ("Detailed error patterns and samples for one service.",
                           ["new_error_pattern", "error_spike", "startup_failure", "log_silence"], True),
        "client_activity": ("Who is sending traffic: client concentration in gateway access logs.",
                            ["dominant_client", "client_mix_normal"], False),
    },
    "tracing": {
        "latency_hotspots": ("Operations whose latency grew the most (span metrics), optionally for one service.",
                             ["slow_operation"], False),
        "error_origins": ("Where errors originate in traces and which service-graph edges fail.",
                          ["error_origin", "failing_edge", "missing_server_span", "unknown_peer_host"], False),
    },
    "runtime": {
        "workload_health": ("Container/pod state of all workloads: restarts, OOM kills, stopped, unhealthy, running jobs.",
                            ["container_restarting", "oom_killed", "container_stopped", "unhealthy", "job_running", "runtime_healthy"], False),
        "workload_detail": ("State, limits, last termination and recent events of one workload.",
                            ["container_restarting", "oom_killed", "container_stopped", "unhealthy", "runtime_healthy"], True),
    },
    "change": {
        "recent_changes": ("Deployments, config changes, schema migrations and secret rotations before the incident.",
                           ["recent_deployment", "recent_rollback", "superseded_change", "config_change", "schema_migration",
                            "secret_rotated", "secret_expired", "no_recent_changes"], False),
        "config_diff": ("Rollout history and the exact diff of the latest revision of one service.",
                        ["recent_deployment", "config_change"], True),
        "secrets": ("Secret metadata: versions, rotation times, expiry and consumers that are out of date.",
                    ["secret_rotated", "secret_expired", "secrets_normal"], False),
    },
    "database": {
        "connections": ("Connections per application and state; idle and idle-in-transaction accumulation.",
                        ["idle_connections_accumulating", "pool_connections_unaccounted", "connections_by_app"], False),
        "locks": ("Blocking lock chains and long-running transactions.",
                  ["blocking_lock", "long_transaction", "no_lock_contention"], False),
        "slow_queries": ("Top statements by mean execution time (server side) and currently running slow queries.",
                         ["slow_statement", "db_server_fast"], False),
        "table_scans": ("Sequential vs index scan rates per table and index advice for slow statements.",
                        ["seq_scan_spike", "table_scans_normal"], False),
    },
}

SPECIAL_AGENTS = {"remediation": ["plan"], "verification": ["post_remediation"]}

TRIAGE_TASKS = [
    ("metrics", "golden_signals", None),
    ("logs", "error_patterns", None),
    ("tracing", "error_origins", None),
    ("runtime", "workload_health", None),
    ("change", "recent_changes", None),
]

SOURCE_OF_AGENT = {
    "metrics": "metrics", "logs": "logs", "tracing": "traces", "runtime": "runtime",
    "change": "changes", "database": "database", "remediation": "remediation", "verification": "verification",
}


def valid_task(agent: str, focus: str, service: str | None) -> str | None:
    """Returns an error message if the task is outside the typed action space."""
    focuses = AGENT_FOCUSES.get(agent)
    if focuses is None:
        return f"unknown agent {agent!r}"
    if focus not in focuses:
        return f"unknown focus {focus!r} for agent {agent!r}"
    needs_service = focuses[focus][2]
    if needs_service and not service:
        return f"{agent}.{focus} requires a service"
    if service and service not in COMPONENTS:
        return f"unknown service {service!r}"
    return None
