"""Lab platform HTTP API.

Three credentials mirror production separation of duties:
  * read token  -> Incident Response Agents agent workers (runtime state, events, rollout history, change log, secret metadata)
  * write token -> Incident Response Agents action executor only (restart/start/rollback/config/secret sync/DB remediation), idempotent
  * admin token -> benchmark runner / operators (fault injection, reset)
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from pydantic import BaseModel, Field
from services.common.logging_json import configure_logging

from .controller import DEPLOYABLE, LabController, LabError, LabSettings
from .docker_runtime import DockerRuntime
from .exporter import ContainerCollector
from .integrations import BankAdmin, LoadgenAdmin, ShopDbAdmin, Toxiproxy
from .store import Store

log = configure_logging("lab-platform", os.getenv("APP_VERSION", "1.0.0"))
logging.getLogger("docker").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

TOKENS = {
    "read": os.getenv("LAB_READ_TOKEN", ""),
    "write": os.getenv("LAB_WRITE_TOKEN", ""),
    "admin": os.getenv("LAB_ADMIN_TOKEN", ""),
}
RANK = {"read": 0, "write": 1, "admin": 2}

state: dict = {}


def require(level: str):
    def dependency(authorization: str | None = Header(default=None)) -> str:
        token = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else ""
        granted = None
        for name, value in TOKENS.items():
            if value and hmac.compare_digest(token.encode(), value.encode()):
                granted = name
        if granted is None:
            raise HTTPException(status_code=401, detail="missing or invalid token")
        # write and read are disjoint scopes (the executor cannot read, workers cannot write); admin can do everything
        if granted != "admin" and granted != level:
            raise HTTPException(status_code=403, detail=f"token not allowed for {level} scope")
        return granted
    return dependency


def controller() -> LabController:
    return state["controller"]


@asynccontextmanager
async def lifespan(_: FastAPI):
    root = Path(os.getenv("LAB_ROOT") or Path(__file__).parents[1])
    store = Store(Path(os.getenv("LAB_DATA_DIR", "/data")) / "lab.db")
    if os.getenv("LAB_RUNTIME", "docker") == "kubernetes":
        from .k8s_runtime import KubernetesRuntime

        runtime = KubernetesRuntime(store, os.getenv("LAB_NAMESPACE", "incident-agents-lab"))
    else:
        runtime = DockerRuntime(store)
    settings = LabSettings(
        network=os.getenv("LAB_NETWORK", "incident-agents-lab"),
        images_prefix=os.getenv("LAB_IMAGES_PREFIX", "incident-agents-lab"),
        releases_file=root / "releases.yaml",
        scenarios_file=root / "scenarios" / "catalog.yaml",
        initial_secrets={
            "payment-db-password": os.environ["PAYMENT_DB_PASSWORD"],
            "bank-api-key": os.environ["BANK_API_KEY"],
        },
        shop_db_job_dsn=os.environ["SHOP_DB_JOB_DSN"],
    )
    ctl = LabController(
        settings, store, runtime,
        ShopDbAdmin(os.environ["SHOP_DB_ADMIN_DSN"], os.environ["SHOP_DB_REMEDIATOR_DSN"]),
        Toxiproxy(os.getenv("TOXIPROXY_URL", "http://db-proxy:8474")),
        BankAdmin(os.getenv("BANK_ADMIN_URL", "http://bank-gateway:8000"), os.environ["BANK_ADMIN_TOKEN"]),
        LoadgenAdmin(os.getenv("LOADGEN_URL", "http://loadgen:8089")),
    )
    for attempt in range(60):
        try:
            ctl.bootstrap()
            break
        except Exception as exc:  # noqa: BLE001 - dependencies may still be starting
            log.warning("bootstrap attempt %s failed: %s", attempt + 1, exc)
            await asyncio.sleep(2)
    collector = ContainerCollector(runtime, store)
    REGISTRY.register(collector)
    threading.Thread(target=runtime.watch_events, name="docker-events", daemon=True).start()
    threading.Thread(target=collector.run, name="stats", daemon=True).start()
    threading.Thread(target=ctl.build_release_images, name="release-builder", daemon=True).start()
    state.update(controller=ctl, store=store, runtime=runtime)
    log.info("lab platform ready", extra={"workloads": list(DEPLOYABLE)})
    yield
    runtime.close()


app = FastAPI(title="Incident Response Agents lab platform", lifespan=lifespan)


@app.exception_handler(LabError)
async def lab_error(_, exc: LabError):
    from fastapi.responses import JSONResponse
    return JSONResponse({"error": str(exc)}, status_code=exc.status)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "release_images_ready": state.get("controller") is not None and state["controller"].images_ready.is_set()}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ------------------------------------------------------------------------------ read scope
@app.get("/v1/workloads", dependencies=[Depends(require("read"))])
def workloads(ctl: LabController = Depends(controller)) -> dict:
    return {"workloads": ctl.workloads(), "at": time.time()}


@app.get("/v1/workloads/{name}", dependencies=[Depends(require("read"))])
def workload(name: str, ctl: LabController = Depends(controller)) -> dict:
    return ctl.workload(name)


@app.get("/v1/events", dependencies=[Depends(require("read"))])
def events(since: float, until: float | None = None, workload: str | None = None, limit: int = 500) -> dict:
    store: Store = state["store"]
    items = store.events(since, until, workload, min(limit, 2000))
    visible = {w["name"] for w in state["controller"].workloads()}
    return {"events": [e for e in items if e["workload"] in visible]}


@app.get("/v1/deployments/{name}/history", dependencies=[Depends(require("read"))])
def history(name: str, ctl: LabController = Depends(controller)) -> dict:
    return {"workload": name, "revisions": ctl.rollout_history(name)}


@app.get("/v1/changes", dependencies=[Depends(require("read"))])
def changes(since: float, until: float | None = None, ctl: LabController = Depends(controller)) -> dict:
    return {"changes": ctl.changes(since, until)}


@app.get("/v1/secrets", dependencies=[Depends(require("read"))])
def secrets_metadata(ctl: LabController = Depends(controller)) -> dict:
    return {"secrets": ctl.secrets_metadata()}


@app.get("/v1/dry-run/rollback/{name}", dependencies=[Depends(require("read"))])
def dry_run_rollback(name: str, to_revision: int | None = None, ctl: LabController = Depends(controller)) -> dict:
    current = ctl.store.latest_revision(name)
    target = ctl._rollback_target(name, to_revision)
    pub_current = ctl._public_revision(current, None)
    pub_target = ctl._public_revision(target, None)
    return {"workload": name, "current": pub_current, "target": pub_target,
            "diff": ctl.diff({**current, "env": ctl.mask_env(current["env"])}, {**target, "env": ctl.mask_env(target["env"])})}


@app.get("/v1/dry-run/terminate-session/{pid}", dependencies=[Depends(require("read"))])
def dry_run_terminate(pid: int, ctl: LabController = Depends(controller)) -> dict:
    return ctl.terminate_session_dry_run(pid)


# ------------------------------------------------------------------------------ write scope (executor)
class WriteRequest(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=200)
    requested_by: str = "incident-agents-executor"
    reason: str = ""


class RollbackRequest(WriteRequest):
    to_revision: int | None = None


class EnvRequest(WriteRequest):
    env: dict[str, str | None]


class IndexRequest(WriteRequest):
    name: str
    table: str
    columns: list[str]


def run_write(key: str, kind: str, fn) -> dict:
    store: Store = state["store"]
    is_new, existing = store.begin_operation(key, kind)
    if not is_new:
        return {"idempotency_key": key, "replayed": True, "status": existing["status"], "result": existing["result"]}
    try:
        result = fn()
    except LabError as exc:
        store.finish_operation(key, "failed", {"error": str(exc)})
        raise
    except Exception as exc:
        store.finish_operation(key, "failed", {"error": f"{type(exc).__name__}: {exc}"})
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    store.finish_operation(key, "succeeded", result)
    log.info("write operation executed", extra={"kind": kind, "idempotency_key": key})
    return {"idempotency_key": key, "replayed": False, "status": "succeeded", "result": result}


@app.get("/v1/operations/{key}", dependencies=[Depends(require("write"))])
def operation(key: str) -> dict:
    op = state["store"].operation(key)
    if op is None:
        raise HTTPException(status_code=404, detail="unknown operation")
    return op


@app.post("/v1/workloads/{name}/restart", dependencies=[Depends(require("write"))])
def restart(name: str, req: WriteRequest, ctl: LabController = Depends(controller)) -> dict:
    ctl.workload(name)
    return run_write(req.idempotency_key, "restart", lambda: (ctl.runtime.restart(name), {"restarted": name})[1])


@app.post("/v1/workloads/{name}/start", dependencies=[Depends(require("write"))])
def start(name: str, req: WriteRequest, ctl: LabController = Depends(controller)) -> dict:
    ctl.workload(name)
    return run_write(req.idempotency_key, "start", lambda: (ctl.runtime.start(name), {"started": name})[1])


@app.post("/v1/workloads/{name}/rollback", dependencies=[Depends(require("write"))])
def rollback(name: str, req: RollbackRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "rollback", lambda: ctl.rollback(name, req.to_revision, req.requested_by))


@app.post("/v1/workloads/{name}/env", dependencies=[Depends(require("write"))])
def set_env(name: str, req: EnvRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "config_change",
                     lambda: ctl.set_env(name, req.env, req.requested_by, req.reason or "config change"))


@app.post("/v1/secrets/{name}/sync", dependencies=[Depends(require("write"))])
def sync_secret(name: str, req: WriteRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "secret_sync", lambda: ctl.sync_secret(name, req.requested_by))


@app.post("/v1/secrets/{name}/rotate", dependencies=[Depends(require("write"))])
def rotate_secret(name: str, req: WriteRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "secret_rotate", lambda: ctl.rotate_secret(name, req.requested_by))


@app.post("/v1/db/sessions/{pid}/terminate", dependencies=[Depends(require("write"))])
def terminate_session(pid: int, req: WriteRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "terminate_session", lambda: ctl.terminate_session(pid))


@app.post("/v1/db/indexes", dependencies=[Depends(require("write"))])
def create_index(req: IndexRequest, ctl: LabController = Depends(controller)) -> dict:
    return run_write(req.idempotency_key, "create_index", lambda: ctl.create_index(req.name, req.table, req.columns))


# ------------------------------------------------------------------------------ admin scope
class InjectRequest(BaseModel):
    steps: list[dict]


@app.get("/v1/scenarios", dependencies=[Depends(require("admin"))])
def scenarios(ctl: LabController = Depends(controller)) -> dict:
    return ctl.scenarios()


@app.post("/v1/faults/{scenario}", dependencies=[Depends(require("admin"))])
def fault(scenario: str, ctl: LabController = Depends(controller)) -> dict:
    return {"scenario": scenario, "results": ctl.run_named("scenarios", scenario), "at": time.time()}


@app.post("/v1/noise/{noise}", dependencies=[Depends(require("admin"))])
def noise(noise: str, ctl: LabController = Depends(controller)) -> dict:
    return {"noise": noise, "results": ctl.run_named("noise", noise), "at": time.time()}


@app.post("/v1/inject", dependencies=[Depends(require("admin"))])
def inject(req: InjectRequest, ctl: LabController = Depends(controller)) -> dict:
    return {"results": ctl.inject(req.steps), "at": time.time()}


@app.post("/v1/reset", dependencies=[Depends(require("admin"))])
def reset(ctl: LabController = Depends(controller)) -> dict:
    return {"report": ctl.reset(), "at": time.time()}


@app.get("/v1/status", dependencies=[Depends(require("admin"))])
def status(ctl: LabController = Depends(controller)) -> dict:
    return {"workloads": ctl.workloads(), "release_images_ready": ctl.images_ready.is_set(),
            "secrets": ctl.secrets_metadata(), "at": time.time()}
