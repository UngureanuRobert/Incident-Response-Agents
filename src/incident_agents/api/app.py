"""Incident Response Agents control API (FastAPI)."""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..db import dumps
from ..domain.events import ev
from ..domain.models import IncidentStatus
from ..ingest import create_incident, ingest_alertmanager
from ..observability.metrics import API_REJECTIONS, APPROVALS
from ..observability.store_metrics import refresh_store_metrics
from ..reporting import render_postmortem
from ..services.context import AppContext, build_context
from ..workflow.queues import RunQueue, TaskQueue
from ..workflow.store import IncidentNotFound

log = logging.getLogger("incident_agents.api")
ROLES = {"viewer": 0, "operator": 1, "admin": 2}
state: dict[str, Any] = {}


def ctx() -> AppContext:
    return state["ctx"]


def secret_matches(given: str | None, expected: str) -> bool:
    """Constant-time comparison: `==` returns sooner the earlier the first wrong character, which leaks a key over many tries."""
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())


class Identity(BaseModel):
    name: str
    role: str


def require(role: str):
    def dependency(x_api_key: str | None = Header(default=None), authorization: str | None = Header(default=None)) -> Identity:
        settings: Settings = state["ctx"].settings
        key = x_api_key or (authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None)
        identity = None
        if key:
            for name in ("admin", "operator", "viewer"):
                expected = getattr(settings, f"{name}_key")
                if expected and secret_matches(key, expected):
                    identity = Identity(name=f"{name}-key", role=name)
                    break
            if identity is None:
                API_REJECTIONS.labels(reason="invalid_key").inc()
                raise HTTPException(status_code=401, detail="invalid API key")
        elif settings.anonymous_role in ROLES:
            identity = Identity(name=f"anonymous-{settings.anonymous_role}", role=settings.anonymous_role)
        else:
            API_REJECTIONS.labels(reason="missing_key").inc()
            raise HTTPException(status_code=401, detail="API key required (X-API-Key)")
        if ROLES[identity.role] < ROLES[role]:
            API_REJECTIONS.labels(reason="forbidden_role").inc()
            raise HTTPException(status_code=403, detail=f"{role} role required")
        return identity
    return dependency


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    from ..observability.setup import setup_observability

    setup_observability("incident-agents-api", settings)
    state["ctx"] = await build_context(settings, pool_size=10)
    state["lab"] = httpx.AsyncClient(base_url=settings.lab_url, timeout=300.0,
                                     headers={"Authorization": f"Bearer {settings.lab_admin_token}"})
    yield
    await state["lab"].aclose()
    await state["ctx"].close()


app = FastAPI(title="Incident Response Agents control API", version="1.0.0", lifespan=lifespan)


@app.exception_handler(IncidentNotFound)
async def not_found(_, exc: IncidentNotFound):
    return JSONResponse({"detail": f"incident {exc} not found"}, status_code=404)


# ------------------------------------------------------------------------------ health
@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict:
    async with ctx().pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"status": "ready"}


@app.get("/metrics")
async def metrics() -> Response:
    try:
        await asyncio.wait_for(refresh_store_metrics(ctx().pool), timeout=2.0)
    except Exception as exc:  # noqa: BLE001 - a slow database must not take the metrics endpoint down
        log.warning("store metrics not refreshed: %s", exc)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/whoami")
async def whoami(identity: Identity = Depends(require("viewer"))) -> dict:
    s = ctx().settings
    return {"identity": identity.model_dump(), "planner": s.planner, "llm_provider": s.llm_provider,
            "commander_model": s.commander_model, "auto_approve_max_risk": s.auto_approve_max_risk}


# ------------------------------------------------------------------------------ incidents
class IncidentIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    severity: str = "high"
    service: str | None = None
    planner: str | None = Field(default=None, pattern="^(heuristic|llm|hybrid)$")


@app.post("/v1/incidents", status_code=201)
async def create(body: IncidentIn, identity: Identity = Depends(require("operator"))) -> dict:
    incident = await create_incident(ctx(), body.title, body.severity, body.service, body.planner, source=f"manual:{identity.name}")
    return incident.model_dump(mode="json")


@app.get("/v1/incidents")
async def list_incidents(status: str | None = None, limit: int = Query(50, le=200), offset: int = 0,
                         _: Identity = Depends(require("viewer"))) -> dict:
    return {"incidents": await ctx().store.list(status, limit, offset)}


@app.get("/v1/incidents/{incident_id}")
async def get_incident(incident_id: str, _: Identity = Depends(require("viewer"))) -> dict:
    return (await ctx().store.get(incident_id)).model_dump(mode="json")


