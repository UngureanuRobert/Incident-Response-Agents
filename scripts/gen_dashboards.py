"""Generate the provisioned Grafana dashboards (lab overview + agent system).

Each dashboard opens on one short section that answers "is it healthy?". Everything else stays available in collapsed
rows, so no signal is lost and nothing competes for attention until it is needed.

Counts are whole numbers: stat panels read exact gauges computed from the event store, and time series of events use
round(increase(...)), because Prometheus increase() extrapolates and returns fractions such as 27.3 incidents.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "infra" / "observability" / "grafana" / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}


def ts_panel(title, targets, unit="short", w=12, h=8, stack=False, decimals=None):
    defaults = {"unit": unit, "min": 0, "custom": {"lineWidth": 1, "fillOpacity": 10 if not stack else 40,
                                                   "stacking": {"mode": "normal" if stack else "none"}}}
    if unit == "percentunit":
        defaults["max"] = 1  # a ratio: without this, an all-zero series gets an axis up to 10000%
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "timeseries", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": h},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
        "targets": [{"datasource": PROM, "expr": expr, "legendFormat": legend, "refId": chr(65 + i)} for i, (expr, legend) in enumerate(targets)],
    }


def count_panel(title, targets, **kw):
    """Events per window: whole numbers on the axis and in the tooltip."""
    return ts_panel(title, [(f"round({expr})", legend) for expr, legend in targets], "short", decimals=0, **kw)


def stat(title, expr, unit="short", w=3, decimals=0):
    return {"type": "stat", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": 4},
            "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals, "noValue": "—"}, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value", "graphMode": "none"},
            "targets": [{"datasource": PROM, "expr": expr, "refId": "A"}]}


def table(title, expr, w=12, h=8, empty="No data"):
    return {"type": "table", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": h},
            "fieldConfig": {"defaults": {"noValue": empty}, "overrides": []},
            "targets": [{"datasource": PROM, "expr": expr, "format": "table", "instant": True, "refId": "A"}],
            "transformations": [{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True, "__name__": True}}}]}


def logs(title, expr, w=24, h=10):
    return {"type": "logs", "title": title, "datasource": LOKI, "gridPos": {"w": w, "h": h},
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"},
            "targets": [{"datasource": LOKI, "expr": expr, "refId": "A"}]}


def _flow(panels, y, ids):
    x = line_h = 0
    for p in panels:
        p["id"] = next(ids)
        w, h = p["gridPos"]["w"], p["gridPos"]["h"]
        if x + w > 24:
            x, y, line_h = 0, y + line_h, 0
        p["gridPos"].update({"x": x, "y": y})
        x += w
        line_h = max(line_h, h)
    return y + line_h


def layout(sections):
    """sections: (title, panels, collapsed). A collapsed row carries its panels inside it, as Grafana stores them."""
    ids, y, out = itertools.count(1), 0, []
    for title, panels, collapsed in sections:
        head = {"type": "row", "title": title, "collapsed": collapsed, "id": next(ids), "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}
        out.append(head)
        y += 1
        end = _flow(panels, y, ids)
        if collapsed:
            head["panels"] = panels
        else:
            out.extend(panels)
            y = end
    return out


def dashboard(uid, title, sections, tags):
    return {"uid": uid, "title": title, "tags": tags, "timezone": "browser", "schemaVersion": 39, "version": 1, "editable": True,
            "refresh": "10s", "time": {"from": "now-30m", "to": "now"}, "panels": layout(sections)}


LAB = [
    ("Is the shop healthy? Traffic, errors, latency, saturation", [
        ts_panel("Traffic by route", [("route:gateway_requests:rate1m", "{{route}}")], "reqps", w=6),
        ts_panel("Errors: 5xx ratio by route", [("route:gateway_errors:rate1m / clamp_min(route:gateway_requests:rate1m, 0.01)", "{{route}}")], "percentunit", w=6),
        ts_panel("Latency: p95 by route", [("route:gateway_latency_p95:1m", "{{route}}")], "s", w=6),
        ts_panel("Saturation: CPU of limit", [("sum by (workload) (rate(container_cpu_usage_seconds_total[1m])) / max by (workload) (container_spec_cpu_limit_cores)", "{{workload}}")], "percentunit", w=6),
        table("Firing alerts", 'ALERTS{alertstate="firing",env="lab"}', w=24, h=5, empty="No alerts firing"),
    ], False),
    ("Services and dependencies", [
        ts_panel("Server p95 by service", [('histogram_quantile(0.95, sum by (service, le) (rate(http_server_duration_seconds_bucket{env="lab"}[1m])))', "{{service}}")], "s"),
        ts_panel("5xx ratio by service", [('sum by (service) (rate(http_server_requests_total{env="lab",status=~"5.."}[1m])) / clamp_min(sum by (service) (rate(http_server_requests_total{env="lab"}[1m])), 0.01)', "{{service}}")], "percentunit"),
        # declined cards are ordinary 4xx answers: counting them drew a permanent "error" line on a healthy system
        ts_panel("Outbound failures by peer and type", [('sum by (service, peer, error_type) (rate(http_client_requests_total{env="lab",error_type!~"none|http_4xx"}[1m]))', "{{service}}→{{peer}} {{error_type}}")], "reqps"),
        ts_panel("Outbound p95 by peer", [('histogram_quantile(0.95, sum by (service, peer, le) (rate(http_client_duration_seconds_bucket{env="lab"}[1m])))', "{{service}}→{{peer}}")], "s"),
    ], True),
    ("Resources", [
        ts_panel("CPU usage vs limit (cores)", [("sum by (workload) (rate(container_cpu_usage_seconds_total[1m]))", "{{workload}}"),
                                                ("max by (workload) (container_spec_cpu_limit_cores)", "{{workload}} limit")], "short", w=8),
        ts_panel("Memory working set", [("max by (workload) (container_memory_working_set_bytes)", "{{workload}}")], "bytes", w=8),
        count_panel("Restarts / OOM kills", [("sum by (workload) (increase(container_restarts_total[2m]))", "{{workload}} restarts"),
                                             ("sum by (workload) (increase(container_oom_events_total[5m]))", "{{workload}} OOM")], w=8),
        ts_panel("DB pool in use / waiting", [('max by (service) (db_pool_in_use_connections{env="lab"})', "{{service}} in use"),
                                              ('max by (service) (db_pool_waiting_requests{env="lab"})', "{{service}} waiting"),
                                              ('max by (service) (db_pool_max_connections{env="lab"})', "{{service}} max")], "short", decimals=0),
        ts_panel("PostgreSQL connections by app/state", [('sum by (application_name, state) (pg_stat_activity_count{datname="shop"})', "{{application_name}} {{state}}")], "short", decimals=0),
    ], True),
    ("Traces and logs", [
        ts_panel("Service graph failures", [("sum by (client, server) (rate(traces_service_graph_request_failed_total[1m]))", "{{client}}→{{server}}")], "reqps"),
        ts_panel("Slowest spans (p95)", [("topk(8, histogram_quantile(0.95, sum by (service, span_name, le) (rate(traces_spanmetrics_latency_bucket[1m]))))", "{{service}} {{span_name}}")], "s"),
        logs("Errors and warnings (lab)", '{env="lab", level=~"error|critical|fatal|warning"}'),
    ], True),
]

AGENTS = [
    ("Last 24 hours", [
        stat("Incidents", "sum(max by (status) (incident_agents_incidents_24h))"),
        stat("Resolved", 'max(incident_agents_incidents_24h{status="resolved"})'),
        stat("Escalated", 'max(incident_agents_incidents_24h{status="escalated"})'),
        stat("Awaiting approval", 'max(incident_agents_incidents_24h{status="awaiting_approval"})'),
        stat("Active runs", "sum(incident_agents_active_workflow_runs)"),
        stat("Time to diagnosis", "max(incident_agents_median_time_to_diagnosis_24h_seconds) >= 0", "s", decimals=1),
        stat("Blocked actions", "max(incident_agents_policy_blocked_actions_24h)"),
        stat("Refused requests", "round(sum(increase(incident_agents_api_rejections_total[24h])) or vector(0))"),
    ], False),
    ("Security: what was refused", [
        count_panel("Remediation proposals blocked by policy", [("sum by (type) (increase(incident_agents_policy_blocks_total[10m]))", "{{type}}")]),
        count_panel("API requests refused, by reason", [("sum by (reason) (increase(incident_agents_api_rejections_total[10m]))", "{{reason}}")]),
    ], True),
    ("Agents and tools", [
        ts_panel("Agent tasks by agent/status", [("sum by (agent, status) (rate(incident_agents_agent_tasks_total[5m]))", "{{agent}} {{status}}")], "ops", stack=True),
        ts_panel("Agent task duration p95", [("histogram_quantile(0.95, sum by (agent, le) (rate(incident_agents_agent_task_duration_seconds_bucket[5m])))", "{{agent}}")], "s"),
        ts_panel("Tool call latency p95", [("histogram_quantile(0.95, sum by (tool, le) (rate(incident_agents_tool_call_duration_seconds_bucket[5m])))", "{{tool}}")], "s"),
        ts_panel("Tool calls by status", [("sum by (tool, status) (rate(incident_agents_tool_calls_total[5m]))", "{{tool}} {{status}}")], "ops", stack=True),
    ], True),
    ("Planner and LLM", [
        count_panel("Planner decisions", [("sum by (planner, decision, fallback) (increase(incident_agents_planner_decisions_total[5m]))", "{{planner}} {{decision}} fallback={{fallback}}")], stack=True),
        ts_panel("LLM tokens", [("sum by (model, kind) (rate(incident_agents_llm_tokens_total[5m]))", "{{model}} {{kind}}")], "short"),
        ts_panel("LLM latency p95", [("histogram_quantile(0.95, sum by (purpose, le) (rate(incident_agents_llm_latency_seconds_bucket[5m])))", "{{purpose}}")], "s"),
        ts_panel("LLM calls by status", [("sum by (purpose, status) (rate(incident_agents_llm_calls_total[5m]))", "{{purpose}} {{status}}")], "ops"),
        stat("LLM cost (24h)", "sum(increase(incident_agents_llm_cost_usd_total[24h])) or vector(0)", "currencyUSD", w=6, decimals=2),
    ], True),
    ("Durability and remediation", [
        count_panel("Workflow claims (resumed = recovered after crash/lease expiry)", [("sum by (resumed) (increase(incident_agents_workflow_claims_total[5m]))", "resumed={{resumed}}")]),
        count_panel("Task retries", [("sum by (agent) (increase(incident_agents_task_retries_total[5m]))", "{{agent}}")]),
        count_panel("Approvals", [("sum by (decision, auto) (increase(incident_agents_approvals_total[10m]))", "{{decision}} auto={{auto}}")]),
        count_panel("Remediation actions", [("sum by (type, status) (increase(incident_agents_actions_total[10m]))", "{{type}} {{status}}")]),
    ], True),
    ("Control plane logs", [logs("Control plane logs", '{env="incident-agents"}')], True),
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "lab-overview.json").write_text(json.dumps(dashboard("incident-agents-lab", "Incident Response Agents · Lab overview", LAB, ["incident-agents", "lab"]), indent=1), encoding="utf-8")
    (OUT / "agent-system.json").write_text(json.dumps(dashboard("incident-agents-agents", "Incident Response Agents · Agent system", AGENTS, ["incident-agents", "agents"]), indent=1), encoding="utf-8")
    print("wrote", sorted(p.name for p in OUT.glob("*.json")))


if __name__ == "__main__":
    main()
