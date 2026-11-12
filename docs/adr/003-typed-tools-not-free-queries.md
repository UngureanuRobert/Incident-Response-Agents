# ADR-003: Typed, allowlisted tool operations instead of free-form PromQL/LogQL/SQL

**Status:** accepted

## Decision
Agents (and the LLM) call operations such as `prometheus.range(metric_id)`, `loki.fetch(service, levels, contains)` or
`postgres.blocking_locks`. Metric ids map to fixed PromQL in `src/incident_agents/tools/catalog.py`; SQL diagnostics are a fixed dictionary
run with the `pg_monitor` role, a statement timeout and a read-only transaction. Every call goes through `ToolContext.call`:
permission check, per-incident budget, timeout, bounded retries for transient failures, secret redaction, an audit row in
`tool_calls` and an OpenTelemetry span.

## Why
Validation and least privilege; compact, comparable outputs; and a finite query space, which is exactly what makes record & replay
possible (ADR-007). An LLM cannot be talked — or prompt-injected — into running arbitrary queries.

## Trade-off
Less expressive than raw PromQL. A new question needs a catalog entry, i.e. a reviewed code change.
