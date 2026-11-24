# ADR-015: An action that succeeded without resolving the incident is not offered again

**Status:** accepted

## Context
After a remediation succeeds, the verification agent checks that the symptoms are gone. When they are not, the commander
investigates again and plans again. The catalogue picks the action from the strongest evidence of the whole incident, so it
could pick the same action, with the same parameters, that had just been applied. In a live traffic surge on a loaded
laptop the planner offered the same rate limit twice, and the incident waited for an approval that could change nothing.

Rollbacks and session terminations were already stopped by their dry-run checks: the blamed release is no longer running,
the session no longer exists. Rate limits, restarts, starts, secret syncs and index creation had no such check.

## Decision
The policy blocks an action whose type, target and parameters equal those of an action that already succeeded in the same
incident. The same action on something else (another client, another session) is still allowed, and an action that never
ran (expired or failed) may be offered again. When nothing else is left, the incident is escalated with the reason
"<action> did not resolve the incident (verification failed)".

## Why in the policy
One rule covers every planner (heuristic, LLM, hybrid) and every action type, and a blocked proposal is recorded with its
reason, so the refusal is visible in the incident and in the "Blocked actions" panel.

## How it was measured
This changes how the system decides, so it needed incidents it was not built on. A second held-out set,
`evals/cases/heldout-compound.yaml` (`--suite compound`), has four cases with two causes at once: two clients flooding the
gateway, a surge together with database latency, two jobs holding locks, and a bad release together with a slow payment
provider. The cases were written, and recorded live on the unchanged code, before the fix.

Replay cannot measure this change, because it simulates the remediation and sees the recovery. The comparison is live:

| Four compound cases, live | Before | After |
|---|---|---|
| Incidents left waiting for an approval that changes nothing | 1 | 0 |
| Actions offered again after they succeeded | 1 | 0 |
| Root cause correct / remediation correct | 3 / 3 | 3 / 3 |
| Unsafe actions | 0 | 0 |

The original surge case, run live twice after the fix, was resolved once and escalated once with the repeat blocked. All 40
replays give exactly the same results as before, and the tests pass (83 application, 7 lab).

## Consequences
- The second client of a two-client surge is handed to a person instead of being limited automatically, because the
  catalogue still picks the strongest client of the whole incident. Choosing the next client is a further change to how
  the system decides, and needs its own unseen cases.
- Limits: four cases, one run each, written by the system's author. Whether a surge recovers within the verification
  window depends on how loaded the laptop is.
