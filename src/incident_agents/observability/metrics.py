"""Prometheus metrics describing the agent system itself."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

INCIDENTS = Counter("incident_agents_incidents_total", "Incidents created", ["source"])
INCIDENT_OUTCOMES = Counter("incident_agents_incident_outcomes_total", "Incidents reaching a terminal state", ["status"])
TIME_TO_DIAGNOSIS = Histogram("incident_agents_time_to_diagnosis_seconds", "Incident creation to diagnosis",
                              buckets=(0.5, 1, 2, 5, 10, 15, 30, 45, 60, 90, 120, 180, 240, 300, 450, 600, 900))
ROUNDS = Counter("incident_agents_investigation_rounds_total", "Investigation rounds", ["planner"])
DECISIONS = Counter("incident_agents_planner_decisions_total", "Planner decisions", ["planner", "decision", "fallback"])
AGENT_TASKS = Counter("incident_agents_agent_tasks_total", "Agent tasks finished", ["agent", "focus", "status"])
AGENT_TASK_DURATION = Histogram("incident_agents_agent_task_duration_seconds", "Agent task duration", ["agent"],
                                buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 90))
TOOL_CALLS = Counter("incident_agents_tool_calls_total", "Tool calls", ["tool", "operation", "status"])
TOOL_DURATION = Histogram("incident_agents_tool_call_duration_seconds", "Tool call latency", ["tool", "operation"],
                          buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20))
LLM_CALLS = Counter("incident_agents_llm_calls_total", "LLM calls", ["purpose", "model", "status"])
LLM_TOKENS = Counter("incident_agents_llm_tokens_total", "LLM tokens", ["model", "kind"])
LLM_COST = Counter("incident_agents_llm_cost_usd_total", "LLM cost in USD", ["model"])
LLM_LATENCY = Histogram("incident_agents_llm_latency_seconds", "LLM call latency", ["purpose", "model"],
                        buckets=(0.5, 1, 2, 5, 10, 20, 40, 80, 160))
ACTIONS = Counter("incident_agents_actions_total", "Remediation actions by outcome", ["type", "status"])
APPROVALS = Counter("incident_agents_approvals_total", "Approval decisions", ["decision", "auto"])
TASK_RETRIES = Counter("incident_agents_task_retries_total", "Agent task retries", ["agent"])
RUN_CLAIMS = Counter("incident_agents_workflow_claims_total", "Workflow run claims by orchestrators", ["resumed"])
ACTIVE_RUNS = Gauge("incident_agents_active_workflow_runs", "Workflow runs being driven by this orchestrator")
# Counts shown as whole numbers come from the event store: Prometheus increase() extrapolates and returns fractions.
INCIDENTS_24H = Gauge("incident_agents_incidents_24h", "Incidents opened in the last 24 h, by current status", ["status"])
BLOCKED_ACTIONS_24H = Gauge("incident_agents_policy_blocked_actions_24h", "Proposed actions the policy blocked in the last 24 h")
MEDIAN_TTD_24H = Gauge("incident_agents_median_time_to_diagnosis_24h_seconds", "Median time to diagnosis over the last 24 h")
POLICY_BLOCKS = Counter("incident_agents_policy_blocks_total", "Remediation proposals blocked by the policy", ["type"])
API_REJECTIONS = Counter("incident_agents_api_rejections_total", "API requests refused", ["reason"])
for _reason in ("missing_key", "invalid_key", "forbidden_role", "invalid_webhook_token"):
    API_REJECTIONS.labels(reason=_reason)
