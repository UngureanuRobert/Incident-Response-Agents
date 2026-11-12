-- Runtime overrides (e.g. the planner used for alert-created incidents during a benchmark run).
CREATE TABLE IF NOT EXISTS runtime_config (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
