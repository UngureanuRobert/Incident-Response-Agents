# ADR-008: LLM provider abstraction

**Status:** accepted

## Decision
`LLMProvider.complete(model, system, messages, tools, json_schema, effort)` with:
- `hosted`: a hosted LLM API with structured outputs via `output_config.format`, strict tool schemas, a cached system prompt,
  server-side refusal fallbacks on models that support them, token and cost accounting per call;
- `openai_compat` / `azure_openai`: OpenAI, Azure OpenAI deployments and local models through Ollama;
- `fake`: scripted responses for deterministic tests.

Every call is stored in `llm_calls` and counted against the incident budget (calls, tokens, USD).

## Why
The planners must not depend on one vendor. The UI, the configuration and the reports name the role (`hosted`,
`openai_compat`, `LLM_API_KEY`), so changing the model is a configuration change. The default is no LLM at all
(`INCIDENT_AGENTS_LLM_PROVIDER=none`, heuristic planner): the system is complete without one.
