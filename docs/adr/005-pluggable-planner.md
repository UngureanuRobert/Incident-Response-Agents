# ADR-005: Pluggable planner — heuristic, LLM and hybrid

**Status:** accepted

## Decision
The Commander calls `Planner.decide(state) -> Decision`. Three implementations:
- **heuristic** — fault-signature scoring plus information-gain check selection; deterministic, no LLM;
- **llm** — a model behind the provider layer (ADR-008), hosted or local, returns schema-constrained JSON; code validates evidence citations and the typed
  action space, and calibrates confidence (single-source and contradicted hypotheses are capped);
- **hybrid** — the LLM also sees the heuristic ranking as a labelled "second opinion", and the evidence can veto its
  conclusion: when the signature model weighs the evidence against the concluded hypothesis (cited by the model or not),
  the heuristic decides that round.

Any LLM failure (API error, refusal, invalid output after retries, exhausted budget) falls back to the heuristic for that round and
is recorded on the decision. A decision the Commander cannot carry out (only checks that already ran, nothing to
re-observe, the observation limit reached) falls back to the heuristic planner's own decision, with its checks.

Output whose meaning is unambiguous is normalised before validation, because small local models write it loosely
(`"E2: latency up"` for E2, a check key as the focus, confidences summing past 1); an evidence ID that does not exist is
still rejected. With Qwen 3.5 4B, together with the veto, this cut the hybrid incidents with a fallback round from 43 % to
27 %.

## Why
A measurable baseline (how much does the LLM add, and where?), graceful degradation, and a CI that runs without API keys.
