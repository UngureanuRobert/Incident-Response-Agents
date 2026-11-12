"""Telemetry sources: thin live clients behind small protocols.

The protocols are what replay datasets implement too, so every analysis above this layer is
identical in live and replay mode.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from .catalog import METRICS, normalize_labels

Series = dict[tuple[str, ...], list[tuple[float, float]]]


class SourceUnavailable(RuntimeError):
    """Transient failure talking to a telemetry backend (retryable)."""


class SourceRejected(RuntimeError):
    """The backend rejected the request (not retryable)."""


def ts(dt: datetime) -> float:
    return dt.timestamp()


def from_ts(value: float) -> datetime:
    return datetime.fromtimestamp(value, UTC)


# ============================================================================ data shapes
@dataclass
class LogLine:
    ts: datetime
    service: str
    level: str
    raw: str
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        return str(self.fields.get("msg") or self.raw)


@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_id: str | None
    service: str
    name: str
    kind: str
    start_ns: int
    duration_ms: float
    error: bool
    status_message: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class TraceSummary:
    trace_id: str
    root_service: str
    root_name: str
    start: datetime
    duration_ms: float


# ============================================================================ protocols
class MetricsSource(Protocol):
    async def range(self, metric_id: str, start: datetime, end: datetime, step: int = 15) -> Series: ...


class LogsSource(Protocol):
    async def fetch(self, start: datetime, end: datetime, service: str | None = None, levels: list[str] | None = None,
                    contains: str | None = None, limit: int = 2000) -> list[LogLine]: ...

    async def counts(self, start: datetime, end: datetime, step: int = 15) -> dict[tuple[str, str], list[tuple[float, float]]]: ...


class TracesSource(Protocol):
    async def search(self, start: datetime, end: datetime, service: str | None = None, errors_only: bool = False,
                     min_duration_ms: int | None = None, limit: int = 20) -> list[TraceSummary]: ...

    async def get(self, trace_id: str) -> list[Span]: ...


class LabSource(Protocol):
    async def workloads(self) -> list[dict[str, Any]]: ...
    async def workload(self, name: str) -> dict[str, Any]: ...
    async def events(self, since: datetime, until: datetime | None = None, workload: str | None = None) -> list[dict[str, Any]]: ...
    async def changes(self, since: datetime, until: datetime | None = None) -> list[dict[str, Any]]: ...
    async def history(self, workload: str) -> list[dict[str, Any]]: ...
    async def secrets(self) -> list[dict[str, Any]]: ...
    async def dry_run_rollback(self, workload: str, to_revision: int | None = None) -> dict[str, Any]: ...
    async def dry_run_terminate(self, pid: int) -> dict[str, Any]: ...


class DatabaseSource(Protocol):
    async def query(self, name: str) -> list[dict[str, Any]]: ...


# ============================================================================ live implementations
class _Http:
    def __init__(self, base_url: str, headers: dict[str, str] | None = None, timeout: float = 15.0) -> None:
        self.client = httpx.AsyncClient(base_url=base_url, headers=headers or {}, timeout=httpx.Timeout(timeout, connect=3.0))

    async def get(self, path: str, **params: Any) -> Any:
        try:
            response = await self.client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{self.client.base_url}{path}: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise SourceUnavailable(f"{path}: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise SourceRejected(f"{path}: HTTP {response.status_code}: {response.text[:300]}")
        return response.json()

    async def close(self) -> None:
        await self.client.aclose()


class PrometheusSource:
    def __init__(self, url: str) -> None:
        self.http = _Http(url)

    async def range(self, metric_id: str, start: datetime, end: datetime, step: int = 15) -> Series:
        definition = METRICS[metric_id]
        data = await self.http.get("/api/v1/query_range", query=definition.promql, start=ts(start), end=ts(end), step=step)
        out: Series = {}
        for item in data.get("data", {}).get("result", []):
            key = normalize_labels(metric_id, item["metric"])
            points = [(float(t), float(v)) for t, v in item["values"] if v not in ("NaN", "+Inf", "-Inf")]
            if points:
                out[key] = points
        return out


class LokiSource:
    def __init__(self, url: str, env: str = "lab") -> None:
        self.http = _Http(url, timeout=30.0)
        self.env = env

    def _selector(self, service: str | None, levels: list[str] | None) -> str:
        parts = [f'env="{self.env}"']
        if service:
            parts.append(f'service="{_escape(service)}"')
        if levels:
            parts.append(f'level=~"{"|".join(_escape(lv) for lv in levels)}"')
        return "{" + ",".join(parts) + "}"

    async def fetch(self, start: datetime, end: datetime, service: str | None = None, levels: list[str] | None = None,
                    contains: str | None = None, limit: int = 2000) -> list[LogLine]:
        query = self._selector(service, levels)
        if contains:
            query += f' |= "{_escape(contains)}"'
        data = await self.http.get("/loki/api/v1/query_range", query=query, start=int(ts(start) * 1e9), end=int(ts(end) * 1e9),
                                   limit=min(limit, 5000), direction="backward")
        lines: list[LogLine] = []
        for stream in data.get("data", {}).get("result", []):
            labels = stream["stream"]
            for ns, raw in stream["values"]:
                lines.append(parse_log_line(int(ns), labels.get("service", ""), labels.get("level", ""), raw))
        lines.sort(key=lambda line: line.ts)
        return lines

    async def counts(self, start: datetime, end: datetime, step: int = 15) -> dict[tuple[str, str], list[tuple[float, float]]]:
        query = f'sum by (service, level) (count_over_time({{env="{self.env}"}}[{step}s]))'
        data = await self.http.get("/loki/api/v1/query_range", query=query, start=int(ts(start) * 1e9), end=int(ts(end) * 1e9), step=step)
        out: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for item in data.get("data", {}).get("result", []):
            key = (item["metric"].get("service", ""), item["metric"].get("level", ""))
            out[key] = [(float(t), float(v)) for t, v in item["values"]]
        return out


def parse_log_line(ns: int, service: str, level: str, raw: str) -> LogLine:
    fields: dict[str, Any] = {}
    if raw.startswith("{"):
        try:
            fields = json.loads(raw)
        except json.JSONDecodeError:
            fields = {}
    return LogLine(ts=from_ts(ns / 1e9), service=service, level=(level or fields.get("level") or "info").lower(), raw=raw, fields=fields)


class TempoSource:
    def __init__(self, url: str) -> None:
        self.http = _Http(url, timeout=30.0)

    async def search(self, start: datetime, end: datetime, service: str | None = None, errors_only: bool = False,
                     min_duration_ms: int | None = None, limit: int = 20) -> list[TraceSummary]:
        conditions = ['resource.deployment.environment = "lab"']
        if service:
            conditions.append(f'resource.service.name = "{_escape(service)}"')
        if errors_only:
            conditions.append("status = error")
        if min_duration_ms:
            conditions.append(f"duration > {int(min_duration_ms)}ms")
        query = "{ " + " && ".join(conditions) + " }"
        data = await self.http.get("/api/search", q=query, start=int(ts(start)), end=int(ts(end)) + 1, limit=limit, spss=3)
        out = []
        for item in data.get("traces", []) or []:
            out.append(TraceSummary(
                trace_id=item["traceID"], root_service=item.get("rootServiceName", ""), root_name=item.get("rootTraceName", ""),
                start=from_ts(int(item.get("startTimeUnixNano", 0)) / 1e9), duration_ms=float(item.get("durationMs", 0) or 0),
            ))
        return out

    async def get(self, trace_id: str) -> list[Span]:
        data = await self.http.get(f"/api/traces/{trace_id}")
        return parse_otlp_trace(data)


def _id_hex(value: str | None) -> str | None:
    if not value:
        return None
    if all(c in "0123456789abcdefABCDEF" for c in value) and len(value) in (16, 32):
        return value.lower()
    try:
        return base64.b64decode(value).hex()
    except (ValueError, TypeError):
        return value


def _attr_value(value: dict[str, Any]) -> Any:
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value:
            return value[key]
    return None


def parse_otlp_trace(data: dict[str, Any]) -> list[Span]:
    spans: list[Span] = []
    batches = data.get("batches") or data.get("resourceSpans") or []
    for batch in batches:
        resource = {a["key"]: _attr_value(a["value"]) for a in (batch.get("resource") or {}).get("attributes", [])}
        service = str(resource.get("service.name", "unknown"))
        for scope in batch.get("scopeSpans") or batch.get("instrumentationLibrarySpans") or []:
            for s in scope.get("spans", []):
                start = int(s.get("startTimeUnixNano", 0))
                end = int(s.get("endTimeUnixNano", start))
                status = s.get("status") or {}
                code = status.get("code")
                spans.append(Span(
                    trace_id=_id_hex(s.get("traceId")) or "", span_id=_id_hex(s.get("spanId")) or "",
                    parent_id=_id_hex(s.get("parentSpanId")), service=service, name=s.get("name", ""),
                    kind=str(s.get("kind", "")).replace("SPAN_KIND_", "").lower(), start_ns=start,
                    duration_ms=(end - start) / 1e6, error=code in ("STATUS_CODE_ERROR", 2),
                    status_message=status.get("message", ""),
                    attributes={a["key"]: _attr_value(a["value"]) for a in s.get("attributes", [])},
                ))
    return spans


class LabHttpSource:
    """Runtime state, rollout history, change log and secret metadata from the lab platform (read token)."""

    def __init__(self, url: str, read_token: str) -> None:
        self.http = _Http(url, headers={"Authorization": f"Bearer {read_token}"}, timeout=20.0)

    async def workloads(self) -> list[dict[str, Any]]:
        return (await self.http.get("/v1/workloads"))["workloads"]

    async def workload(self, name: str) -> dict[str, Any]:
        return await self.http.get(f"/v1/workloads/{name}")

    async def events(self, since: datetime, until: datetime | None = None, workload: str | None = None) -> list[dict[str, Any]]:
        return (await self.http.get("/v1/events", since=ts(since), until=ts(until) if until else None, workload=workload))["events"]

    async def changes(self, since: datetime, until: datetime | None = None) -> list[dict[str, Any]]:
        return (await self.http.get("/v1/changes", since=ts(since), until=ts(until) if until else None))["changes"]

    async def history(self, workload: str) -> list[dict[str, Any]]:
        return (await self.http.get(f"/v1/deployments/{workload}/history"))["revisions"]

    async def secrets(self) -> list[dict[str, Any]]:
        return (await self.http.get("/v1/secrets"))["secrets"]

    async def dry_run_rollback(self, workload: str, to_revision: int | None = None) -> dict[str, Any]:
        return await self.http.get(f"/v1/dry-run/rollback/{workload}", to_revision=to_revision)

    async def dry_run_terminate(self, pid: int) -> dict[str, Any]:
        return await self.http.get(f"/v1/dry-run/terminate-session/{pid}")


DB_QUERIES: dict[str, str] = {
    "connections_by_app": """
        SELECT coalesce(application_name, '') AS application_name, usename, coalesce(state, 'unknown') AS state, count(*) AS connections,
               round(max(extract(epoch FROM now() - state_change))::numeric, 1) AS max_state_age_s,
               round(max(extract(epoch FROM now() - xact_start))::numeric, 1) AS max_xact_age_s
        FROM pg_stat_activity WHERE datname = 'shop' AND backend_type = 'client backend' AND pid <> pg_backend_pid()
        GROUP BY 1, 2, 3 ORDER BY connections DESC""",
    "blocking_locks": """
        SELECT blocked.pid AS blocked_pid, blocked.application_name AS blocked_app, left(blocked.query, 200) AS blocked_query,
               round(extract(epoch FROM now() - blocked.query_start)::numeric, 1) AS blocked_wait_s,
               blocking.pid AS blocker_pid, blocking.application_name AS blocker_app, blocking.usename AS blocker_user,
               blocking.state AS blocker_state, left(blocking.query, 300) AS blocker_query,
               round(extract(epoch FROM now() - blocking.xact_start)::numeric, 1) AS blocker_xact_age_s
        FROM pg_stat_activity blocked
        JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS bp(pid) ON true
        JOIN pg_stat_activity blocking ON blocking.pid = bp.pid
        WHERE blocked.datname = 'shop'""",
    "long_transactions": """
        SELECT pid, application_name, usename, state, round(extract(epoch FROM now() - xact_start)::numeric, 1) AS xact_age_s,
               left(query, 300) AS query
        FROM pg_stat_activity
        WHERE datname = 'shop' AND xact_start IS NOT NULL AND now() - xact_start > interval '20 seconds' AND pid <> pg_backend_pid()
        ORDER BY xact_start""",
    "active_queries": """
        SELECT pid, application_name, round(extract(epoch FROM now() - query_start)::numeric, 2) AS running_s,
               wait_event_type, wait_event, left(query, 300) AS query
        FROM pg_stat_activity
        WHERE datname = 'shop' AND state = 'active' AND now() - query_start > interval '200 milliseconds' AND pid <> pg_backend_pid()
        ORDER BY query_start""",
    "top_statements": """
        SELECT s.queryid::text AS queryid, left(s.query, 300) AS query, s.calls, round(s.mean_exec_time::numeric, 2) AS mean_ms,
               round(s.total_exec_time::numeric, 1) AS total_ms, s.rows, extract(epoch FROM clock_timestamp())::float8 AS sampled_at
        FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
        WHERE d.datname = 'shop' AND s.calls > 0 AND s.query NOT ILIKE '%pg_stat%'
          AND s.userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
        ORDER BY s.total_exec_time DESC LIMIT 15""",
    "table_stats": """
        SELECT s.relname, s.seq_scan, s.seq_tup_read, coalesce(s.idx_scan, 0) AS idx_scan, s.n_live_tup,
               greatest(c.reltuples, 0)::bigint AS reltuples, extract(epoch FROM clock_timestamp())::float8 AS sampled_at
        FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid ORDER BY s.relname""",
    "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY tablename, indexname",
    "migrations": "SELECT id, name, applied_at, applied_by FROM schema_migrations ORDER BY id DESC LIMIT 10",
    "settings": """
        SELECT (SELECT setting::int FROM pg_settings WHERE name = 'max_connections') AS max_connections,
               (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS connections""",
}


class PostgresDiagSource:
    """Read-only, allowlisted diagnostics with the pg_monitor role and a short statement timeout."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    async def query(self, name: str) -> list[dict[str, Any]]:
        if name not in DB_QUERIES:
            raise SourceRejected(f"query {name!r} is not allowlisted")
        import psycopg
        from psycopg.rows import dict_row

        try:
            async with await psycopg.AsyncConnection.connect(
                self.dsn, autocommit=True, connect_timeout=4, row_factory=dict_row,
                options="-c statement_timeout=4000 -c default_transaction_read_only=on", application_name="incident-agents-db-agent",
            ) as conn:
                rows = await (await conn.execute(DB_QUERIES[name])).fetchall()
        except psycopg.OperationalError as exc:
            raise SourceUnavailable(f"shop-db diagnostics: {exc}") from exc
        return [{k: (float(v) if hasattr(v, "is_finite") else v) for k, v in row.items()} for row in rows]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


async def gather_dict(**coros: Any) -> dict[str, Any]:
    keys = list(coros)
    values = await asyncio.gather(*coros.values())
    return dict(zip(keys, values, strict=True))
