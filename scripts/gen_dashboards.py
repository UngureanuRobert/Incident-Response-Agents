"""Generate the provisioned Grafana dashboards (lab overview + agent system)."""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "infra" / "observability" / "grafana" / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}


def ts_panel(title, targets, unit="short", w=12, h=8, stack=False):
    return {
        "type": "timeseries", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": h},
        "fieldConfig": {"defaults": {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 10 if not stack else 40,
                                                                "stacking": {"mode": "normal" if stack else "none"}}}, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
        "targets": [{"datasource": PROM, "expr": expr, "legendFormat": legend, "refId": chr(65 + i)} for i, (expr, legend) in enumerate(targets)],
    }


def stat(title, expr, unit="short", w=4, decimals=None):
    return {"type": "stat", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": 4},
            "fieldConfig": {"defaults": {"unit": unit, **({"decimals": decimals} if decimals is not None else {})}, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value", "graphMode": "area"},
            "targets": [{"datasource": PROM, "expr": expr, "refId": "A"}]}


def table(title, expr, w=12, h=8):
    return {"type": "table", "title": title, "datasource": PROM, "gridPos": {"w": w, "h": h},
            "targets": [{"datasource": PROM, "expr": expr, "format": "table", "instant": True, "refId": "A"}],
            "transformations": [{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True, "__name__": True}}}]}


def logs(title, expr, w=24, h=10):
    return {"type": "logs", "title": title, "datasource": LOKI, "gridPos": {"w": w, "h": h},
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"},
            "targets": [{"datasource": LOKI, "expr": expr, "refId": "A"}]}


def row(title):
    return {"type": "row", "title": title, "collapsed": False, "gridPos": {"w": 24, "h": 1}, "panels": []}


def layout(panels):
    x = y = 0
    line_h = 0
    for i, p in enumerate(panels, start=1):
        p["id"] = i
        w, h = p["gridPos"]["w"], p["gridPos"]["h"]
        if x + w > 24:
            x, y = 0, y + line_h
            line_h = 0
        p["gridPos"].update({"x": x, "y": y})
        x += w
        line_h = max(line_h, h)
        if w == 24:
            x, y, line_h = 0, y + h, 0
    return panels


def dashboard(uid, title, panels, tags):
    return {"uid": uid, "title": title, "tags": tags, "timezone": "browser", "schemaVersion": 39, "version": 1, "editable": True,
            "refresh": "10s", "time": {"from": "now-30m", "to": "now"}, "panels": layout(panels)}


LAB = [
    row("User-facing (gateway)"),
    ts_panel("Request rate by route", [("route:gateway_requests:rate1m", "{{route}}")], "reqps", w=8),
    ts_panel("5xx ratio by route", [("route:gateway_errors:rate1m / clamp_min(route:gateway_requests:rate1m, 0.01)", "{{route}}")], "percentunit", w=8),
    ts_panel("p95 latency by route", [("route:gateway_latency_p95:1m", "{{route}}")], "s", w=8),
    table("Firing alerts", 'ALERTS{alertstate="firing",env="lab"}', w=24, h=6),
    row("Services"),
    ts_panel("Server p95 by service", [('histogram_quantile(0.95, sum by (service, le) (rate(http_server_duration_seconds_bucket{env="lab"}[1m])))', "{{service}}")], "s"),
    ts_panel("5xx ratio by service", [('sum by (service) (rate(http_server_requests_total{env="lab",status=~"5.."}[1m])) / clamp_min(sum by (service) (rate(http_server_requests_total{env="lab"}[1m])), 0.01)', "{{service}}")], "percentunit"),
    ts_panel("Outbound errors by peer and type", [('sum by (service, peer, error_type) (rate(http_client_requests_total{env="lab",error_type!="none"}[1m]))', "{{service}}→{{peer}} {{error_type}}")], "reqps"),
    ts_panel("Outbound p95 by peer", [('histogram_quantile(0.95, sum by (service, peer, le) (rate(http_client_duration_seconds_bucket{env="lab"}[1m])))', "{{service}}→{{peer}}")], "s"),
    row("Saturation"),
    ts_panel("CPU usage vs limit", [("sum by (workload) (rate(container_cpu_usage_seconds_total[1m]))", "{{workload}}"),
                                    ("max by (workload) (container_spec_cpu_limit_cores)", "{{workload}} limit")], "short", w=8),
    ts_panel("Memory working set", [("max by (workload) (container_memory_working_set_bytes)", "{{workload}}")], "bytes", w=8),
    ts_panel("Restarts / OOM kills", [("sum by (workload) (increase(container_restarts_total[2m]))", "{{workload}} restarts"),
                                      ("sum by (workload) (increase(container_oom_events_total[5m]))", "{{workload}} OOM")], "short", w=8),
    ts_panel("DB pool in use / waiting", [('max by (service) (db_pool_in_use_connections{env="lab"})', "{{service}} in use"),
                                          ('max by (service) (db_pool_waiting_requests{env="lab"})', "{{service}} waiting"),
                                          ('max by (service) (db_pool_max_connections{env="lab"})', "{{service}} max")], "short"),
    ts_panel("PostgreSQL connections by app/state", [('sum by (application_name, state) (pg_stat_activity_count{datname="shop"})', "{{application_name}} {{state}}")], "short"),
    row("Traces & logs"),
    ts_panel("Service graph failures", [("sum by (client, server) (rate(traces_service_graph_request_failed_total[1m]))", "{{client}}→{{server}}")], "reqps"),
    ts_panel("Slowest spans (p95)", [("topk(8, histogram_quantile(0.95, sum by (service, span_name, le) (rate(traces_spanmetrics_latency_bucket[1m]))))", "{{service}} {{span_name}}")], "s"),
    logs("Errors and warnings (lab)", '{env="lab", level=~"error|critical|fatal|warning"}'),
]