@app.get("/v1/incidents/{incident_id}/events")
async def events(incident_id: str, after: int = 0, limit: int = Query(500, le=2000), _: Identity = Depends(require("viewer"))) -> dict:
    return {"events": await ctx().store.events(incident_id, after, limit)}


@app.get("/v1/incidents/{incident_id}/stream")
async def stream(incident_id: str, request: Request, after: int = 0, _: Identity = Depends(require("viewer"))):
    await ctx().store.get(incident_id)

    async def generate():
        seq = after
        while not await request.is_disconnected():
            rows = await ctx().store.events(incident_id, seq, 200)
            for row in rows:
                seq = row["seq"]
                yield f"id: {seq}\nevent: {row['type']}\ndata: {dumps(row)}\n\n"
            if not rows and not await ctx().notifier.wait("incident_agents_events", incident_id, timeout=15):
                yield ": keepalive\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/v1/incidents/{incident_id}/trace")
async def trace(incident_id: str, _: Identity = Depends(require("viewer"))) -> dict:
    incident = await ctx().store.get(incident_id)
    async with ctx().pool.connection() as conn:
        tools = await (await conn.execute(
            "SELECT id, task_id, agent, tool, operation, permission, params, status, duration_ms, result_summary, error, created_at "
            "FROM tool_calls WHERE incident_id=%s ORDER BY created_at", (incident_id,))).fetchall()
        llm = await (await conn.execute(
            "SELECT id, task_id, purpose, provider, model, input_tokens, output_tokens, cache_read_tokens, cost_usd, latency_ms, ok, error, created_at "
            "FROM llm_calls WHERE incident_id=%s ORDER BY created_at", (incident_id,))).fetchall()
    rounds: dict[int, dict] = {}
    for task in sorted(incident.tasks.values(), key=lambda t: (t.round, t.created_at)):
        r = rounds.setdefault(task.round, {"round": task.round, "decision": incident.decision_for(task.round), "tasks": []})
        r["tasks"].append({**task.model_dump(mode="json"), "tool_calls": [t for t in tools if t["task_id"] == task.id]})
    return {"incident_id": incident_id, "rounds": list(rounds.values()), "llm_calls": llm,
            "orphan_tool_calls": [t for t in tools if t["task_id"] not in incident.tasks]}


@app.get("/v1/incidents/{incident_id}/report", response_class=PlainTextResponse)
async def report(incident_id: str, _: Identity = Depends(require("viewer"))) -> str:
    return render_postmortem(await ctx().store.get(incident_id))


class DecisionIn(BaseModel):
    reason: str = ""


async def _decide_action(incident_id: str, action_id: str, approve: bool, reason: str, identity: Identity) -> dict:
    def build(s):
        action = s.actions.get(action_id)
        if action is None:
            raise HTTPException(status_code=404, detail="unknown action")
        if s.status != IncidentStatus.AWAITING_APPROVAL or action.status != "proposed":
            raise HTTPException(status_code=409, detail=f"action is {action.status}; incident is {s.status.value}")
        return [ev("action.approved" if approve else "action.rejected", identity.name, action_id=action_id, by=identity.name,
                   reason=reason or ("approved via API" if approve else "rejected via API"))]

    async def after(conn, s):
        await RunQueue.wake(conn, incident_id)

    new_state = await ctx().store.transact(incident_id, build, after)
    APPROVALS.labels(decision="approved" if approve else "rejected", auto="false").inc()
    return new_state.actions[action_id].model_dump(mode="json")


@app.post("/v1/incidents/{incident_id}/actions/{action_id}/approve")
async def approve(incident_id: str, action_id: str, body: DecisionIn, identity: Identity = Depends(require("operator"))) -> dict:
    return await _decide_action(incident_id, action_id, True, body.reason, identity)


@app.post("/v1/incidents/{incident_id}/actions/{action_id}/reject")
async def reject(incident_id: str, action_id: str, body: DecisionIn, identity: Identity = Depends(require("operator"))) -> dict:
    return await _decide_action(incident_id, action_id, False, body.reason, identity)


@app.post("/v1/incidents/{incident_id}/cancel")
async def cancel(incident_id: str, body: DecisionIn, identity: Identity = Depends(require("operator"))) -> dict:
    def build(s):
        if s.terminal:
            raise HTTPException(status_code=409, detail=f"incident already {s.status.value}")
        pending = [t.id for t in s.tasks.values() if t.status in ("queued", "running")]
        events = [ev("task.completed", identity.name, task_id=t, status="cancelled", error="incident cancelled") for t in pending]
        events += [ev("action.expired", identity.name, action_id=a.id) for a in s.actions.values() if a.status == "proposed"]
        events.append(ev("status.changed", identity.name, to=IncidentStatus.CANCELLED.value, escalation_reason=body.reason or "cancelled"))
        return events

    async def after(conn, s):
        await TaskQueue.cancel(conn, [t.id for t in s.tasks.values()], "incident cancelled")
        await RunQueue.wake(conn, incident_id)

    return (await ctx().store.transact(incident_id, build, after)).model_dump(mode="json")


