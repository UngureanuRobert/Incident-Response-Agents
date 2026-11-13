"""LLM providers behind one small interface.

* anthropic      - official Anthropic SDK (default; Claude models, structured outputs, prompt caching,
                   server-side refusal fallbacks on models that support them)
* openai_compat  - OpenAI-compatible chat completions (OpenAI, local Ollama, vLLM)
* azure_openai   - Azure OpenAI deployments
* fake           - scripted responses for tests
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .pricing import cost_usd

FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    pass


class LLMRefusal(LLMError):
    pass


@dataclass
class ToolDef:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class LLMResult:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: LLMUsage
    model: str
    provider: str
    latency_ms: int
    assistant_message: dict[str, Any] = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        return cost_usd(self.model, self.usage)

    def record(self, purpose: str, ok: bool = True, error: str | None = None) -> dict[str, Any]:
        return {"purpose": purpose, "provider": self.provider, "model": self.model, "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens, "cache_read_tokens": self.usage.cache_read_tokens,
                "cache_write_tokens": self.usage.cache_write_tokens, "cost_usd": round(self.cost_usd, 6),
                "latency_ms": self.latency_ms, "ok": ok, "error": error}


class LLMProvider(Protocol):
    name: str

    async def complete(self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[ToolDef] | None = None,
                       json_schema: dict[str, Any] | None = None, max_tokens: int = 8000, effort: str | None = None) -> LLMResult: ...

    def user(self, text: str) -> dict[str, Any]: ...

    def tool_results(self, results: list[tuple[str, str, bool]]) -> list[dict[str, Any]]: ...


# ============================================================================ Anthropic
class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str | None = None, timeout: float = 120.0, fallbacks: bool = True) -> None:
        import anthropic

        self.anthropic = anthropic
        self.client = anthropic.AsyncAnthropic(api_key=api_key or None, timeout=timeout, max_retries=2)
        self.fallbacks = fallbacks

    def user(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results(self, results: list[tuple[str, str, bool]]) -> list[dict[str, Any]]:
        # all results of one assistant turn go back in a single user message
        return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "content": content, "is_error": err}
                                             for cid, content, err in results]}]

    async def complete(self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[ToolDef] | None = None,
                       json_schema: dict[str, Any] | None = None, max_tokens: int = 8000, effort: str | None = None) -> LLMResult:
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            # stable system prompt first so it is cached across rounds
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
        }
        output_config: dict[str, Any] = {}
        if effort:
            output_config["effort"] = effort
        if json_schema:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
        if output_config:
            kwargs["output_config"] = output_config
        if tools:
            kwargs["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters, "strict": True} for t in tools]
        started = time.perf_counter()
        try:
            if self.fallbacks and model in FALLBACK_MODELS:
                response = await self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
            else:
                response = await self.client.messages.create(**kwargs)
        except self.anthropic.APIStatusError as exc:
            raise LLMError(f"anthropic API error {exc.status_code}: {str(exc)[:300]}") from exc
        except self.anthropic.APIConnectionError as exc:
            raise LLMError(f"anthropic connection error: {exc}") from exc
        latency = int((time.perf_counter() - started) * 1000)
        if response.stop_reason == "refusal":
            raise LLMRefusal(f"model declined ({getattr(response, 'stop_details', None)})")
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [ToolCall(id=b.id, name=b.name, arguments=dict(b.input)) for b in response.content if b.type == "tool_use"]
        u = response.usage
        usage = LLMUsage(u.input_tokens or 0, u.output_tokens or 0, u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0)
        return LLMResult(text=text, tool_calls=calls, stop_reason=response.stop_reason or "", usage=usage, model=response.model or model,
                         provider=self.name, latency_ms=latency,
                         assistant_message={"role": "assistant", "content": response.content})


# ============================================================================ OpenAI-compatible
class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(self, base_url: str | None, api_key: str | None, timeout: float = 120.0, azure: dict | None = None,
                 reasoning_effort: str = "") -> None:
        import openai

        self.openai = openai
        # Sent only when set. "none" turns thinking off on local reasoning models served by Ollama (Qwen 3.5): with thinking
        # on, a 4B model on a laptop GPU reasons for thousands of tokens and runs out before it answers.
        self.reasoning_effort = reasoning_effort
        if azure:
            self.name = "azure_openai"
            self.client = openai.AsyncAzureOpenAI(azure_endpoint=azure["endpoint"], api_key=api_key, api_version=azure["api_version"],
                                                  timeout=timeout, max_retries=2)
        else:
            self.client = openai.AsyncOpenAI(base_url=base_url or None, api_key=api_key or "not-needed", timeout=timeout, max_retries=2)

    def user(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results(self, results: list[tuple[str, str, bool]]) -> list[dict[str, Any]]:
        return [{"role": "tool", "tool_call_id": cid, "content": ("ERROR: " if err else "") + content} for cid, content, err in results]

    async def complete(self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[ToolDef] | None = None,
                       json_schema: dict[str, Any] | None = None, max_tokens: int = 8000, effort: str | None = None) -> LLMResult:
        kwargs: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "system", "content": system}, *messages]}
        if tools:
            kwargs["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
                               for t in tools]
        if json_schema:
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "schema": json_schema, "strict": True}}
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
        started = time.perf_counter()
        try:
            response = await self.client.chat.completions.create(**kwargs)
        except self.openai.BadRequestError:
            if not json_schema:
                raise
            kwargs["response_format"] = {"type": "json_object"}
            response = await self.client.chat.completions.create(**kwargs)
        except (self.openai.APIStatusError, self.openai.APIConnectionError) as exc:
            raise LLMError(f"{self.name} error: {str(exc)[:300]}") from exc
        latency = int((time.perf_counter() - started) * 1000)
        choice = response.choices[0]
        message = choice.message
        calls = []
        for tc in message.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": tc.function.arguments}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))
        u = response.usage
        usage = LLMUsage(getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0)
        assistant: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
        if message.tool_calls:
            assistant["tool_calls"] = [tc.model_dump() for tc in message.tool_calls]
        return LLMResult(text=message.content or "", tool_calls=calls, stop_reason=choice.finish_reason or "", usage=usage,
                         model=response.model or model, provider=self.name, latency_ms=latency, assistant_message=assistant)


# ============================================================================ fake (tests)
class FakeProvider:
    """Replays scripted outputs. Each script item is a dict, a JSON string, or a callable(messages) -> either."""

    name = "fake"

    def __init__(self, script: list[Any] | Callable[[list[dict[str, Any]]], Any]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []

    def user(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results(self, results: list[tuple[str, str, bool]]) -> list[dict[str, Any]]:
        return [{"role": "tool", "tool_call_id": cid, "content": content} for cid, content, _ in results]

    async def complete(self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[ToolDef] | None = None,
                       json_schema: dict[str, Any] | None = None, max_tokens: int = 8000, effort: str | None = None) -> LLMResult:
        self.calls.append({"model": model, "system": system, "messages": list(messages), "tools": tools, "json_schema": json_schema})
        if callable(self.script):
            item = self.script(messages)
        else:
            if not self.script:
                raise LLMError("fake provider script exhausted")
            item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        tool_calls: list[ToolCall] = []
        if isinstance(item, dict) and "tool_calls" in item:
            tool_calls = [ToolCall(**tc) for tc in item["tool_calls"]]
            text = item.get("text", "")
        else:
            text = item if isinstance(item, str) else json.dumps(item)
        return LLMResult(text=text, tool_calls=tool_calls, stop_reason="tool_use" if tool_calls else "end_turn",
                         usage=LLMUsage(1000, 200), model=model, provider=self.name, latency_ms=1,
                         assistant_message={"role": "assistant", "content": text, "tool_calls": [tc.__dict__ for tc in tool_calls]})


def build_provider(settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        import os

        if not (settings.anthropic_api_key or os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_PROFILE")):
            raise LLMError("no Anthropic credentials configured (set ANTHROPIC_API_KEY)")
        return AnthropicProvider(settings.anthropic_api_key or None, settings.llm_timeout_seconds, settings.llm_fallbacks)
    if settings.llm_provider == "openai_compat":
        return OpenAICompatProvider(settings.openai_base_url, settings.openai_api_key, settings.llm_timeout_seconds,
                                    reasoning_effort=settings.openai_reasoning_effort)
    if settings.llm_provider == "azure_openai":
        return OpenAICompatProvider(None, settings.openai_api_key, settings.llm_timeout_seconds,
                                    azure={"endpoint": settings.azure_openai_endpoint, "api_version": settings.azure_openai_api_version})
    raise LLMError(f"unknown LLM provider {settings.llm_provider!r}")
