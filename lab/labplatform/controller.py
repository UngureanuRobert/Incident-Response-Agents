"""Lab controller: deployments with revisions, secrets, remediation primitives, fault injection and reset."""

from __future__ import annotations

import logging
import re
import secrets as pysecrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from .integrations import BankAdmin, LoadgenAdmin, ShopDbAdmin, Toxiproxy
from .runtime import Runtime
from .store import Store

log = logging.getLogger("labplatform.controller")

DEPLOYABLE = ("gateway", "auth", "catalog", "checkout", "payment")
SENSITIVE_KEY = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE)", re.I)
BASELINE_MIGRATION = 41
ORDERS_INDEX = {"name": "idx_orders_customer", "table": "orders", "columns": ["customer_id", "created_at DESC"]}
PROTECTED_DB_USERS = {"postgres", "incident_agents_monitor", "incident_agents_remediator"}

SECRET_DEFS: dict[str, dict] = {
    "payment-db-password": {"kind": "database-password", "db_role": "payment_user", "consumers": {"payment": "DB_PASSWORD"}},
    "bank-api-key": {"kind": "api-key", "provider": "bank-gateway", "consumers": {"payment": "BANK_API_KEY"}},
}


class LabError(RuntimeError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class LabSettings:
    network: str
    images_prefix: str
    releases_file: Path
    scenarios_file: Path
    initial_secrets: dict[str, str]
    shop_db_job_dsn: str
    job_image: str = "postgres:16-alpine"
    baseline_overlays: list[dict] = field(default_factory=list)


class LabController:
    def __init__(self, settings: LabSettings, store: Store, runtime: Runtime, db: ShopDbAdmin,
                 toxiproxy: Toxiproxy, bank: BankAdmin, loadgen: LoadgenAdmin) -> None:
        self.settings = settings
        self.store = store
        self.runtime = runtime
        self.db = db
        self.toxiproxy = toxiproxy
        self.bank = bank
        self.loadgen = loadgen
        self.releases: dict = yaml.safe_load(settings.releases_file.read_text(encoding="utf-8"))
        self.catalog: dict = yaml.safe_load(settings.scenarios_file.read_text(encoding="utf-8"))
        self._lock = threading.RLock()
        self.images_ready = threading.Event()

    # ================================================================== bootstrap
    def bootstrap(self) -> None:
        for name, value in self.settings.initial_secrets.items():
            if self.store.secret(name) is None:
                self.store.add_secret_version(name, value, created_by="bootstrap", at=time.time() - 30 * 86400)
        for workload in DEPLOYABLE:
            spec = self.runtime.current_spec(workload)
            if spec is None:
                log.warning("workload %s not found during bootstrap", workload)
                continue
            latest = self.store.latest_revision(workload)
            if latest is None:
                self.store.add_revision(workload, spec["version"], spec["image"], spec["env"], "initial deployment",
                                        "bootstrap", hidden=True)
            elif not spec["managed"] and (latest["image"] != spec["image"] or latest["env"] != spec["env"]):
                # recreated outside the platform (docker compose up / kubectl apply): record what is really running
                self.store.add_revision(workload, spec["version"], spec["image"], spec["env"],
                                        "recreated outside the lab platform", "external", hidden=True)
        self.toxiproxy.ensure_proxy("shopdb_payment", "0.0.0.0:15432", "shop-db:5432")

    def build_release_images(self) -> None:
        if not self.runtime.supports_image_builds:  # Kubernetes: release images are built and pushed by CI
            self.images_ready.set()
            return
        try:
            for workload, spec in self.releases.items():
                base = f"{self.settings.images_prefix}/{workload}:{spec['baseline']}"
                for version, rel in (spec.get("releases") or {}).items():
                    tag = f"{self.settings.images_prefix}/{workload}:{version}"
                    if version == spec["baseline"]:
                        continue
                    if self.runtime.release_base_id(tag) != self.runtime.image_id(base):
                        log.info("building release image %s", tag)
                        self.runtime.build_release_image(base, tag, version, (rel or {}).get("notes", ""))
        finally:
            self.images_ready.set()

    # ================================================================== masking
    def _secret_index(self) -> dict[str, tuple[str, int]]:
        index: dict[str, tuple[str, int]] = {}
        for name in self.store.secret_names():
            for ver in self.store.secret_versions(name):
                index[ver["value"]] = (name, ver["version"])
        return index

    def mask_env(self, env: dict[str, str]) -> dict[str, str]:
        index = self._secret_index()
        masked = {}
        for key, value in env.items():
            if value in index:
                name, version = index[value]
                masked[key] = f"<secret:{name}@v{version}>"
            elif SENSITIVE_KEY.search(key):
                masked[key] = "<redacted>"
            else:
                masked[key] = value
        return masked

    @staticmethod
    def diff(old: dict | None, new: dict) -> dict:
        if old is None:
            return {}
        changes: dict[str, Any] = {}
        if old["image"] != new["image"]:
            changes["image"] = [old["image"], new["image"]]
        keys = sorted(set(old["env"]) | set(new["env"]))
        env_changes = {k: [old["env"].get(k), new["env"].get(k)] for k in keys if old["env"].get(k) != new["env"].get(k)}
        if env_changes:
            changes["env"] = env_changes
        return changes

    def _public_revision(self, rev: dict, previous: dict | None) -> dict:
        masked = {**rev, "env": self.mask_env(rev["env"])}
        prev_masked = {**previous, "env": self.mask_env(previous["env"])} if previous else None
        return {
            "workload": rev["workload"], "revision": rev["revision"], "version": rev["version"], "image": rev["image"],
            "change_cause": rev["change_cause"], "deployed_by": rev["deployed_by"], "deployed_at": rev["deployed_at"],
            "env": masked["env"], "diff": self.diff(prev_masked, masked),
        }

    # ================================================================== read API
    def _status(self, status: dict) -> dict:
        if status["revision"] is None and status["name"] in DEPLOYABLE:
            latest = self.store.latest_revision(status["name"])
            status["revision"] = latest["revision"] if latest else None
        return status

    def workloads(self) -> list[dict]:
        return sorted((self._status(s) for s in self.runtime.list_status()), key=lambda w: w["name"] or "")

    def workload(self, name: str) -> dict:
        status = self.runtime.status(name)
        if status is None:
            raise LabError(f"unknown workload {name}", 404)
        return self._status(status)

    def rollout_history(self, workload: str) -> list[dict]:
        if workload not in DEPLOYABLE:
            raise LabError(f"{workload} is not a deployable workload", 404)
        revs = self.store.revisions(workload, include_hidden=True)
        return [self._public_revision(r, revs[i - 1] if i > 0 else None) for i, r in enumerate(revs)]

    def changes(self, since: float, until: float | None = None) -> list[dict]:
        return self.store.changes(since, until)

    def secrets_metadata(self) -> list[dict]:
        out = []
        for name, spec in SECRET_DEFS.items():
            current = self.store.secret(name)
            if not current:
                continue
            versions = {v["value"]: v["version"] for v in self.store.secret_versions(name)}
            consumers = []
            for workload, env_key in spec["consumers"].items():
                rev = self.store.latest_revision(workload)
                in_use = versions.get(rev["env"].get(env_key)) if rev else None
                consumers.append({"workload": workload, "env": env_key, "version_in_use": in_use,
                                  "up_to_date": in_use == current["version"]})
            out.append({
                "name": name, "kind": spec["kind"], "current_version": current["version"],
                "last_rotated_at": current["created_at"], "rotated_by": current["created_by"],
                "expires_at": current["expires_at"], "consumers": consumers,
            })
        return out

    # ================================================================== deployments
    def _image(self, workload: str, version: str) -> str:
        return f"{self.settings.images_prefix}/{workload}:{version}"

    def _apply_revision(self, workload: str, version: str, image: str, env: dict[str, str], cause: str,
                        actor: str, hidden: bool, kind: str = "deployment") -> dict:
        with self._lock:
            previous = self.store.latest_revision(workload)
            rev = self.store.add_revision(workload, version, image, env, cause, actor)
            public = self._public_revision(rev, previous)
            summary = f"{workload} {previous['version'] if previous else '?'} -> {version} (revision {rev['revision']})"
            # Recorded when the rollout starts (like a Kubernetes ReplicaSet revision), not when it finishes: a release that
            # never becomes ready keeps the rollout busy for a while, and the change is visible during that time.
            self.store.add_change(kind, workload, summary, actor,
                                  {"revision": rev["revision"], "from_revision": previous["revision"] if previous else None,
                                   "version": version, "change_cause": cause, "diff": public["diff"]}, hidden=hidden)
            self.runtime.deploy(workload, image, env, rev["revision"])
            return public

    def deploy_release(self, workload: str, version: str, actor: str, cause: str | None = None, hidden: bool = False) -> dict:
        if workload not in DEPLOYABLE:
            raise LabError(f"{workload} is not deployable")
        release = (self.releases.get(workload, {}).get("releases") or {}).get(version)
        if release is None:
            raise LabError(f"unknown release {workload}:{version}")
        self.images_ready.wait(timeout=600)
        current = self.store.latest_revision(workload)
        env = dict(current["env"]) if current else {}
        env.update({k: str(v) for k, v in (release.get("env") or {}).items()})
        return self._apply_revision(workload, version, self._image(workload, version), env,
                                    cause or f"release {version}: {release.get('notes', '')}", actor, hidden)

    def rollback(self, workload: str, to_revision: int | None, actor: str, hidden: bool = False) -> dict:
        target = self._rollback_target(workload, to_revision)
        return self._apply_revision(workload, target["version"], target["image"], dict(target["env"]),
                                    f"rollback to revision {target['revision']}", actor, hidden, kind="rollback")

    def _rollback_target(self, workload: str, to_revision: int | None) -> dict:
        if workload not in DEPLOYABLE:
            raise LabError(f"{workload} is not deployable")
        current = self.store.latest_revision(workload)
        if current is None:
            raise LabError(f"no revisions for {workload}")
        if to_revision is not None:
            target = self.store.revision(workload, to_revision)
            if target is None:
                raise LabError(f"revision {to_revision} not found for {workload}", 404)
            return target
        for rev in reversed(self.store.revisions(workload, include_hidden=True)[:-1]):
            if rev["image"] != current["image"] or rev["env"] != current["env"]:
                return rev
        raise LabError(f"no earlier revision with a different spec for {workload}", 409)

    def set_env(self, workload: str, updates: dict[str, str], actor: str, cause: str) -> dict:
        current = self.store.latest_revision(workload)
        if current is None:
            raise LabError(f"no revisions for {workload}")
        env = dict(current["env"])
        for key, value in updates.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return self._apply_revision(workload, current["version"], current["image"], env, cause, actor, False, kind="config_change")

    # ================================================================== secrets
    def sync_secret(self, name: str, actor: str) -> dict:
        spec = SECRET_DEFS.get(name)
        if not spec:
            raise LabError(f"unknown secret {name}", 404)
        current = self.store.secret(name)
        results = []
        for workload, env_key in spec["consumers"].items():
            rev = self.store.latest_revision(workload)
            if rev and rev["env"].get(env_key) != current["value"]:
                results.append(self.set_env(workload, {env_key: current["value"]}, actor,
                                            f"sync secret {name} to v{current['version']}"))
        return {"secret": name, "version": current["version"], "redeployed": [r["workload"] for r in results]}

    def rotate_secret(self, name: str, actor: str) -> dict:
        spec = SECRET_DEFS.get(name)
        if not spec:
            raise LabError(f"unknown secret {name}", 404)
        new_value = pysecrets.token_urlsafe(24)
        if spec["kind"] == "database-password":
            self.db.set_role_password(spec["db_role"], new_value)
        elif spec["kind"] == "api-key":
            self.bank.set_state(add_key=new_value)
        version = self.store.add_secret_version(name, new_value, created_by=actor)
        self.store.add_change("secret_rotation", name, f"{name} rotated to v{version['version']}", actor,
                              {"version": version["version"]})
        synced = self.sync_secret(name, actor)
        return {"secret": name, "version": version["version"], "redeployed": synced["redeployed"]}

    # ================================================================== db remediation
    def terminate_session_dry_run(self, pid: int) -> dict:
        info = self.db.session_info(pid)
        if info is None:
            raise LabError(f"no session with pid {pid}", 404)
        allowed = not info["superuser"] and info["user"] not in PROTECTED_DB_USERS
        return {"session": info, "allowed": allowed,
                "effect": "terminates the backend; its open transaction is rolled back and its locks are released"}

    def terminate_session(self, pid: int) -> dict:
        check = self.terminate_session_dry_run(pid)
        if not check["allowed"]:
            raise LabError(f"refusing to terminate protected session {pid}", 403)
        return {"terminated": self.db.terminate_session(pid), "session": check["session"]}

    def create_index(self, name: str, table: str, columns: list[str]) -> dict:
        if (name, table) != (ORDERS_INDEX["name"], ORDERS_INDEX["table"]) and table not in ("orders", "payments", "inventory"):
            raise LabError("index target not allowlisted", 403)
        self.db.create_index(name, table, columns)
        return {"index": name, "table": table, "columns": columns, "exists": self.db.index_exists(name)}

    # ================================================================== fault injection
    def scenarios(self) -> dict:
        return {
            "scenarios": {k: {"title": v.get("title", k), "steps": v["steps"]} for k, v in (self.catalog.get("scenarios") or {}).items()},
            "noise": {k: {"title": v.get("title", k), "steps": v["steps"]} for k, v in (self.catalog.get("noise") or {}).items()},
        }

    def run_named(self, group: str, key: str) -> list[dict]:
        entry = (self.catalog.get(group) or {}).get(key)
        if entry is None:
            raise LabError(f"unknown {group[:-1] if group.endswith('s') else group} {key}", 404)
        return self.inject(entry["steps"])

    def inject(self, steps: list[dict]) -> list[dict]:
        results = []
        for step in steps:
            action = step["action"]
            actor = step.get("actor", "github-actions")
            if action == "deploy":
                results.append(self.deploy_release(step["workload"], step["version"], actor, step.get("cause")))
            elif action == "config":
                results.append(self.set_env(step["workload"], step["env"], actor, step.get("cause", "config change")))
            elif action == "stop":
                self.runtime.stop(step["workload"])
                results.append({"stopped": step["workload"]})
            elif action == "job":
                self.runtime.run_job(step["name"], self.settings.job_image,
                                     ["psql", self.settings.shop_db_job_dsn.replace("{app}", step["name"]),
                                      "-v", "ON_ERROR_STOP=1", "-c", step["sql"]],
                                     {}, self.settings.network)
                results.append({"job": step["name"]})
            elif action == "migration":
                if step.get("drop_index"):
                    self.db.drop_index(step["drop_index"])
                self.db.record_migration(step["id"], step["name"], actor)
                self.store.add_change("schema_migration", "shop-db", f"migration {step['name']} applied", actor,
                                      {"id": step["id"], "name": step["name"], "statement": step.get("statement", "")})
                results.append({"migration": step["name"]})
            elif action == "rotate_db_password":
                spec = SECRET_DEFS[step["secret"]]
                new_value = pysecrets.token_urlsafe(24)
                self.db.set_role_password(spec["db_role"], new_value)
                version = self.store.add_secret_version(step["secret"], new_value, created_by=actor)
                self.store.add_change("secret_rotation", step["secret"], f"{step['secret']} rotated to v{version['version']}",
                                      actor, {"version": version["version"], "consumers_notified": False})
                results.append({"rotated": step["secret"], "version": version["version"]})
            elif action == "expire_api_key":
                current = self.store.secret(step["secret"])
                expired_at = time.time() - 5
                self.bank.set_state(expire_key=current["value"])
                self.store.set_secret_expiry(step["secret"], current["version"], expired_at)
                results.append({"expired": step["secret"]})
            elif action == "toxic":
                self.toxiproxy.add_latency(step["proxy"], int(step["latency_ms"]), int(step.get("jitter_ms", 0)))
                results.append({"toxic": step["proxy"]})
            elif action == "bank":
                self.bank.set_state(**{k: v for k, v in step.items() if k not in ("action", "actor")})
                results.append({"bank": "updated"})
            elif action == "loadgen":
                self.loadgen.add_overlays(step["overlays"])
                results.append({"loadgen": step["overlays"]})
            elif action == "sleep":
                time.sleep(float(step["seconds"]))
            else:
                raise LabError(f"unknown injection action {action}")
        return results

    def reset(self) -> dict:
        report: dict[str, Any] = {}
        with self._lock:
            self._try(report, "loadgen", lambda: self.loadgen.set_overlays(self.settings.baseline_overlays))
            self._try(report, "bank", lambda: self.bank.set_state(
                latency_ms_min=250, latency_ms_max=650, decline_rate=0.10, rate_limit_rps=0.0,
                keys={self.store.secret_versions("bank-api-key")[0]["value"]: time.time() + 3650 * 86400}))
            self._try(report, "toxiproxy", lambda: self.toxiproxy.clear("shopdb_payment"))
            # A stopped datastore first: the job, secret and database steps below need shop-db.
            self._try(report, "datastores", self._start_datastores)
            self._try(report, "jobs", self._reset_jobs)
            self._try(report, "secrets", self._reset_secrets)
            self._try(report, "database", self._reset_database)
            self._try(report, "workloads", self._reset_workloads)
            report["healthy"] = self.wait_healthy(timeout=120)
        return report

    @staticmethod
    def _try(report: dict, key: str, fn) -> None:
        try:
            result = fn()
            report[key] = result if result is not None else "ok"
        except Exception as exc:
            log.exception("reset step %s failed", key)
            report[key] = f"error: {exc}"

    def _start_datastores(self) -> dict:
        started = {}
        for w in self.runtime.list_status():
            if w["kind"] == "datastore" and not w["running"] and not w.get("restarting"):
                self.runtime.start(w["name"])
                started[w["name"]] = "started"
        if started:
            deadline = time.time() + 90
            while time.time() < deadline and not self.db.accepts_connections():
                time.sleep(2)
        return started

    def _reset_jobs(self) -> str:
        for name in self.runtime.jobs():
            self.runtime.remove_job(name)
            self.db.terminate_app_sessions(name)
        return "ok"

    def _reset_secrets(self) -> str:
        for name, spec in SECRET_DEFS.items():
            first = self.store.secret_versions(name)[0]
            self.store.truncate_secret_versions(name, 1)
            self.store.set_secret_expiry(name, 1, None)
            if spec["kind"] == "database-password":
                self.db.set_role_password(spec["db_role"], first["value"])
        return "ok"

    def _reset_database(self) -> str:
        self.db.terminate_app_sessions("inventory-reconcile")
        self.db.ensure_job_grants()
        if not self.db.index_exists(ORDERS_INDEX["name"]):
            self.db.create_index(ORDERS_INDEX["name"], ORDERS_INDEX["table"], ORDERS_INDEX["columns"])
        self.db.delete_migrations_after(BASELINE_MIGRATION)
        self.db.reset_statement_stats()
        return "ok"

    def _reset_workloads(self) -> dict:
        actions = {}
        for workload in DEPLOYABLE:
            baseline = self.store.revision(workload, 1)
            current = self.runtime.current_spec(workload)  # what is really running (may differ after a direct rollback)
            if baseline and current and (baseline["image"] != current["image"] or baseline["env"] != current["env"]):
                # Visible like any rollout: the change feed must agree with what is running, or earlier releases
                # would look like they are still deployed.
                self._apply_revision(workload, baseline["version"], baseline["image"], dict(baseline["env"]),
                                     "restore baseline (revision 1)", "lab-reset", hidden=False, kind="rollback")
                actions[workload] = "redeployed"
        for w in self.runtime.list_status():
            if w["kind"] in ("service", "datastore") and not w["running"] and not w.get("restarting"):
                self.runtime.start(w["name"])
                actions[w["name"]] = "started"
        return actions

    def wait_healthy(self, timeout: float = 120) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            states = self.workloads()
            ok = all(w["running"] and w["health"] in (None, "healthy") for w in states if w["kind"] in ("service", "datastore"))
            if ok:
                try:
                    if httpx.get("http://gateway:8000/healthz", timeout=2).status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
            time.sleep(2)
        return False
