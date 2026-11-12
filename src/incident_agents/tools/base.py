"""Tool-call contract: every operation an agent performs goes through ToolContext.call().

The contract enforces: permission (read-only for agents), per-incident tool-call budget, timeout,
bounded retries with backoff for transient backend failures, output summarisation, secret
redaction, write-through audit and OpenTelemetry spans.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar

from opentelemetry import trace

from ..domain.models import utcnow
from ..observability.metrics import TOOL_CALLS, TOOL_DURATION
from .sources import DatabaseSource, LabSource, LogsSource, MetricsSource, SourceRejected, SourceUnavailable, TracesSource

T = TypeVar("T")
tracer = trace.get_tracer("incident_agents.tools")

_SECRET_PATTERNS = [
    re.compile(r"(password|passwd|pwd|secret|token|api[_-]?key)(\s*[=:]\s*)([^\s,;&\"']+)", re.I),
    re.compile(r"(Bearer\s+)([A-Za-z0-9._\-]{12,})"),
    re.compile(r"(postgres(?:ql)?://[^:/\s]+:)([^@\s]+)(@)"),
]


def redact(text: str) -> str:
    out = _SECRET_PATTERNS[0].sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    out = _SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}<redacted>", out)
    return _SECRET_PATTERNS[2].sub(lambda m: f"{m.group(1)}<redacted>{m.group(3)}", out)


class ToolError(RuntimeError):
    transient = False


class ToolBudgetExceeded(ToolError):
    pass


class ToolPermissionDenied(ToolError):
    pass


class ToolTransientError(ToolError):
    transient = True


class Clock(Protocol):
    def now(self) -> datetime: ...
    async def sleep(self, seconds: float) -> None: ...


class RealClock:
    def now(self) -> datetime:
        return utcnow()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@dataclass
class Telemetry:
    metrics: MetricsSource
    logs: LogsSource
    traces: TracesSource
    lab: LabSource
    database: DatabaseSource
    clock: Clock = field(default_factory=RealClock)


@dataclass
class ToolCallRecord:
    id: str
    tool: str
    operation: str
    params: dict[str, Any]
    permission: str
    status: str = "ok"
    duration_ms: int = 0
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    started_at: datetime = field(default_factory=utcnow)


AuditSink = Callable[[ToolCallRecord], Awaitable[None]]


@dataclass
class ToolContext:
    incident_id: str
    task_id: str | None
    agent: str
    telemetry: Telemetry
    onset: datetime
    baseline_minutes: int = 3
    budget_remaining: int = 80
    audit: AuditSink | None = None
    calls: list[ToolCallRecord] = field(default_factory=list)
    allowed_permissions: frozenset[str] = frozenset({"read"})
    default_timeout: float = 20.0

    @property
    def now(self) -> datetime:
        return self.telemetry.clock.now()

    def baseline_window(self) -> tuple[datetime, datetime]:
        end = self.onset - timedelta(seconds=30)
        return end - timedelta(minutes=self.baseline_minutes), end

    def current_window(self, min_minutes: float = 2.0) -> tuple[datetime, datetime]:
        now = self.now
        start = min(self.onset, now - timedelta(minutes=min_minutes))
        return start, now

    async def call(self, tool: str, operation: str, params: dict[str, Any], fn: Callable[[], Awaitable[T]],
                   summarize: Callable[[T], dict[str, Any]] | None = None, permission: str = "read",
                   timeout: float | None = None, retries: int = 2) -> T:
        if permission not in self.allowed_permissions:
            raise ToolPermissionDenied(f"{self.agent} is not allowed to use {permission} operations ({tool}.{operation})")
        if len(self.calls) >= self.budget_remaining:
            raise ToolBudgetExceeded(f"tool-call budget exhausted ({self.budget_remaining} calls)")
        record = ToolCallRecord(id=f"tc-{secrets.token_hex(6)}", tool=tool, operation=operation,
                                params=_jsonable(params), permission=permission)
        self.calls.append(record)
        started = time.perf_counter()
        attempt = 0
        with tracer.start_as_current_span(f"tool {tool}.{operation}") as span:
            span.set_attributes({"incident_agents.incident_id": self.incident_id, "incident_agents.agent": self.agent, "incident_agents.tool": tool,
                                 "incident_agents.operation": operation})
            while True:
                attempt += 1
                try:
                    result = await asyncio.wait_for(fn(), timeout=timeout or self.default_timeout)
                    record.summary = _jsonable(summarize(result)) if summarize else {}
                    break
                except SourceRejected as exc:
                    record.status, record.error = "rejected", redact(str(exc))[:500]
                    span.set_attribute("error", True)
                    await self._finish(record, started)
                    raise ToolError(record.error) from exc
                except (SourceUnavailable, TimeoutError, OSError) as exc:
                    if attempt > retries:
                        record.status, record.error = "unavailable", redact(f"{type(exc).__name__}: {exc}")[:500]
                        span.set_attribute("error", True)
                        await self._finish(record, started)
                        raise ToolTransientError(record.error) from exc
                    await asyncio.sleep(min(0.5 * 2 ** (attempt - 1), 4.0))
                except Exception as exc:
                    record.status, record.error = "error", redact(f"{type(exc).__name__}: {exc}")[:500]
                    span.set_attribute("error", True)
                    await self._finish(record, started)
                    raise ToolError(record.error) from exc
        await self._finish(record, started)
        return result

    async def _finish(self, record: ToolCallRecord, started: float) -> None:
        record.duration_ms = int((time.perf_counter() - started) * 1000)
        TOOL_CALLS.labels(tool=record.tool, operation=record.operation, status=record.status).inc()
        TOOL_DURATION.labels(tool=record.tool, operation=record.operation).observe(record.duration_ms / 1000)
        if self.audit:
            try:
                await self.audit(record)
            except Exception:  # noqa: BLE001 - auditing must never break the investigation
                pass


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return redact(value)[:2000]
    if isinstance(value, float | int | bool) or value is None:
        return value
    return redact(str(value))[:2000]
