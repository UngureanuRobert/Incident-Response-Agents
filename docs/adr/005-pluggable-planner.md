# ADR-005: Pluggable planner — heuristic, LLM and hybrid

**Status:** accepted

## Decision
The Commander calls `Planner.decide(state) -> Decision`. Three implementations:
- **heuristic** — fault-signature scoring plus information-gain check selection; deterministic, no LLM;
- **llm** — a hosted LLM (default a large hosted model) returns schema-constrained JSON; code validates evidence citations and the typed
  action space, and calibrates confidence (single-source and contradicted hypotheses are capped);
- **hybrid** — the LLM also sees the heuristic ranking as a labelled "second opinion".

Any LLM failure (API error, refusal, invalid output after retries, exhausted budget) falls back to the heuristic for that round and
is recorded on the decision.

## Why
A measurable baseline (how much does the LLM add, and where?), graceful degradation, and a CI that runs without API keys.
