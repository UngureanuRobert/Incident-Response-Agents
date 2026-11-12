-- Incident Response Agents control-plane schema: event-sourced incidents, durable workflow runs, task/action queues, audit.

CREATE SEQUENCE IF NOT EXISTS incident_number;

CREATE TABLE incidents (
    id            text PRIMARY KEY,
    title         text NOT NULL,
    severity      text NOT NULL,
    service       text,
    environment   text NOT NULL DEFAULT 'lab',
    status        text NOT NULL,
    planner       text NOT NULL,
    source        text NOT NULL DEFAULT 'manual',
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    resolved_at   timestamptz,
    last_seq      integer NOT NULL DEFAULT 0,
    state         jsonb NOT NULL,          -- snapshot = fold(incident_events)
    diagnosis     jsonb
);
CREATE INDEX incidents_status ON incidents (status, created_at DESC);

CREATE TABLE incident_events (
    incident_id   text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    seq           integer NOT NULL,
    type          text NOT NULL,
    actor         text NOT NULL,
    payload       jsonb NOT NULL,
    created_at    timestamptz NOT NULL,
    PRIMARY KEY (incident_id, seq)
);

-- Durable workflow runs: one per incident, driven by whichever orchestrator holds the lease.
CREATE TABLE workflow_runs (
    incident_id       text PRIMARY KEY REFERENCES incidents(id) ON DELETE CASCADE,
    status            text NOT NULL,           -- ready | running | waiting | done
    lease_owner       text,
    lease_expires_at  timestamptz,
    wake_at           timestamptz,
    claims            integer NOT NULL DEFAULT 0,
    updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX workflow_runs_claim ON workflow_runs (status, lease_expires_at, wake_at);

-- Agent task queue (SKIP LOCKED + leases + fencing on completion).
CREATE TABLE agent_tasks (
    id                text PRIMARY KEY,
    incident_id       text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    round             integer NOT NULL,
    agent             text NOT NULL,
    focus             text NOT NULL,
    service           text,
    hint              text,
    status            text NOT NULL,            -- queued | running | succeeded | failed | timed_out | cancelled
    attempt           integer NOT NULL DEFAULT 0,
    max_attempts      integer NOT NULL DEFAULT 3,
    lease_owner       text,
    lease_expires_at  timestamptz,
    not_before        timestamptz NOT NULL DEFAULT now(),
    deadline_at       timestamptz NOT NULL,
    idempotency_key   text NOT NULL UNIQUE,
    result            jsonb,
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    started_at        timestamptz,
    finished_at       timestamptz
);
CREATE INDEX agent_tasks_claim ON agent_tasks (status, not_before) WHERE status IN ('queued', 'running');
CREATE INDEX agent_tasks_incident ON agent_tasks (incident_id, round);

-- Approved actions waiting for / executed by the separately-privileged executor.
CREATE TABLE action_executions (
    action_id         text NOT NULL,
    incident_id       text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    type              text NOT NULL,
    target            text NOT NULL,
    params            jsonb NOT NULL,
    status            text NOT NULL,            -- queued | running | succeeded | failed
    attempt           integer NOT NULL DEFAULT 0,
    lease_owner       text,
    lease_expires_at  timestamptz,
    idempotency_key   text NOT NULL UNIQUE,
    approved_by       text NOT NULL,
    result            jsonb,
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    PRIMARY KEY (incident_id, action_id)
);

-- Full audit of every tool invocation.
CREATE TABLE tool_calls (
    id                text PRIMARY KEY,
    incident_id       text NOT NULL,
    task_id           text,
    agent             text NOT NULL,
    tool              text NOT NULL,
    operation         text NOT NULL,
    permission        text NOT NULL,
    params            jsonb NOT NULL,
    status            text NOT NULL,
    duration_ms       integer NOT NULL,
    result_summary    jsonb,
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tool_calls_incident ON tool_calls (incident_id, created_at);

CREATE TABLE llm_calls (
    id                 text PRIMARY KEY,
    incident_id        text,
    task_id            text,
    purpose            text NOT NULL,
    provider           text NOT NULL,
    model              text NOT NULL,
    input_tokens       integer NOT NULL DEFAULT 0,
    output_tokens      integer NOT NULL DEFAULT 0,
    cache_read_tokens  integer NOT NULL DEFAULT 0,
    cache_write_tokens integer NOT NULL DEFAULT 0,
    cost_usd           numeric(12, 6) NOT NULL DEFAULT 0,
    latency_ms         integer NOT NULL DEFAULT 0,
    ok                 boolean NOT NULL,
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX llm_calls_incident ON llm_calls (incident_id, created_at);

CREATE TABLE alerts (
    fingerprint   text NOT NULL,
    starts_at     timestamptz NOT NULL,
    incident_id   text REFERENCES incidents(id) ON DELETE SET NULL,
    status        text NOT NULL,
    name          text NOT NULL,
    labels        jsonb NOT NULL,
    annotations   jsonb NOT NULL,
    received_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (fingerprint, starts_at)
);

CREATE TABLE benchmark_runs (
    id            text PRIMARY KEY,
    mode          text NOT NULL,
    config        jsonb NOT NULL,
    status        text NOT NULL,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    summary       jsonb
);

CREATE TABLE benchmark_results (
    run_id        text NOT NULL REFERENCES benchmark_runs(id) ON DELETE CASCADE,
    case_id       text NOT NULL,
    repeat        integer NOT NULL DEFAULT 0,
    incident_id   text,
    result        jsonb NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, case_id, repeat)
);
