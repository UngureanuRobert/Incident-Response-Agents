# ADR-001: Durable incident workflow as an event-sourced state machine on PostgreSQL

**Status:** accepted

## Context
An investigation runs for minutes, waits for agents and for humans (approval can take an hour), and must survive orchestrator and
worker crashes without losing decisions or repeating side effects. Options considered: Temporal, Celery/Prefect, or a purpose-built
state machine on the database that the audit trail already needs.

## Decision
Each incident is an append-only event log (`incident_events`, unique `(incident_id, seq)`) folded by a pure reducer into a snapshot
stored in the same row-locked transaction. The Incident Commander is a resumable state machine: every step loads the state, makes
one decision and persists it **together with its side effects** (task rows, execution rows, run state) via
`EventStore.transact(build, after)`. Workflow runs are claimed with `FOR UPDATE SKIP LOCKED`, held by leases renewed by heartbeat,
and parked without a lease while a human decides.

## Consequences
- Crash anywhere → the lease expires → another orchestrator resumes from the persisted phase
  (`tests/integration/test_workflow.py::test_orchestrator_crash_is_resumed_without_duplicates`).
- The full decision history is plain SQL; folding the log reproduces the stored snapshot exactly (asserted in tests).
- Retry/timer semantics that Temporal would provide are ours to maintain. The Commander depends only on `EventStore` and the queue
  classes, so moving to Temporal means re-implementing those interfaces as workflows/activities, not rewriting agents or planners.
