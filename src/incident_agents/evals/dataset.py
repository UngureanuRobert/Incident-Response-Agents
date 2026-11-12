"""Record & replay of incident telemetry.

The recorder captures, during a live benchmark run, everything the agents' tools can ask for:
every allowlisted metric (all label sets), warning+ logs and gateway access logs, log volume
series, error/slow trace samples, runtime/secret/DB snapshots every few seconds and the change
log. Replay sources implement the same protocols as the live clients over that dataset, with a
deterministic virtual clock, so investigations can be re-run in CI without the lab or Docker.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gzip
import itertools
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..agents.base import Agent, AgentReport
from ..domain.models import IncidentState, TaskSpec
from ..tools.base import Telemetry
from ..tools.catalog import METRICS
from ..tools.sources import DB_QUERIES, LogLine, Span, TraceSummary, from_ts, parse_log_line, ts

log = logging.getLogger("incident_agents.evals.dataset")

DATASETS = Path("evals/datasets")
LOG_LEVELS = ["error", "warning", "critical", "fatal", "panic"]
DEPLOYABLE = ["gateway", "auth", "catalog", "checkout", "payment"]
SNAPSHOT_INTERVAL = 5.0
ROUND_SECONDS = 2.0  # pace of investigation rounds when a dataset does not record the live pace

REPLAY_ROUND: contextvars.ContextVar[int] = contextvars.ContextVar("replay_round", default=1)
REPLAY_OFFSET: contextvars.ContextVar[float] = contextvars.ContextVar("replay_offset", default=0.0)


def _key(t: tuple) -> str:
    return "␟".join(t)


def _unkey(s: str) -> tuple[str, ...]:
    return tuple(s.split("␟"))


# ============================================================================ recorder
class Recorder:
    def __init__(self, telemetry: Telemetry, case_id: str, window_start: datetime) -> None:
        self.t = telemetry
        self.case_id = case_id
        self.window_start = window_start
        self.snapshots: dict[str, list[tuple[float, Any]]] = {"workloads": [], "secrets": [], **{f"db:{q}": [] for q in DB_QUERIES}}
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        while True:
            now = ts(self.t.clock.now())
            jobs = {"workloads": self.t.lab.workloads(), "secrets": self.t.lab.secrets(),
                    **{f"db:{q}": self.t.database.query(q) for q in DB_QUERIES}}
            results = await asyncio.gather(*jobs.values(), return_exceptions=True)
            for name, result in zip(jobs, results, strict=True):
                if not isinstance(result, BaseException):
                    self.snapshots[name].append((now, result))
            await asyncio.sleep(SNAPSHOT_INTERVAL)

    async def finish(self, end: datetime, incident: IncidentState | None, extra: dict[str, Any]) -> Path:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        start = self.window_start
        dataset: dict[str, Any] = {"meta": {"case_id": self.case_id, "window_start": ts(start), "window_end": ts(end), **extra}}
        if incident:
            dataset["meta"]["round_seconds"] = live_round_seconds(incident)
        metrics = {}
        for metric_id in METRICS:
            try:
                series = await self.t.metrics.range(metric_id, start, end, 15)
                metrics[metric_id] = {_key(k): v for k, v in series.items()}
            except Exception as exc:  # noqa: BLE001
                log.warning("metric %s not recorded: %s", metric_id, exc)
        dataset["metrics"] = metrics
        lines: list[dict[str, Any]] = []
        cursor = start
        while cursor < end:
            chunk_end = min(cursor + timedelta(seconds=60), end)
            for levels, contains, service in ((LOG_LEVELS, None, None), (None, "request completed", "gateway")):
                with contextlib.suppress(Exception):
                    for line in await self.t.logs.fetch(cursor, chunk_end, service, levels, contains, 5000):
                        lines.append({"ts": ts(line.ts), "service": line.service, "level": line.level, "raw": line.raw})
            cursor = chunk_end
        unique = {(row["ts"], row["service"], row["raw"]): row for row in lines}
        dataset["logs"] = sorted(unique.values(), key=lambda r: r["ts"])
        counts = await self.t.logs.counts(start, end, 15)
        dataset["log_counts"] = {_key(k): v for k, v in counts.items()}
        summaries: dict[str, TraceSummary] = {}
        searches = [dict(errors_only=True, limit=60), dict(errors_only=False, min_duration_ms=500, limit=40)]
        searches += [dict(service=s, errors_only=False, limit=8) for s in DEPLOYABLE]
        incident_start = (incident.start_time if incident else start + timedelta(minutes=5)) - timedelta(minutes=1)
        for params in searches:
            with contextlib.suppress(Exception):
                for s in await self.t.traces.search(incident_start, end, **params):
                    summaries[s.trace_id] = s
        traces = {}
        for trace_id in list(summaries)[:120]:
            with contextlib.suppress(Exception):
                traces[trace_id] = [span.__dict__ for span in await self.t.traces.get(trace_id)]
        dataset["traces"] = {"summaries": [{"trace_id": s.trace_id, "root_service": s.root_service, "root_name": s.root_name,
                                            "start": ts(s.start), "duration_ms": s.duration_ms} for s in summaries.values() if s.trace_id in traces],
                             "spans": traces}
        dataset["lab"] = {
            "events": await self.t.lab.events(start - timedelta(minutes=10), end),
            "changes": await self.t.lab.changes(start - timedelta(minutes=45), end),
            "history": {w: await self.t.lab.history(w) for w in DEPLOYABLE},
        }
        dataset["snapshots"] = self.snapshots
        return await asyncio.to_thread(write_dataset, self.case_id, dataset)


def live_round_seconds(incident: IncidentState) -> float:
    """Median wall time between the starts of consecutive investigation rounds, excluding scheduled waits.

    Replays space rounds the same way, so a replayed check looks at the telemetry the live check saw."""
    starts: dict[int, float] = {}
    delays: dict[int, float] = {}
    # only the investigation before the first remediation phase: a round after a failed verification is not paced
    phases = [ts(t.started_at or t.created_at) for t in incident.tasks.values() if t.round >= 100]
    cutoff = min(phases, default=float("inf"))
    for t in incident.tasks.values():
        if t.round >= 100 or ts(t.started_at or t.created_at) >= cutoff:
            continue
        started = t.started_at or t.created_at
        starts[t.round] = min(starts.get(t.round, ts(started)), ts(started))
        delays[t.round] = max(delays.get(t.round, 0.0), t.delay_s)
    rounds = sorted(starts)
    steps = sorted(max(0.0, starts[b] - starts[a] - delays.get(b, 0.0)) for a, b in itertools.pairwise(rounds))
    return round(steps[len(steps) // 2], 2) if steps else ROUND_SECONDS


def write_dataset(case_id: str, dataset: dict[str, Any]) -> Path:
    DATASETS.mkdir(parents=True, exist_ok=True)
    path = DATASETS / f"{case_id}.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(dataset, fh, default=str, separators=(",", ":"))
    return path


# ============================================================================ replay
class ReplayClock:
    """now = incident creation time + the live pace per investigation round + re-observation waits + simulated sleeps."""

    def __init__(self, base: datetime, round_seconds: float = ROUND_SECONDS) -> None:
        self.base = base
        self.round_seconds = round_seconds

    def now(self) -> datetime:
        return self.base + timedelta(seconds=(REPLAY_ROUND.get() - 1) * self.round_seconds + REPLAY_OFFSET.get())

    async def sleep(self, seconds: float) -> None:
        REPLAY_OFFSET.set(REPLAY_OFFSET.get() + seconds)
        await asyncio.sleep(0)


def _nearest(snaps: list, at: float) -> Any:
    if not snaps:
        return None
    before = [s for s in snaps if s[0] <= at]
    return (before[-1] if before else snaps[0])[1]


class _Metrics:
    def __init__(self, data: dict) -> None:
        self.data = data

    async def range(self, metric_id: str, start: datetime, end: datetime, step: int = 15):
        s, e = ts(start), ts(end)
        out = {}
        for key, points in self.data.get(metric_id, {}).items():
            pts = [(t, v) for t, v in points if s <= t <= e]
            if pts:
                out[_unkey(key)] = pts
        return out


class _Logs:
    def __init__(self, lines: list[dict], counts: dict) -> None:
        self.lines = lines
        self.count_series = counts

    async def fetch(self, start, end, service=None, levels=None, contains=None, limit=2000) -> list[LogLine]:
        s, e = ts(start), ts(end)
        out = []
        for row in self.lines:
            if not s <= row["ts"] <= e:
                continue
            if service and row["service"] != service:
                continue
            if levels and row["level"] not in levels:
                continue
            if contains and contains not in row["raw"]:
                continue
            out.append(parse_log_line(int(row["ts"] * 1e9), row["service"], row["level"], row["raw"]))
        return out[-limit:]

    async def counts(self, start, end, step=15):
        s, e = ts(start), ts(end)
        return {_unkey(k): [(t, v) for t, v in pts if s <= t <= e] for k, pts in self.count_series.items()}


class _Traces:
    def __init__(self, data: dict) -> None:
        self.summaries = data.get("summaries", [])
        self.spans = data.get("spans", {})

    async def search(self, start, end, service=None, errors_only=False, min_duration_ms=None, limit=20) -> list[TraceSummary]:
        s, e = ts(start), ts(end)
        out = []
        for summary in self.summaries:
            if not s <= summary["start"] <= e:
                continue
            spans = self.spans.get(summary["trace_id"], [])
            if service and not any(sp["service"] == service for sp in spans):
                continue
            if errors_only and not any(sp["error"] for sp in spans):
                continue
            if min_duration_ms and summary["duration_ms"] < min_duration_ms:
                continue
            out.append(TraceSummary(summary["trace_id"], summary["root_service"], summary["root_name"], from_ts(summary["start"]),
                                    summary["duration_ms"]))
        return out[:limit]

    async def get(self, trace_id: str) -> list[Span]:
        return [Span(**sp) for sp in self.spans.get(trace_id, [])]


def _made_by_own_executor(actor: str | None, details: dict | None) -> bool:
    """A change made by Incident Response Agents' executor (or recorded with an "Incident Response Agents ..." cause)."""
    cause = str((details or {}).get("change_cause") or "")
    return str(actor or "").startswith("incident-agents-executor") or cause.startswith("Incident Response Agents ")


