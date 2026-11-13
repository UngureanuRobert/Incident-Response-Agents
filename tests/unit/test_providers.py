"""OpenAI-compatible provider request shape (no network)."""

from __future__ import annotations

from types import SimpleNamespace

from incident_agents.llm.providers import OpenAICompatProvider


class _Completions:
    def __init__(self) -> None:
        self.kwargs: dict = {}

    async def create(self, **kwargs):
        self.kwargs = kwargs
        message = SimpleNamespace(content='{"ok": true}', tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=3), model="incident-agents-qwen35-4b")


def _provider(**kw) -> tuple[OpenAICompatProvider, _Completions]:
    provider = OpenAICompatProvider("http://localhost:11434/v1", "not-needed", **kw)
    completions = _Completions()
    provider.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return provider, completions


async def test_reasoning_effort_is_sent_only_when_configured():
    provider, completions = _provider(reasoning_effort="none")
    result = await provider.complete(model="incident-agents-qwen35-4b", system="s", messages=[provider.user("u")], json_schema={"type": "object"})
    assert completions.kwargs["reasoning_effort"] == "none"
    assert completions.kwargs["response_format"]["type"] == "json_schema"
    assert result.text == '{"ok": true}'

    provider, completions = _provider()
    await provider.complete(model="gpt", system="s", messages=[provider.user("u")])
    assert "reasoning_effort" not in completions.kwargs
