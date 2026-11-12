# ADR-002: Agent task queue on PostgreSQL instead of Redis/RabbitMQ

**Status:** accepted

## Decision
`agent_tasks` is the queue: claim with `SKIP LOCKED`, lease + heartbeat, retry with backoff (`not_before`), idempotency key
`incident:round:agent.focus:service`, and **fenced completion** (`WHERE lease_owner = me AND status = 'running'`) executed in the
same transaction as the evidence events. `LISTEN/NOTIFY` wakes workers and orchestrators; polling is only a fallback.

## Why
A task's result and the incident state change atomically, so evidence is never lost or duplicated, and a worker whose lease expired
cannot overwrite the result of the worker that took over (`test_stale_worker_cannot_commit_after_losing_its_lease`). The volume is
tens of tasks per incident — far below where a dedicated broker pays for itself.

## Consequences
One less moving part. Redis stays where it belongs: inside the investigated application.