class _Lab:
    def __init__(self, lab: dict, snapshots: dict, clock: ReplayClock, incident_at: float | None = None) -> None:
        self.lab = lab
        self.snaps = snapshots
        self.clock = clock
        self.incident_at = ts(clock.base) if incident_at is None else incident_at

    def _now(self) -> float:
        return ts(self.clock.now())

    def _visible(self, at: float, actor: str | None, details: dict | None) -> bool:
        """The live run's remediation of this incident stays invisible: the replay plans and simulates its own, and must
        not see the rollback the live run already made. Incident Response Agents' remediations of earlier cases are ordinary history: a bad
        release it rolled back before this incident is a superseded change, not one still running."""
        return at < self.incident_at or not _made_by_own_executor(actor, details)

    async def workloads(self):
        return _nearest(self.snaps.get("workloads", []), self._now()) or []

    async def workload(self, name: str):
        for w in await self.workloads():
            if w["name"] == name:
                return w
        raise KeyError(name)

    async def events(self, since, until=None, workload=None):
        hi = ts(until) if until else self._now()
        return [e for e in self.lab.get("events", []) if ts(since) <= e["at"] <= hi and (not workload or e["workload"] == workload)]

    async def changes(self, since, until=None):
        hi = ts(until) if until else self._now()
        return [c for c in self.lab.get("changes", []) if ts(since) <= c["at"] <= hi and self._visible(c["at"], c.get("actor"), c.get("details"))]

    async def history(self, workload: str):
        return [r for r in self.lab.get("history", {}).get(workload, [])
                if r["deployed_at"] <= self._now() and self._visible(r["deployed_at"], r.get("deployed_by"), r)]

    async def secrets(self):
        return _nearest(self.snaps.get("secrets", []), self._now()) or []

    async def dry_run_rollback(self, workload: str, to_revision: int | None = None):
        history = await self.history(workload)
        if not history:
            raise KeyError(workload)
        current = history[-1]
        target = next((r for r in reversed(history[:-1]) if (to_revision is None and (r["image"], r["env"]) != (current["image"], current["env"]))
                       or r["revision"] == to_revision), None)
        if target is None:
            raise KeyError(f"no rollback target for {workload}")
        diff = {}
        if current["image"] != target["image"]:
            diff["image"] = [current["image"], target["image"]]
        keys = set(current["env"]) | set(target["env"])
        env = {k: [current["env"].get(k), target["env"].get(k)] for k in sorted(keys) if current["env"].get(k) != target["env"].get(k)}
        if env:
            diff["env"] = env
        return {"workload": workload, "current": current, "target": target, "diff": diff}

    async def dry_run_terminate(self, pid: int):
        # The live run may already have terminated the session by this point of the recording; the replay dry run
        # validates against the latest snapshot that still shows it as a blocker.
        row = None
        for at, locks in self.snaps.get("db:blocking_locks", []):
            if at > self._now():
                break
            row = next((r for r in locks if r.get("blocker_pid") == pid), row)
        if row is None:
            raise KeyError(pid)
        session = {"pid": pid, "user": row["blocker_user"], "application_name": row["blocker_app"], "state": row["blocker_state"],
                   "query": row["blocker_query"], "superuser": False}
        return {"session": session, "allowed": row["blocker_user"] not in ("postgres", "incident_agents_monitor", "incident_agents_remediator"),
                "effect": "terminates the backend; its open transaction is rolled back and its locks are released"}


