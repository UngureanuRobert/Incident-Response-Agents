# ADR-013: Repair loose model output, and let the evidence veto a conclusion

**Status:** accepted

## Context
The decision trails of the first Qwen run showed a model that mostly reasoned well but wrote its answer loosely: evidence
cited as `"E2: latency up"`, a check key used as the focus, confidences summing to 1.1. Validation rejected the answer
three times and the round fell back to the heuristic planner. In a few cases the model was confidently wrong: it concluded
a connection leak at confidence 1.0 while leaving out the reading of a healthy pool.

## Decision
- **Normalise only what has one possible meaning** (the ID a citation starts with, an agent named inside a check key,
  confidences rescaled to 1). An evidence ID that does not exist is still rejected, and every repair is recorded.
- **Evidence veto in hybrid mode:** when the signature model puts more weight against the concluded hypothesis than for it,
  cited or not, the heuristic planner decides that round.
- **Fallbacks keep working:** a planner that proposes only checks already run hands over to the heuristic planner's own
  checks instead of ending the investigation early.
- **Prompt rule "name the mechanism, not only the trigger":** a change that causes a fault a more specific category
  describes is that category, with the change as its trigger. This is the convention the ground truth already follows.

## Why
The model proposes and the code disposes: being tolerant about format costs no safety as long as what is trusted (real
evidence, typed checks, policy) stays strict.

## Consequences
On the development cases hybrid went from 26 to 28 of 30 and llm from 21 to 27. Two limits are known and documented: the veto
does not cover the five categories without a signature, and a citation such as "E2, E5" keeps only the first ID.
