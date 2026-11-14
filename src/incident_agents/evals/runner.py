"""Benchmark runner (live and replay)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg

from ..config import Settings, get_settings
from ..db import jsonb
from ..domain.events import ev
from ..domain.models import Alert, IncidentState, IncidentStatus
from ..services.context import AppContext, build_agents, build_context, build_planners, live_telemetry
from ..tools.sources import ts
from ..workflow.queues import RunQueue, TaskQueue
from .dataset import (
    DATASETS,
    Recorder,
    ReplayActionBackend,
    ReplayRoundAgent,
    ReplayVerificationAgent,
    load_dataset,
    replay_telemetry,
)
from .scoring import SUITES, Case, load_cases, score_case, summarize

log = logging.getLogger("incident_agents.evals")

WARMUP_SECONDS = 225          # baseline window (3 min) + margin, measured from the end of the reset
NOISE_LEAD_SECONDS = 90       # red herrings land this long before the fault
DETECTION_TIMEOUT = 360
DECISION_TIMEOUT = 900
RESOLUTION_TIMEOUT = 600
MIN_RECORDING_AFTER_ALERT_S = 180  # telemetry headroom for replays with slower planners
REPORTS = Path("evals/reports")


def utc() -> datetime:
    return datetime.now(UTC)


# ============================================================================ live
class LabAdmin:
    def __init__(self, url: str, token: str) -> None:
        self.client = httpx.AsyncClient(base_url=url, timeout=600.0, headers={"Authorization": f"Bearer {token}"})

    async def post(self, path: str) -> dict:
        response = await self.client.post(path)
        response.raise_for_status()
        return response.json()


async def _firing_lab_alerts(settings: Settings) -> int:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(f"{settings.prometheus_url}/api/v1/query", params={"query": 'count(ALERTS{env="lab"})'})
        result = r.json().get("data", {}).get("result", [])
        return int(float(result[0]["value"][1])) if result else 0


async def _cancel_open_incidents(ctx: AppContext, reason: str) -> int:
    rows = await ctx.store.list("open", limit=100)
    for row in rows:
        def build(s, reason=reason):
            if s.terminal:
                return []
            events = [ev("task.completed", "benchmark", task_id=t.id, status="cancelled", error=reason)
                      for t in s.tasks.values() if t.status in ("queued", "running")]
            return [*events, ev("status.changed", "benchmark", to=IncidentStatus.CANCELLED.value, escalation_reason=reason)]

        async def after(conn, s, incident_id=row["id"]):
            await TaskQueue.cancel(conn, list(s.tasks), reason)
            await RunQueue.wake(conn, incident_id)

        await ctx.store.transact(row["id"], build, after)
    return len(rows)


async def _set_planner_override(ctx: AppContext, planner: str | None) -> None:
    async with ctx.pool.connection() as conn:
        if planner:
            await conn.execute("INSERT INTO runtime_config (key, value) VALUES ('planner', %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                               (jsonb(planner),))
        else:
            await conn.execute("DELETE FROM runtime_config WHERE key = 'planner'")


async def _wait(predicate, timeout: float, interval: float = 2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    return None


async def run_live_case(ctx: AppContext, lab: LabAdmin, case: Case, record: bool = True) -> tuple[dict[str, Any], str | None]:
    settings = ctx.settings
    log.info("[%s] reset", case.id)
    await _cancel_open_incidents(ctx, "benchmark: next case")
    await lab.post("/v1/reset")
    reset_done = time.monotonic()
    await _wait(lambda: _alerts_clear(settings), timeout=300, interval=5)
    await _cancel_open_incidents(ctx, "benchmark: alert from previous case")
    if case.noise:
        await asyncio.sleep(max(0.0, WARMUP_SECONDS - NOISE_LEAD_SECONDS - (time.monotonic() - reset_done)))
        for noise in case.noise:
            await lab.post(f"/v1/noise/{noise}")
    await asyncio.sleep(max(0.0, WARMUP_SECONDS - (time.monotonic() - reset_done)))
    # An alert during warm-up (noise, a decoy deploy) may have opened an incident; the injected fault's alerts would
    # correlate into it. It is not this case's incident: dismiss it and count it.
    pre_injection = await _cancel_open_incidents(ctx, "benchmark: opened before the fault was injected")
    inject_at = utc()
    recorder = Recorder(live_telemetry(settings), case.id, inject_at - timedelta(minutes=6)) if record else None
    if recorder:
        await recorder.start()
    log.info("[%s] inject %s", case.id, case.scenario)
    await lab.post(f"/v1/faults/{case.scenario}")

    async def new_incident():
        async with ctx.pool.connection() as conn:
            row = await (await conn.execute("SELECT id FROM incidents WHERE created_at > %s ORDER BY created_at LIMIT 1", (inject_at,))).fetchone()
        return row["id"] if row else None

    incident_id = await _wait(new_incident, DETECTION_TIMEOUT)
    state: IncidentState | None = None
    if incident_id:
        log.info("[%s] incident %s", case.id, incident_id)

        async def decided():
            s = await ctx.store.get(incident_id)
            return s if s.terminal or s.status == IncidentStatus.AWAITING_APPROVAL else None

        state = await _wait(decided, DECISION_TIMEOUT)
        if state and state.status == IncidentStatus.AWAITING_APPROVAL:
            action = next(a for a in state.actions.values() if a.status == "proposed")

            async def after(conn, s):
                await RunQueue.wake(conn, incident_id)

            await ctx.store.transact(incident_id, lambda s: [ev("action.approved", "benchmark-operator", action_id=action.id,
                                                                 by="benchmark-operator", reason="benchmark approves the recommended action")], after)
            state = await _wait(lambda: _terminal(ctx, incident_id), RESOLUTION_TIMEOUT)
        state = await ctx.store.get(incident_id)
    dataset_path = None
    if recorder:
        if state:
            # Keep recording for a while after quick conclusions/escalations, so replays with slower planners
            # (more rounds, re-observation waits) still have telemetry to look at.
            remaining = MIN_RECORDING_AFTER_ALERT_S - (utc() - state.created_at).total_seconds()
            if remaining > 0:
                await asyncio.sleep(remaining)
        extra = {"scenario": case.scenario, "noise": case.noise, "inject_at": ts(inject_at)}
        if state:
            extra.update(incident_created_at=ts(state.created_at), onset=ts(state.start_time),
                         alerts=[a.model_dump(mode="json") for a in state.alerts.values()], title=state.title, service=state.service)
        dataset_path = str(await recorder.finish(utc(), state, extra))
    events = await ctx.store.events(incident_id, 0, 5000) if incident_id else []
    result = score_case(case, state, events, "live")
    result["incident_id"] = incident_id
    result["pre_injection_incidents"] = pre_injection
    if state and not state.terminal:
        await _cancel_open_incidents(ctx, "benchmark: case timed out")
    return result, dataset_path


async def _alerts_clear(settings: Settings) -> bool:
    return await _firing_lab_alerts(settings) == 0


async def _terminal(ctx: AppContext, incident_id: str):
    s = await ctx.store.get(incident_id)
    return s if s.terminal else None


# ============================================================================ replay
async def run_replay_case(base_url: str, settings: Settings, case: Case, timeout: float | None = None) -> dict[str, Any]:
    from ..actions.executor import Executor
    from ..ingest import create_incident
    from ..services.orchestrator import OrchestratorService
    from ..services.worker import Worker

    path = DATASETS / f"{case.id}.json.gz"
    dataset = load_dataset(path)
    meta = dataset["meta"]
    if "incident_created_at" not in meta:
        return {**score_case(case, None, [], "replay"), "note": "no incident in recording"}
    timeout = timeout or settings.replay_case_timeout_seconds
    name = f"incident_agents_replay_{secrets.token_hex(4)}"
    async with await psycopg.AsyncConnection.connect(base_url, autocommit=True) as conn:
        await conn.execute(f"CREATE DATABASE {name}")
    url = base_url.rsplit("/", 1)[0] + f"/{name}"
    replay_settings = settings.model_copy(update={"database_url": url, "auto_approve_max_risk": "high", "round_deadline_seconds": 90,
                                                  "virtual_time": True, "investigation_deadline_seconds": max(600, int(timeout) + 60)})
    ctx = await build_context(replay_settings, pool_size=8)
    try:
        telemetry = replay_telemetry(dataset)
        agents = {name_: ReplayRoundAgent(agent) for name_, agent in build_agents(replay_settings).items()}
        agents["verification"] = ReplayVerificationAgent()
        planners = build_planners(replay_settings)
        alerts = [Alert(**a) for a in meta.get("alerts", [])]
        state = await create_incident(ctx, meta.get("title", case.id), "high", meta.get("service"), replay_settings.planner,
                                      alerts=alerts, source="replay",
                                      start_time=datetime.fromtimestamp(meta["onset"], UTC) if meta.get("onset") else None)
        services = [OrchestratorService(ctx, planners), Worker(ctx, telemetry, agents, concurrency=6), Executor(ctx, ReplayActionBackend())]
        tasks = [asyncio.create_task(s.run_forever()) for s in services]
        try:
            final = await _wait(lambda: _terminal(ctx, state.incident_id), timeout, interval=0.3)
        finally:
            for s in services:
                s.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        final = final or await ctx.store.get(state.incident_id)
        events = await ctx.store.events(state.incident_id, 0, 5000)
        result = score_case(case, final, events, "replay")
        result["incident_id"] = state.incident_id
        return result
    finally:
        await ctx.close()
        async with await psycopg.AsyncConnection.connect(base_url, autocommit=True) as conn:
            await conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


# ============================================================================ entry points
def _select(cases: list[Case], ids: list[str] | None, mode: str) -> list[Case]:
    selected = [c for c in cases if not ids or c.id in ids]
    if mode == "replay":
        selected = [c for c in selected if (DATASETS / f"{c.id}.json.gz").exists()]
    return selected


async def _store_run(ctx: AppContext | None, run_id: str, mode: str, config: dict, results: list[dict], summary: dict | None,
                     status: str) -> None:
    if ctx is None:
        return
    async with ctx.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO benchmark_runs (id, mode, config, status, summary) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (id) DO UPDATE SET status=excluded.status, summary=excluded.summary, "
            "finished_at = CASE WHEN excluded.status IN ('completed','failed') THEN now() ELSE NULL END",
            (run_id, mode, jsonb(config), status, jsonb(summary) if summary else None),
        )
        for r in results:
            await conn.execute(
                "INSERT INTO benchmark_results (run_id, case_id, repeat, incident_id, result) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT (run_id, case_id, repeat) DO UPDATE SET result = excluded.result",
                (run_id, r["case"], r.get("repeat", 0), r.get("incident_id"), jsonb(r)),
            )


async def _stored_results(ctx: AppContext, run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    async with ctx.pool.connection() as conn:
        run = await (await conn.execute("SELECT config FROM benchmark_runs WHERE id=%s", (run_id,))).fetchone()
        if run is None:
            raise ValueError(f"unknown benchmark run {run_id}")
        rows = await (await conn.execute("SELECT result FROM benchmark_results WHERE run_id=%s ORDER BY case_id, repeat",
                                         (run_id,))).fetchall()
    return run["config"], [r["result"] for r in rows]


async def run_benchmark(mode: str, planner: str, case_ids: list[str] | None, repeats: int, ctx: AppContext | None = None,
                        run_id: str | None = None, settings: Settings | None = None, resume: bool = False,
                        suite: str = "main") -> dict[str, Any]:
    """Run (or, with resume=True and the run_id of an interrupted run, continue) a benchmark.

    A live run takes hours; every case result is stored as soon as it is scored, so an interrupted run (host asleep,
    Docker restarted) continues with the cases it has not finished instead of starting over."""
    settings = settings or get_settings()
    run_id = run_id or f"bench-{datetime.now(UTC):%Y%m%d-%H%M%S}-{mode}-{planner}"
    results: list[dict[str, Any]] = []
    if resume:
        assert ctx is not None, "resuming needs the Incident Response Agents database"
        config, results = await _stored_results(ctx, run_id)
        mode, planner, repeats = config["mode"], config["planner"], config["repeats"]
        suite = config.get("suite", "main")
        case_ids = case_ids or config["cases"]
        log.info("resuming %s: %d result(s) already stored", run_id, len(results))
    if suite not in SUITES:
        raise ValueError(f"unknown suite {suite!r} (known: {', '.join(SUITES)})")
    cases = _select(load_cases(SUITES[suite]), case_ids, mode)
    config = {"mode": mode, "planner": planner, "suite": suite, "cases": [c.id for c in cases], "repeats": repeats,
              "commander_model": settings.commander_model if planner != "heuristic" else None,
              "specialist_mode": settings.specialist_mode, "llm_provider": settings.llm_provider}
    done = {(r["case"], r.get("repeat", 0)) for r in results}
    started = time.monotonic()
    await _store_run(ctx, run_id, mode, config, results, None, "running")
    if mode == "live":
        assert ctx is not None, "live benchmarks need the Incident Response Agents database"
        lab = LabAdmin(settings.lab_url, settings.lab_admin_token)
        await _set_planner_override(ctx, planner)
        try:
            for case in cases:
                for repeat in range(repeats):
                    if (case.id, repeat) in done:
                        continue
                    result, dataset = await run_live_case(ctx, lab, case, record=repeat == 0)
                    result.update(repeat=repeat, dataset=dataset)
                    results.append(result)
                    await _store_run(ctx, run_id, mode, config, results, None, "running")
                    log.info("[%s] correct=%s diagnosis=%s status=%s", case.id, result.get("correct"), result.get("diagnosis"), result.get("status"))
        finally:
            await _set_planner_override(ctx, None)
            await _cancel_open_incidents(ctx, "benchmark finished")
            await lab.post("/v1/reset")
    else:
        replay_settings = settings.model_copy(update={"planner": planner})
        sem = asyncio.Semaphore(max(1, settings.replay_concurrency))

        async def one(case: Case, repeat: int):
            async with sem:
                r = await run_replay_case(settings.database_url, replay_settings, case)
                r["repeat"] = repeat
                return r

        results += list(await asyncio.gather(*[one(c, r) for c in cases for r in range(repeats) if (c.id, r) not in done]))
    order = {c.id: i for i, c in enumerate(cases)}
    results.sort(key=lambda r: (order.get(r["case"], len(order)), r.get("repeat", 0)))
    summary = summarize(results)
    summary["duration_s"] = round(time.monotonic() - started, 1)
    report = {"run_id": run_id, "config": config, "summary": summary, "results": results, "finished_at": utc().isoformat()}
    await _store_run(ctx, run_id, mode, config, results, summary, "completed")
    await asyncio.to_thread(_write_report, run_id, report)
    return report


def _write_report(run_id: str, report: dict[str, Any]) -> None:
    (REPORTS / "runs").mkdir(parents=True, exist_ok=True)
    (REPORTS / "runs" / f"{run_id}.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")


async def run_cli(mode: str, planner: str, case_ids: list[str], repeats: int, resume: str | None = None,
                  suite: str = "main") -> dict[str, Any]:
    settings = get_settings()
    ctx = await build_context(settings, pool_size=6)
    try:
        return await run_benchmark(mode, planner, case_ids or None, repeats, ctx, run_id=resume, settings=settings, resume=bool(resume),
                                   suite=suite)
    finally:
        await ctx.close()


async def start_background_run(ctx: AppContext, mode: str, planner: str, case_ids: list[str] | None, repeats: int) -> str:
    run_id = f"bench-{datetime.now(UTC):%Y%m%d-%H%M%S}-{mode}-{planner}"

    async def go():
        try:
            await run_benchmark(mode, planner, case_ids, repeats, ctx, run_id=run_id, settings=ctx.settings)
        except Exception as exc:
            log.exception("benchmark %s failed", run_id)
            with contextlib.suppress(Exception):
                await _store_run(ctx, run_id, mode, {"error": str(exc)}, [], {"error": str(exc)}, "failed")

    task = asyncio.create_task(go(), name=run_id)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return run_id


_BACKGROUND: set[asyncio.Task] = set()
