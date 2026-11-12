"""Allowlisted metric catalog.

Agents (and the LLM) refer to metrics by id; only these PromQL templates are ever executed.
Every query groups by an entity label so one range query returns every service — which is also
what makes record & replay possible (the recorder stores each metric id once per incident).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricDef:
    promql: str
    labels: tuple[str, ...]
    unit: str
    description: str


LAB = 'env="lab"'

METRICS: dict[str, MetricDef] = {
    # golden signals per service (server side)
    "http_rps": MetricDef(f'sum by (service) (rate(http_server_requests_total{{{LAB}}}[1m]))', ("service",), "req/s", "request rate"),
    "http_error_ratio": MetricDef(
        f'sum by (service) (rate(http_server_requests_total{{{LAB},status=~"5.."}}[1m])) '
        f'/ clamp_min(sum by (service) (rate(http_server_requests_total{{{LAB}}}[1m])), 0.01)',
        ("service",), "ratio", "5xx ratio"),
    "http_p95": MetricDef(
        f'histogram_quantile(0.95, sum by (service, le) (rate(http_server_duration_seconds_bucket{{{LAB}}}[1m])))',
        ("service",), "s", "p95 server latency"),
    # user-facing routes at the gateway
    "route_rps": MetricDef('sum by (route) (rate(http_server_requests_total{service="gateway",route=~"/api/.*"}[1m]))', ("route",), "req/s", "route request rate"),
    "route_error_ratio": MetricDef(
        'sum by (route) (rate(http_server_requests_total{service="gateway",route=~"/api/.*",status=~"5.."}[1m])) '
        '/ clamp_min(sum by (route) (rate(http_server_requests_total{service="gateway",route=~"/api/.*"}[1m])), 0.01)',
        ("route",), "ratio", "route 5xx ratio"),
    "route_p95": MetricDef(
        'histogram_quantile(0.95, sum by (route, le) (rate(http_server_duration_seconds_bucket{service="gateway",route=~"/api/.*"}[1m])))',
        ("route",), "s", "route p95 latency"),
    "gateway_429_rps": MetricDef('sum by (service) (rate(http_server_requests_total{service="gateway",status="429"}[1m]))', ("service",), "req/s", "rate-limited requests"),
    "target_up": MetricDef('max by (service) (up{job="lab-services"})', ("service",), "bool", "metrics endpoint reachable"),
    "app_version": MetricDef(f'max by (service, version) (app_info{{{LAB}}})', ("service", "version"), "bool", "running version"),
    # dependencies (client side)
    "client_error_rps": MetricDef(
        f'sum by (service, peer, error_type) (rate(http_client_requests_total{{{LAB},error_type!="none"}}[1m]))',
        ("service", "peer", "error_type"), "req/s", "outbound errors by type"),
    "client_rps": MetricDef(f'sum by (service, peer) (rate(http_client_requests_total{{{LAB}}}[1m]))', ("service", "peer"), "req/s", "outbound rate"),
    "client_p95": MetricDef(
        f'histogram_quantile(0.95, sum by (service, peer, le) (rate(http_client_duration_seconds_bucket{{{LAB}}}[1m])))',
        ("service", "peer"), "s", "outbound p95 latency"),
    "db_query_p95": MetricDef(
        f'histogram_quantile(0.95, sum by (service, statement, le) (rate(db_query_duration_seconds_bucket{{{LAB}}}[1m])))',
        ("service", "statement"), "s", "client-side DB statement p95"),
    "db_error_rps": MetricDef(f'sum by (service, error_type) (rate(db_errors_total{{{LAB}}}[1m]))', ("service", "error_type"), "err/s", "DB errors by type"),
    # pools
    "pool_in_use": MetricDef(f'max by (service) (avg_over_time(db_pool_in_use_connections{{{LAB}}}[30s]))', ("service",), "conn", "pool connections in use"),
    "pool_max": MetricDef(f'max by (service) (db_pool_max_connections{{{LAB}}})', ("service",), "conn", "pool size"),
    "pool_waiting": MetricDef(f'max by (service) (max_over_time(db_pool_waiting_requests{{{LAB}}}[30s]))', ("service",), "req", "requests waiting for a connection"),
    "pool_acquire_p95": MetricDef(
        f'histogram_quantile(0.95, sum by (service, le) (rate(db_pool_acquire_seconds_bucket{{{LAB}}}[1m])))', ("service",), "s", "pool acquire p95"),
    "pool_timeout_rps": MetricDef(f'sum by (service) (rate(db_pool_timeouts_total{{{LAB}}}[1m]))', ("service",), "err/s", "pool acquire timeouts"),
    # caches
    "cache_error_rps": MetricDef(f'sum by (service) (rate(cache_requests_total{{{LAB},outcome="error"}}[1m]))', ("service",), "err/s", "cache errors"),
    # containers (workload label renamed to service)
    "cpu_cores": MetricDef('sum by (workload) (rate(container_cpu_usage_seconds_total[1m]))', ("service",), "cores", "CPU usage"),
    "cpu_limit": MetricDef('max by (workload) (container_spec_cpu_limit_cores)', ("service",), "cores", "CPU limit"),
    "memory_bytes": MetricDef('max by (workload) (container_memory_working_set_bytes)', ("service",), "bytes", "working set memory"),
    "memory_limit": MetricDef('max by (workload) (container_spec_memory_limit_bytes)', ("service",), "bytes", "memory limit"),
    "restarts_2m": MetricDef('sum by (workload) (increase(container_restarts_total[2m]))', ("service",), "count", "restarts in 2m"),
    "restarts_total": MetricDef('max by (workload) (container_restarts_total)', ("service",), "count", "cumulative restarts"),
    "oom_5m": MetricDef('sum by (workload) (increase(container_oom_events_total[5m]))', ("service",), "count", "OOM kills in 5m"),
    "container_running": MetricDef('max by (workload) (container_running)', ("service",), "bool", "container running"),
    # datastores
    "pg_up": MetricDef('max by (service) (pg_up)', ("service",), "bool", "postgres reachable"),
    "pg_connections": MetricDef('sum by (application_name, state) (pg_stat_activity_count{datname="shop"})', ("application_name", "state"), "conn", "connections by app/state"),
    "pg_max_connections": MetricDef('max by (service) (pg_settings_max_connections)', ("service",), "conn", "max_connections"),
    "pg_max_tx_seconds": MetricDef('max by (application_name) (pg_stat_activity_max_tx_duration{datname="shop"})', ("application_name",), "s", "longest open transaction"),
    "redis_up": MetricDef('max by (service) (redis_up)', ("service",), "bool", "redis reachable"),
    # traces-derived (Tempo metrics generator)
    "span_p95": MetricDef(
        'histogram_quantile(0.95, sum by (service, span_name, le) (rate(traces_spanmetrics_latency_bucket[1m])))',
        ("service", "span_name"), "s", "span p95 latency"),
    "span_rps": MetricDef('sum by (service, span_name) (rate(traces_spanmetrics_calls_total[1m]))', ("service", "span_name"), "req/s", "span rate"),
    "span_error_rps": MetricDef(
        'sum by (service, span_name) (rate(traces_spanmetrics_calls_total{status_code="STATUS_CODE_ERROR"}[1m]))',
        ("service", "span_name"), "err/s", "span errors"),
    "edge_rps": MetricDef('sum by (client, server) (rate(traces_service_graph_request_total[1m]))', ("client", "server"), "req/s", "service graph edge rate"),
    "edge_failed_rps": MetricDef('sum by (client, server) (rate(traces_service_graph_request_failed_total[1m]))', ("client", "server"), "err/s", "failed edge rate"),
    # alerting state
    "alerts_firing": MetricDef('max by (alertname, route, service, workload) (ALERTS{alertstate="firing",env="lab"})',
                               ("alertname", "route", "service", "workload"), "bool", "firing alerts"),
}


def normalize_labels(metric_id: str, labels: dict[str, str]) -> tuple[str, ...]:
    definition = METRICS[metric_id]
    mapped = dict(labels)
    if "workload" in mapped and "service" in definition.labels and "service" not in mapped:
        mapped["service"] = mapped.pop("workload")
    return tuple(mapped.get(name, "") for name in definition.labels)
