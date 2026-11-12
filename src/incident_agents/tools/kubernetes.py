"""Kubernetes runtime source for the agents (read-only ServiceAccount) and actions for the executor.

Workload state, events and rollout history come straight from the Kubernetes API; things that are not
Kubernetes objects (schema migrations, secret-rotation metadata, DB session dry-runs) still come from the
lab platform's read API.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from .sources import LabHttpSource, SourceUnavailable

KIND_LABEL = "incident-agents.lab/kind"
NAME_LABEL = "app.kubernetes.io/name"
REVISION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"
EVENT_TYPES = {"OOMKilling": "oom", "BackOff": "restart", "Killing": "kill", "Started": "start", "Unhealthy": "health_status",
               "ScalingReplicaSet": "deploy", "Failed": "die", "Pulled": "create"}

_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "K": 1e3, "M": 1e6, "G": 1e9}


def parse_quantity(value: str | None) -> float | None:
    if not value:
        return None
    m = re.fullmatch(r"([0-9.]+)([a-zA-Z]*)", str(value))
    if not m:
        return None
    number, unit = float(m.group(1)), m.group(2)
    if unit == "m":
        return number / 1000
    return number * _UNITS.get(unit, 1)


def _ts(dt: datetime | None) -> float | None:
    return dt.timestamp() if dt else None


def _env(container) -> dict[str, str]:
    out = {}
    for item in container.env or []:
        if item.value_from and item.value_from.secret_key_ref:
            ref = item.value_from.secret_key_ref
            out[item.name] = f"<secret:{ref.name}/{ref.key}>"
        elif item.value_from:
            out[item.name] = "<from-ref>"
        else:
            out[item.name] = item.value or ""
    return out


def _diff(old: dict | None, new: dict) -> dict:
    if not old:
        return {}
    out: dict[str, Any] = {}
    if old["image"] != new["image"]:
        out["image"] = [old["image"], new["image"]]
    keys = sorted(set(old["env"]) | set(new["env"]))
    env = {k: [old["env"].get(k), new["env"].get(k)] for k in keys if old["env"].get(k) != new["env"].get(k)}
    if env:
        out["env"] = env
    return out


class _Kube:
    def __init__(self, namespace: str) -> None:
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.ns = namespace
        self.apps = client.AppsV1Api()
        self.core = client.CoreV1Api()
        self.batch = client.BatchV1Api()

    async def call(self, fn, *args, **kwargs):
        from kubernetes.client.exceptions import ApiException

        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ApiException as exc:
            if exc.status and exc.status >= 500:
                raise SourceUnavailable(f"kubernetes API {exc.status}: {exc.reason}") from exc
            raise
        except OSError as exc:
            raise SourceUnavailable(f"kubernetes API unreachable: {exc}") from exc


class KubernetesLabSource:
    def __init__(self, namespace: str, lab: LabHttpSource | None = None) -> None:
        self.kube = _Kube(namespace)
        self.lab = lab

    # ---------------------------------------------------------------- workloads
    async def workloads(self) -> list[dict[str, Any]]:
        k = self.kube
        deployments = (await k.call(k.apps.list_namespaced_deployment, k.ns, label_selector=KIND_LABEL)).items
        pods = (await k.call(k.core.list_namespaced_pod, k.ns, label_selector=KIND_LABEL)).items
        jobs = (await k.call(k.batch.list_namespaced_job, k.ns, label_selector=f"{KIND_LABEL}=job")).items
        out = [self._deployment_status(d, [p for p in pods if (p.metadata.labels or {}).get(NAME_LABEL) == d.metadata.labels.get(NAME_LABEL)])
               for d in deployments if d.metadata.labels.get(KIND_LABEL) in ("service", "datastore")]
        for job in jobs:
            out.append({"name": job.metadata.labels.get(NAME_LABEL, job.metadata.name), "kind": "job", "running": bool(job.status.active),
                        "status": "running" if job.status.active else "completed", "started_at": job.status.start_time.isoformat() if job.status.start_time else None,
                        "image": job.spec.template.spec.containers[0].image, "restarting": False, "health": None, "restart_count": 0,
                        "version": None, "revision": None, "limits": {}, "last_termination": None})
        return sorted(out, key=lambda w: w["name"])

    def _deployment_status(self, d, pods) -> dict[str, Any]:
        container = d.spec.template.spec.containers[0]
        env = _env(container)
        replicas = d.spec.replicas or 0
        ready = d.status.ready_replicas or 0
        restart_count, last_term, crash_loop = 0, None, False
        for pod in pods:
            for cs in pod.status.container_statuses or []:
                restart_count += cs.restart_count or 0
                if cs.state and cs.state.waiting and cs.state.waiting.reason in ("CrashLoopBackOff", "CreateContainerConfigError", "ErrImagePull"):
                    crash_loop = True
                term = cs.last_state.terminated if cs.last_state else None
                if term and (last_term is None or (term.finished_at and _ts(term.finished_at) > (last_term["at"] or 0))):
                    last_term = {"at": _ts(term.finished_at), "exit_code": term.exit_code, "reason": term.reason}
        limits = (container.resources.limits or {}) if container.resources else {}
        status = "exited" if replicas == 0 else ("restarting" if crash_loop else ("running" if ready >= replicas else "starting"))
        return {
            "name": d.metadata.labels.get(NAME_LABEL, d.metadata.name), "kind": d.metadata.labels.get(KIND_LABEL, "service"),
            "container": d.metadata.name, "image": container.image, "version": env.get("APP_VERSION") or container.image.rsplit(":", 1)[-1],
            "revision": int((d.metadata.annotations or {}).get(REVISION, 0)) or None, "status": status, "running": replicas > 0 and ready > 0,
            "restarting": crash_loop, "health": "healthy" if ready >= replicas and replicas > 0 else ("unhealthy" if replicas else None),
            "restart_count": restart_count, "exit_code": (last_term or {}).get("exit_code"), "oom_killed": (last_term or {}).get("reason") == "OOMKilled",
            "replicas": replicas, "ready_replicas": ready,
            "limits": {"memory_bytes": parse_quantity(limits.get("memory")), "cpu_cores": parse_quantity(limits.get("cpu"))},
            "last_termination": last_term,
        }

    async def workload(self, name: str) -> dict[str, Any]:
        for w in await self.workloads():
            if w["name"] == name:
                return w
        raise KeyError(name)

    # ---------------------------------------------------------------- events
    async def events(self, since: datetime, until: datetime | None = None, workload: str | None = None) -> list[dict[str, Any]]:
        k = self.kube
        items = (await k.call(k.core.list_namespaced_event, k.ns)).items
        out = []
        for e in items:
            at = e.last_timestamp or e.event_time or e.first_timestamp
            if at is None or at < since or (until and at > until):
                continue
            obj = e.involved_object.name or ""
            name = re.sub(r"-[a-z0-9]{8,10}(-[a-z0-9]{5})?$", "", obj)
            if workload and name != workload:
                continue
            kind = EVENT_TYPES.get(e.reason or "")
            if kind is None:
                continue
            attributes = {"reason": e.reason, "message": (e.message or "")[:300], "count": e.count}
            if kind == "health_status":
                attributes["status"] = "unhealthy"
            out.append({"at": at.timestamp(), "workload": name, "type": kind, "attributes": attributes})
        return sorted(out, key=lambda e: e["at"])

    # ---------------------------------------------------------------- rollout history & changes
    async def history(self, workload: str) -> list[dict[str, Any]]:
        k = self.kube
        sets = (await k.call(k.apps.list_namespaced_replica_set, k.ns, label_selector=f"{NAME_LABEL}={workload}")).items
        revisions = []
        for rs in sets:
            rev = int((rs.metadata.annotations or {}).get(REVISION, 0))
            container = rs.spec.template.spec.containers[0]
            revisions.append({"workload": workload, "revision": rev, "image": container.image, "env": _env(container),
                              "version": _env(container).get("APP_VERSION") or container.image.rsplit(":", 1)[-1],
                              "change_cause": (rs.metadata.annotations or {}).get(CHANGE_CAUSE) or (rs.spec.template.metadata.annotations or {}).get(CHANGE_CAUSE, ""),
                              "deployed_by": "kubernetes", "deployed_at": rs.metadata.creation_timestamp.timestamp()})
        revisions.sort(key=lambda r: r["revision"])
        for i, r in enumerate(revisions):
            r["diff"] = _diff(revisions[i - 1] if i else None, r)
        return revisions

    async def changes(self, since: datetime, until: datetime | None = None) -> list[dict[str, Any]]:
        k = self.kube
        deployments = (await k.call(k.apps.list_namespaced_deployment, k.ns, label_selector=f"{KIND_LABEL}=service")).items
        out = []
        for d in deployments:
            name = d.metadata.labels.get(NAME_LABEL, d.metadata.name)
            history = await self.history(name)
            for i, r in enumerate(history[1:], start=1):
                if since.timestamp() <= r["deployed_at"] <= (until or datetime.now(UTC)).timestamp():
                    out.append({"at": r["deployed_at"], "kind": "deployment", "target": name, "actor": "kubernetes",
                                "summary": f"{name} {history[i - 1]['version']} -> {r['version']} (revision {r['revision']})",
                                "details": {"revision": r["revision"], "from_revision": history[i - 1]["revision"], "version": r["version"],
                                            "change_cause": r["change_cause"], "diff": r["diff"]}})
        if self.lab:
            out += [c for c in await self.lab.changes(since, until) if c["kind"] in ("schema_migration", "secret_rotation")]
        return sorted(out, key=lambda c: c["at"])

    async def secrets(self) -> list[dict[str, Any]]:
        return await self.lab.secrets() if self.lab else []

    async def dry_run_rollback(self, workload: str, to_revision: int | None = None) -> dict[str, Any]:
        history = await self.history(workload)
        if len(history) < 2:
            raise KeyError(f"no previous revision for {workload}")
        current = history[-1]
        target = next((r for r in reversed(history[:-1]) if (to_revision is None and (r["image"], r["env"]) != (current["image"], current["env"]))
                       or r["revision"] == to_revision), None)
        if target is None:
            raise KeyError(f"no rollback target for {workload}")
        return {"workload": workload, "current": current, "target": target, "diff": _diff(current, target)}

    async def dry_run_terminate(self, pid: int) -> dict[str, Any]:
        if not self.lab:
            raise KeyError("database dry-runs need the lab platform")
        return await self.lab.dry_run_terminate(pid)


class KubernetesActionBackend:
    """Executor backend in Kubernetes mode: rollout/restart/scale via the API (remediator ServiceAccount);
    database and secret actions are delegated to the lab platform's write API."""

    def __init__(self, namespace: str, lab_backend) -> None:
        self.kube = _Kube(namespace)
        self.lab = lab_backend

    async def execute(self, type_: str, target: str, params: dict[str, Any], key: str, approved_by: str) -> dict[str, Any]:
        k = self.kube
        stamp = datetime.now(UTC).isoformat()
        annotations = {"incident-agents.io/remediation": key, "incident-agents.io/approved-by": approved_by}
        if type_ == "rollback_deployment":
            source = KubernetesLabSource(k.ns)
            source.kube = k
            dry = await source.dry_run_rollback(target, params.get("to_revision"))
            rs = (await k.call(k.apps.list_namespaced_replica_set, k.ns, label_selector=f"{NAME_LABEL}={target}")).items
            template = next(r.spec.template for r in rs if int((r.metadata.annotations or {}).get(REVISION, 0)) == dry["target"]["revision"])
            template.metadata.labels.pop("pod-template-hash", None)
            template.metadata.annotations = {**(template.metadata.annotations or {}), CHANGE_CAUSE: f"Incident Response Agents rollback to revision {dry['target']['revision']}"}
            body = {"metadata": {"annotations": annotations}, "spec": {"template": template.to_dict()}}
            await k.call(k.apps.patch_namespaced_deployment, target, k.ns, body)
            return {"rolled_back_to": dry["target"]["revision"]}
        if type_ == "restart_workload":
            body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp, **annotations}}}}}
            await k.call(k.apps.patch_namespaced_deployment, target, k.ns, body)
            return {"restarted": target}
        if type_ == "start_workload":
            await k.call(k.apps.patch_namespaced_deployment_scale, target, k.ns, {"spec": {"replicas": int(params.get("replicas", 1))}})
            return {"scaled": target}
        return await self.lab.execute(type_, target, params, key, approved_by)