# ------------------------------------------------------------------------------ alert webhook
@app.post("/v1/webhooks/alertmanager")
async def alertmanager(request: Request, authorization: str | None = Header(default=None)) -> dict:
    token = ctx().settings.webhook_token
    if not token or not secret_matches(authorization, f"Bearer {token}"):
        API_REJECTIONS.labels(reason="invalid_webhook_token").inc()
        raise HTTPException(status_code=401, detail="invalid webhook token")
    return {"results": await ingest_alertmanager(ctx(), await request.json())}


# ------------------------------------------------------------------------------ lab (admin proxy)
async def _lab(method: str, path: str) -> Any:
    try:
        response = await state["lab"].request(method, path)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"lab platform unreachable: {exc}") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text[:500])
    return response.json()


@app.get("/v1/lab/status")
async def lab_status(_: Identity = Depends(require("viewer"))) -> Any:
    return await _lab("GET", "/v1/status")


@app.get("/v1/lab/scenarios")
async def lab_scenarios(_: Identity = Depends(require("viewer"))) -> Any:
    return await _lab("GET", "/v1/scenarios")


@app.post("/v1/lab/faults/{scenario}")
async def lab_fault(scenario: str, _: Identity = Depends(require("admin"))) -> Any:
    return await _lab("POST", f"/v1/faults/{scenario}")


@app.post("/v1/lab/noise/{noise}")
async def lab_noise(noise: str, _: Identity = Depends(require("admin"))) -> Any:
    return await _lab("POST", f"/v1/noise/{noise}")


@app.post("/v1/lab/reset")
async def lab_reset(_: Identity = Depends(require("admin"))) -> Any:
    return await _lab("POST", "/v1/reset")


# ------------------------------------------------------------------------------ benchmarks
@app.get("/v1/benchmarks/runs")
async def benchmark_runs(_: Identity = Depends(require("viewer"))) -> dict:
    async with ctx().pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT id, mode, config, status, started_at, finished_at, summary FROM benchmark_runs ORDER BY started_at DESC LIMIT 50")).fetchall()
    return {"runs": rows}


@app.get("/v1/benchmarks/runs/{run_id}")
async def benchmark_run(run_id: str, _: Identity = Depends(require("viewer"))) -> dict:
    async with ctx().pool.connection() as conn:
        run = await (await conn.execute("SELECT * FROM benchmark_runs WHERE id=%s", (run_id,))).fetchone()
        if run is None:
            raise HTTPException(status_code=404, detail="unknown run")
        results = await (await conn.execute(
            "SELECT case_id, repeat, incident_id, result FROM benchmark_results WHERE run_id=%s ORDER BY case_id, repeat", (run_id,))).fetchall()
    return {"run": run, "results": results}


class BenchmarkIn(BaseModel):
    mode: str = Field(default="replay", pattern="^(replay|live)$")
    planner: str = Field(default="heuristic", pattern="^(heuristic|llm|hybrid)$")
    cases: list[str] | None = None
    repeats: int = Field(default=1, ge=1, le=5)


@app.post("/v1/benchmarks/runs", status_code=202)
async def start_benchmark(body: BenchmarkIn, _: Identity = Depends(require("admin"))) -> dict:
    from ..evals.runner import start_background_run

    run_id = await start_background_run(ctx(), body.mode, body.planner, body.cases, body.repeats)
    return {"run_id": run_id}


# ------------------------------------------------------------------------------ dashboard
def dashboard_file(root: Path, path: str) -> Path | None:
    """The file `path` names inside the dashboard build, or None. The route is public and Starlette decodes `%2F`, so a
    path that resolves outside the build (`..%2F..%2Fproc%2Fself%2Fenviron`) must never be served."""
    if not path:
        return None
    base = root.resolve()
    target = (base / path).resolve()
    return target if target.is_relative_to(base) and target.is_file() else None


_dashboard = Path(get_settings().dashboard_dir)
if _dashboard.is_dir() and (_dashboard / "index.html").exists():
    app.mount("/assets", StaticFiles(directory=_dashboard / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        return FileResponse(dashboard_file(_dashboard, path) or _dashboard / "index.html")
