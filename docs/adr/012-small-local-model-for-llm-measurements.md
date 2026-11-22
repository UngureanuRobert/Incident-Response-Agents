# ADR-012: Measure the LLM planners with a small open model

**Status:** accepted

## Context
The LLM planners needed real measurements, repeatable and at a known, low cost. A laptop GPU (RTX 2050, 4 GB) ran the
model partly on the CPU, at about 6 minutes per case.

## Decision
Qwen 3.5 4B (Q4_K_M) served by Ollama through the OpenAI-compatible provider, on a rented 32 GB GPU reached over an SSH
tunnel, against the replay recordings. Thinking mode is off (`INCIDENT_AGENTS_OPENAI_REASONING_EFFORT=none`).

## Why
- **Open weights and a pinned digest:** the same model can be run again.
- **Replay:** every planner sees exactly the same telemetry, so differences come from the planner.
- **Cost:** all the runs together cost about 3 USD of GPU time.
- **Thinking off:** with it on, one short decision took 699 s and stopped at the 6000-token limit without an answer; off,
  the same call took 16 s on the laptop.

## Consequences
A 4B model is a lower bound on what an LLM planner can do. Larger models and run-to-run variance are not measured yet.
