# ADR-008: LLM provider abstraction

**Status:** accepted

## Decision
`LLMProvider.complete(model, system, messages, tools, json_schema, effort)` with:
- `hosted` (official SDK, default): structured outputs via `output_config.format`, strict tool schemas, a cached system prompt,
  server-side refusal fallbacks on models that support them, token and cost accounting per call;
- `openai_compat` / `azure_openai`: OpenAI, Azure OpenAI deployments and local models through Ollama;
- `fake`: scripted responses for deterministic tests.

Every call is stored in `llm_calls` and counted against the incident budget (calls, tokens, USD).