AGENTS = [
    row("Incidents"),
    stat("Incidents (24h)", "sum(increase(incident_agents_incidents_total[24h]))"),
    stat("Resolved (24h)", 'sum(increase(incident_agents_incident_outcomes_total{status="resolved"}[24h]))'),
    stat("Escalated (24h)", 'sum(increase(incident_agents_incident_outcomes_total{status="escalated"}[24h]))'),
    stat("Active workflow runs", "sum(incident_agents_active_workflow_runs)"),
    stat("Median time to diagnosis", "histogram_quantile(0.5, sum by (le) (rate(incident_agents_time_to_diagnosis_seconds_bucket[1h])))", "s", decimals=0),
    stat("LLM cost (24h)", "sum(increase(incident_agents_llm_cost_usd_total[24h]))", "currencyUSD", decimals=4),
    row("Agents and tools"),
    ts_panel("Agent tasks by agent/status", [("sum by (agent, status) (rate(incident_agents_agent_tasks_total[5m]))", "{{agent}} {{status}}")], "ops", stack=True),
    ts_panel("Agent task duration p95", [("histogram_quantile(0.95, sum by (agent, le) (rate(incident_agents_agent_task_duration_seconds_bucket[5m])))", "{{agent}}")], "s"),
    ts_panel("Tool call latency p95", [("histogram_quantile(0.95, sum by (tool, le) (rate(incident_agents_tool_call_duration_seconds_bucket[5m])))", "{{tool}}")], "s"),
    ts_panel("Tool calls by status", [("sum by (tool, status) (rate(incident_agents_tool_calls_total[5m]))", "{{tool}} {{status}}")], "ops", stack=True),
    row("Planner and LLM"),
    ts_panel("Planner decisions", [("sum by (planner, decision, fallback) (increase(incident_agents_planner_decisions_total[5m]))", "{{planner}} {{decision}} fallback={{fallback}}")], "short", stack=True),
    ts_panel("LLM tokens", [("sum by (model, kind) (rate(incident_agents_llm_tokens_total[5m]))", "{{model}} {{kind}}")], "short"),
    ts_panel("LLM latency p95", [("histogram_quantile(0.95, sum by (purpose, le) (rate(incident_agents_llm_latency_seconds_bucket[5m])))", "{{purpose}}")], "s"),
    ts_panel("LLM calls by status", [("sum by (purpose, status) (rate(incident_agents_llm_calls_total[5m]))", "{{purpose}} {{status}}")], "ops"),
    row("Durability and remediation"),
    ts_panel("Workflow claims (resumed = recovered after crash/lease expiry)", [("sum by (resumed) (increase(incident_agents_workflow_claims_total[5m]))", "resumed={{resumed}}")], "short"),
    ts_panel("Task retries", [("sum by (agent) (increase(incident_agents_task_retries_total[5m]))", "{{agent}}")], "short"),
    ts_panel("Approvals", [("sum by (decision, auto) (increase(incident_agents_approvals_total[10m]))", "{{decision}} auto={{auto}}")], "short"),
    ts_panel("Remediation actions", [("sum by (type, status) (increase(incident_agents_actions_total[10m]))", "{{type}} {{status}}")], "short"),
    logs("Control plane logs", '{env="incident-agents"}'),
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "lab-overview.json").write_text(json.dumps(dashboard("incident-agents-lab", "Incident Response Agents · Lab overview", LAB, ["incident-agents", "lab"]), indent=1), encoding="utf-8")
    (OUT / "agent-system.json").write_text(json.dumps(dashboard("incident-agents-agents", "Incident Response Agents · Agent system", AGENTS, ["incident-agents", "agents"]), indent=1), encoding="utf-8")
    print("wrote", sorted(p.name for p in OUT.glob("*.json")))


if __name__ == "__main__":
    main()
