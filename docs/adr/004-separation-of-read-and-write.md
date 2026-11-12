# ADR-004: Read-only agents, separately privileged action executor

**Status:** accepted

## Decision
- Agent workers hold only the lab **read** token and the `incident_agents_monitor` database role.
- The orchestrator holds no infrastructure credentials at all.
- Only `incident-agents-executor` holds the **write** token. It executes an action only if the event-sourced incident record says it was
  approved (`decided_by` set), with an idempotency key derived from the incident and action id.
- The lab platform enforces scopes server-side: read and write tokens are disjoint; the admin token is only for fault injection.
- Database remediations use the narrow `incident_agents_remediator` role (`pg_signal_backend` + index ownership), never the superuser.

## Why
A compromised or prompt-injected agent has nothing to act with. Approval cannot be bypassed by writing to the queue because the
executor re-checks the incident record, and replaying an execution after a crash never applies it twice.