class _Database:
    def __init__(self, snapshots: dict, clock: ReplayClock) -> None:
        self.snaps = snapshots
        self.clock = clock

    async def query(self, name: str):
        if name not in DB_QUERIES:
            raise KeyError(name)
        return _nearest(self.snaps.get(f"db:{name}", []), ts(self.clock.now())) or []


def load_dataset(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def replay_telemetry(dataset: dict[str, Any]) -> Telemetry:
    clock = ReplayClock(from_ts(dataset["meta"]["incident_created_at"]), float(dataset["meta"].get("round_seconds") or ROUND_SECONDS))
    return Telemetry(
        metrics=_Metrics(dataset.get("metrics", {})),
        logs=_Logs(dataset.get("logs", []), dataset.get("log_counts", {})),
        traces=_Traces(dataset.get("traces", {})),
        lab=_Lab(dataset.get("lab", {}), dataset.get("snapshots", {}), clock),
        database=_Database(dataset.get("snapshots", {}), clock),
        clock=clock,
    )


class ReplayRoundAgent(Agent):
    """Pins the replay clock to the task's investigation round (plus any re-observation waits) before delegating."""

    def __init__(self, inner: Agent) -> None:
        self.inner = inner
        self.name = inner.name

    async def run(self, spec: TaskSpec, ctx, incident: IncidentState) -> AgentReport:
        round_ = next((t.round for t in incident.tasks.values() if t.id == ctx.task_id), incident.round)
        if round_ >= 100:
            # Remediation planning/verification phases follow the last investigation round.
            round_ = max((t.round for t in incident.tasks.values() if t.round < 100), default=0) + 1
        waits: dict[int, float] = {}
        for t in incident.tasks.values():
            if t.round <= round_ and t.round < 100:
                waits[t.round] = max(waits.get(t.round, 0.0), t.delay_s)
        REPLAY_ROUND.set(round_)
        REPLAY_OFFSET.set(sum(waits.values()))
        return await self.inner.run(spec, ctx, incident)


class ReplayVerificationAgent(Agent):
    """In replay the remediation has no effect to observe; verification is reported as not evaluated."""

    name = "verification"

    async def run(self, spec: TaskSpec, ctx, incident: IncidentState) -> AgentReport:
        return AgentReport(summary="replay mode: remediation effect not evaluated",
                           data={"passed": True, "replay": True, "checks": [{"check": "replay: effect not evaluated", "ok": True, "detail": "-"}]})


class ReplayActionBackend:
    def __init__(self) -> None:
        self.executed: list[dict[str, Any]] = []

    async def execute(self, type_, target, params, key, approved_by):
        self.executed.append({"type": type_, "target": target, "params": params, "key": key, "approved_by": approved_by})
        return {"status": "simulated", "replay": True}
