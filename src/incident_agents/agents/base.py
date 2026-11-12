"""Specialist agent contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ..domain.models import Evidence, IncidentState, TaskSpec
from ..domain.taxonomy import SOURCE_OF_AGENT
from ..tools.base import ToolContext


@dataclass
class AgentReport:
    evidence: list[Evidence] = field(default_factory=list)
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    suggestions: list[TaskSpec] = field(default_factory=list)


class Agent:
    name: str = "agent"

    async def run(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        handler = getattr(self, f"focus_{spec.focus}", None)
        if handler is None:
            raise ValueError(f"{self.name} has no focus {spec.focus!r}")
        report: AgentReport = await handler(spec, ctx, incident)
        for evidence in report.evidence:
            evidence.task_id = ctx.task_id
            if not evidence.query and ctx.calls:
                last = ctx.calls[-1]
                evidence.query = {"tool": last.tool, "operation": last.operation, "params": last.params, "tool_call_id": last.id}
        return report

    def evidence(self, ctx: ToolContext, signal: str, service: str | None, summary: str, *, strength: float = 0.7,
                 polarity: str = "anomaly", value: float | None = None, baseline: float | None = None,
                 unit: str | None = None, **attributes: Any) -> Evidence:
        query = {}
        if ctx.calls:
            last = ctx.calls[-1]
            query = {"tool": last.tool, "operation": last.operation, "params": last.params, "tool_call_id": last.id}
        return Evidence(
            source=SOURCE_OF_AGENT.get(self.name, "metrics"), agent=self.name, task_id=ctx.task_id, signal=signal,
            service=service, summary=summary, polarity=polarity, strength=max(0.0, min(1.0, strength)),
            value=None if value is None else round(float(value), 6), baseline=None if baseline is None else round(float(baseline), 6),
            unit=unit, observed_at=ctx.now, attributes=attributes, query=query,
        )


def fmt_pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def fmt_s(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"{v * 1000:.0f} ms" if v < 1 else f"{v:.2f} s"


def minutes_between(a, b) -> float:
    return (a - b) / timedelta(minutes=1)
