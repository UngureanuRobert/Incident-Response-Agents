# ADR-010: Watchful waiting instead of early escalation

**Status:** accepted

## Context
Alerts fire on symptoms, and the investigation starts within a second of the alert. Several fault classes are still
developing at that moment: a connection leak has drained only part of the pool, a dropped index has produced a handful of
slow statements, a CPU regression has not yet saturated the CPU limit (rate windows lag by a minute), a traffic ramp is
still ramping. The first live benchmark showed the cost: the planner ran every discriminating check within seconds, found
the evidence ambiguous and escalated (or settled for a partial conclusion) although the answer would have been obvious a
minute later. An on-call engineer in the same situation keeps watching for a few minutes.

## Decision
- A planner may return a fourth decision type, `observe`: re-run a set of checks after `observe_after_s` seconds
  (heuristic default 45 s; LLM chooses 15-120 s). Re-running completed checks is allowed only for `observe`.
- The heuristic planner observes when no check has information value left and the top hypothesis is below the conclusion
  threshold. It re-runs the golden signals, the error patterns and the discriminating checks of the three leading
  hypotheses. The LLM planner gets the same option and the same limit through the prompt, the JSON schema and validation.
- At most `INCIDENT_AGENTS_MAX_OBSERVATIONS` (default 2) observation rounds per incident; after that the old behaviour applies
  (partial conclusion above the escalation threshold, else escalate). Budget exhaustion never waits.
- A re-observed check **supersedes** its earlier evidence: `IncidentState.current_evidence()` keeps only the evidence of
  the latest successful run of each check, so a stale "pool healthy" no longer cancels a fresh "pool saturated". Older
  evidence stays in the event log and remains citable.
- The commander schedules the round with the task queue's `not_before`; the run lease and round deadline account for the
  delay, so a crash during the wait is recovered like any other round. In replay (`INCIDENT_AGENTS_VIRTUAL_TIME`) nothing waits: the
  replay clock adds the delay to the virtual time of the round.

## Consequences
- Slow-onset incidents take up to ~90 s longer to diagnose, but are diagnosed instead of escalated. Fast, unambiguous
  incidents are unaffected (they conclude before any observation).
- Datasets recorded by the live benchmark keep recording for at least 180 s after the alert, so replays that wait have
  data to look at, and they store the live round pace (`round_seconds`) that the replay clock uses.
