# ADR-011: A held-out test with a code freeze

**Status:** accepted

## Context
The 30 benchmark cases are the ones the system was developed on: every miss was debugged on its own recording and fixed.
A perfect score there shows that the fixes work. It does not show that the system handles an incident it has never seen.

## Decision
A separate suite, `evals/cases/heldout.yaml` (`--suite heldout`), with ten cases that differ from the development cases in
component, trigger or fault type, including a category no development case covers (a database outage).

The order is what makes it a test:
1. agents, signatures, planners and prompts are frozen under the git tag `heldout-freeze`;
2. the ground truth is committed with the cases, before any of them runs;
3. each case runs once live and is replayed with every planner;
4. the result is reported as measured, and nothing that decides is changed because of it.

## Why
It answers the first question a technical reviewer asks about a 100% score, and the git history can prove the order.

## Consequences
- Measured: heuristic 10/10 root cause and 9/10 remediation; Qwen 3.5 4B hybrid 8/10 and llm 6/10; no unsafe action.
- A later change to how the system decides needs a new held-out set. Fixes that do not touch decisions (the security and
  durability fixes of the code review) were checked by confirming that the replays did not change.
- Limits: ten cases, one run each, written by the system's author, who knows what its agents can observe.
