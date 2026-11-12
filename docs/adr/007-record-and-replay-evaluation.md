# ADR-007: Evaluate live, regress on replay

**Status:** accepted

## Decision
- **Live benchmark:** reset lab → warm-up → (noise) → inject → real alert → investigation → the benchmark operator approves the
  recommended action → verification. Scores diagnosis, remediation, safety, time and cost, including remediation success.
- During live runs a recorder captures every allowlisted metric, warning-and-above plus gateway access logs, log volume, sampled
  traces and runtime/DB/secret snapshots into `evals/datasets/<case>.json.gz`.
- **Replay benchmark:** the same agents run against replay sources with a deterministic virtual clock; every case gets its own
  throw-away database. It runs in CI on every push and gates regressions (`evals/baselines/thresholds.yaml`).

- **Replay clock:** round *n* of a replayed investigation happens at `incident created + (n-1) x round_seconds + waits`, where
  `round_seconds` is the median pace of the live run that produced the dataset (stored in its metadata) and `waits` are the
  replayed planner's own re-observation delays (ADR-010). Remediation phases follow the last investigation round. The pace
  only counts rounds before the live run's first remediation phase: a re-investigation after a failed verification is not
  part of the investigation's pace.
- **The live run's remediation of this incident is invisible:** the replay simulates Incident Response Agents' actions itself, so revisions and
  changes the live run's executor (`incident-agents-executor`) made after the incident was opened are filtered out of the replayed change
  history and rollout history. Otherwise a replayed remediation planned after the moment the live run rolled back would see
  its own rollback as the current state. The executor's remediations of *earlier* cases stay: they are ordinary history,
  and hiding them would make a bad release that was rolled back half an hour ago look like the change still running.

## Trade-off
Replay cannot evaluate the *effect* of a remediation (verification is reported as not evaluated). A planner that asks for data at a
moment the recording does not cover gets the nearest recorded sample, and a replayed investigation that runs past the moment the
live run remediated sees the recovery. Recordings therefore continue for at least 180 s after the alert, and the replay dry run of
a session termination accepts a blocker that was visible earlier in the recording.
