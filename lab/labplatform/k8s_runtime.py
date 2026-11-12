"""Kubernetes backend for the lab platform.

Deploy = patch the Deployment (real ReplicaSet revisions + change-cause), restart = rollout restart,
stop/start = scale 0/1, one-off jobs = batch/v1 Jobs, resource samples from metrics.k8s.io, restarts and
OOM kills from container statuses, runtime events from the Events API.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any

from .store import Store

log = logging.getLogger("labplatform.k8s")

NAME = "app.kubernetes.io/name"
KIND = "incident-agents.lab/kind"
REVISION = "incident-agents.lab/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"
VISIBLE = ("service", "datastore", "job")
EVENT_TYPES = {"OOMKilling": "oom", "BackOff": "restart", "Killing": "kill", "Started": "start", "Unhealthy": "health_status",
               "ScalingReplicaSet": "deploy", "Failed": "die"}
_UNITS = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "K": 1e3, "M": 1e6, "G": 1e9}


def quantity(value: str | None) -> float:
    if not value:
        return 0.0
    m = re.fullmatch(r"([0-9.]+)([a-zA-Z]*)", str(value))
    return float(m.group(1)) * _UNITS.get(m.group(2), 1) if m else 0.0


class KubernetesRuntime:
    supports_image_builds = False

    def __init__(self, store: Store, namespace: str) -> None:
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.client = client
        self.ns = namespace
        self.apps = client.AppsV1Api()
        self.core = client.CoreV1Api()
        self.batch = client.BatchV1Api()
        self.custom = client.CustomObjectsApi()
        self.store = store
        self._cpu: dict[str, tuple[float, float]] = {}
        self._restarts: dict[str, int] = {}
        self._oom_seen: dict[str, float] = {}
        self._stop = threading.Event()

    # ---------------------------------------------------------------- lookup
    def _workload_object(self, name: str):
        for lister in (self.apps.list_namespaced_deployment, self.apps.list_namespaced_stateful_set):
            items = lister(self.ns, label_selector=f"{NAME}={name}").items
            if items:
                return items[0]
        return None

    def _pods(self, name: str):
        return self.core.list_namespaced_pod(self.ns, label_selector=f"{NAME}={name}").items

    @staticmethod
    def _literal_env(container) -> dict[str, str]:
        return {e.name: e.value or "" for e in container.env or [] if e.value_from is None}

    def current_spec(self, workload: str) -> dict[str, Any] | None:
        obj = self._workload_object(workload)
        if obj is None:
            return None
        container = obj.spec.template.spec.containers[0]
        env = self._literal_env(container)
        return {"image": container.image, "env": env, "version": env.get("APP_VERSION") or container.image.rsplit(":", 1)[-1],
                "managed": REVISION in (obj.metadata.annotations or {})}

    # ---------------------------------------------------------------- status
    def _status(self, obj, pods) -> dict[str, Any]:
        labels = obj.metadata.labels or {}
        container = obj.spec.template.spec.containers[0]
        replicas = obj.spec.replicas or 0
        ready = obj.status.ready_replicas or 0
        restart_count, last_term, crash_loop, started = 0, None, False, None
        for pod in pods:
            for cs in pod.status.container_statuses or []:
                restart_count += cs.restart_count or 0
                if cs.state and cs.state.waiting and cs.state.waiting.reason in ("CrashLoopBackOff", "CreateContainerConfigError"):
                    crash_loop = True
                if cs.state and cs.state.running:
                    started = cs.state.running.started_at
                term = cs.last_state.terminated if cs.last_state else None
                if term and term.finished_at and (last_term is None or term.finished_at.timestamp() > last_term["at"]):
                    last_term = {"at": term.finished_at.timestamp(), "exit_code": term.exit_code, "reason": term.reason}
        limits = (container.resources.limits or {}) if container.resources else {}
        env = self._literal_env(container)
        status = "exited" if replicas == 0 else ("restarting" if crash_loop else ("running" if ready >= replicas else "starting"))
        annotations = obj.metadata.annotations or {}
        return {
            "name": labels.get(NAME, obj.metadata.name), "kind": labels.get(KIND, "service"), "container": obj.metadata.name,
            "image": container.image, "version": env.get("APP_VERSION") or container.image.rsplit(":", 1)[-1],
            "revision": int(annotations[REVISION]) if annotations.get(REVISION, "").isdigit() else None,
            "status": status, "running": replicas > 0 and ready > 0, "restarting": crash_loop,
            "health": ("healthy" if ready >= replicas else "unhealthy") if replicas else None,
            "restart_count": restart_count, "exit_code": (last_term or {}).get("exit_code"),
            "oom_killed": (last_term or {}).get("reason") == "OOMKilled",
            "started_at": started.isoformat() if started else None, "finished_at": None,
            "created_at": obj.metadata.creation_timestamp.isoformat() if obj.metadata.creation_timestamp else None,
            "limits": {"memory_bytes": quantity(limits.get("memory")) or None, "cpu_cores": quantity(limits.get("cpu")) or None},
            "last_termination": last_term,
        }

    def list_status(self) -> list[dict[str, Any]]:
        objects = [*self.apps.list_namespaced_deployment(self.ns, label_selector=KIND).items,
                   *self.apps.list_namespaced_stateful_set(self.ns, label_selector=KIND).items]
        pods = self.core.list_namespaced_pod(self.ns, label_selector=KIND).items
        out = []
        for obj in objects:
            name = (obj.metadata.labels or {}).get(NAME)
            if (obj.metadata.labels or {}).get(KIND) in ("service", "datastore"):
                out.append(self._status(obj, [p for p in pods if (p.metadata.labels or {}).get(NAME) == name]))
        for job in self.batch.list_namespaced_job(self.ns, label_selector=f"{KIND}=job").items:
            out.append({"name": job.metadata.labels.get(NAME, job.metadata.name), "kind": "job", "container": job.metadata.name,
                        "image": job.spec.template.spec.containers[0].image, "version": None, "revision": None,
                        "status": "running" if job.status.active else "completed", "running": bool(job.status.active), "restarting": False,
                        "health": None, "restart_count": 0, "exit_code": None, "oom_killed": False,
                        "started_at": job.status.start_time.isoformat() if job.status.start_time else None, "finished_at": None,
                        "created_at": job.metadata.creation_timestamp.isoformat(), "limits": {}, "last_termination": None})
        return out

    def status(self, workload: str) -> dict[str, Any] | None:
        return next((s for s in self.list_status() if s["name"] == workload), None)

    # ---------------------------------------------------------------- actions
    def deploy(self, workload: str, image: str, env: dict[str, str], revision: int) -> str:
        obj = self.apps.read_namespaced_deployment(workload, self.ns)
        container = obj.spec.template.spec.containers[0]
        kept = [e.to_dict() for e in container.env or [] if e.value_from is not None and e.name not in env]
        new_env = [{"name": k, "value": v} for k, v in sorted(env.items())] + [
            {"name": e["name"], "valueFrom": self.client.ApiClient().sanitize_for_serialization(
                next(x for x in container.env if x.name == e["name"]).value_from)} for e in kept]
        cause = f"incident-agents lab platform revision {revision}"
        body = {
            "metadata": {"annotations": {REVISION: str(revision)}},
            "spec": {"template": {"metadata": {"annotations": {CHANGE_CAUSE: cause}},
                                  "spec": {"containers": [{"name": container.name, "image": image, "env": new_env}]}}},
        }
        self.apps.patch_namespaced_deployment(workload, self.ns, body)
        return obj.metadata.uid

    def restart(self, workload: str) -> None:
        stamp = datetime.now(UTC).isoformat()
        self.apps.patch_namespaced_deployment(workload, self.ns, {"spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": stamp}}}}})

    def _scale(self, workload: str, replicas: int) -> None:
        obj = self._workload_object(workload)
        if obj is None:
            raise KeyError(workload)
        body = {"spec": {"replicas": replicas}}
        if obj.kind == "StatefulSet" or isinstance(obj, self.client.V1StatefulSet):
            self.apps.patch_namespaced_stateful_set_scale(obj.metadata.name, self.ns, body)
        else:
            self.apps.patch_namespaced_deployment_scale(obj.metadata.name, self.ns, body)

    def start(self, workload: str) -> None:
        self._scale(workload, 1)

    def stop(self, workload: str, timeout: int = 5) -> None:
        self._scale(workload, 0)

    def run_job(self, name: str, image: str, command: list[str], env: dict[str, str], network: str,
                extra_labels: dict[str, str] | None = None) -> str:
        self.remove_job(name)
        labels = {NAME: name, KIND: "job", "incident-agents.env": "lab", "incident-agents.service": name, **(extra_labels or {})}
        job = {
            "apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": f"incident-agents-job-{name}", "labels": labels},
            "spec": {"backoffLimit": 0, "template": {"metadata": {"labels": labels}, "spec": {
                "restartPolicy": "Never",
                "containers": [{"name": "job", "image": image, "command": command,
                                "env": [{"name": k, "value": v} for k, v in env.items()],
                                "resources": {"limits": {"memory": "128Mi", "cpu": "250m"}}}]}}},
        }
        created = self.batch.create_namespaced_job(self.ns, job)
        self.store.add_event(name, "start", {"kind": "job", "image": image})
        return created.metadata.uid

    def remove_job(self, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        try:
            self.batch.delete_namespaced_job(f"incident-agents-job-{name}", self.ns, propagation_policy="Background")
        except ApiException as exc:
            if exc.status != 404:
                raise
        for _ in range(20):
            if not self.core.list_namespaced_pod(self.ns, label_selector=f"{NAME}={name},{KIND}=job").items:
                break
            time.sleep(0.5)

    def jobs(self) -> list[str]:
        return [j.metadata.labels.get(NAME) for j in self.batch.list_namespaced_job(self.ns, label_selector=f"{KIND}=job").items]

    # ---------------------------------------------------------------- metrics + events
    def sample(self, workload: dict[str, Any]) -> dict[str, Any]:
        name = workload["name"]
        out = {"running": 1.0 if workload["running"] else 0.0, "healthy": {"healthy": 1.0, "unhealthy": 0.0}.get(workload.get("health"), -1.0),
               "memory_limit": float((workload.get("limits") or {}).get("memory_bytes") or 0),
               "cpu_limit": float((workload.get("limits") or {}).get("cpu_cores") or 0), "kind": workload["kind"],
               "cpu_seconds": None, "memory_working_set": None}
        previous = self._restarts.get(name)
        if previous is not None and workload["restart_count"] > previous:
            self.store.incr(name, "restarts", workload["restart_count"] - previous)
            self.store.add_event(name, "restart", {"count": workload["restart_count"]})
        self._restarts[name] = workload["restart_count"]
        term = workload.get("last_termination")
        if term and term.get("reason") == "OOMKilled" and term["at"] > self._oom_seen.get(name, 0):
            if name in self._oom_seen:
                self.store.incr(name, "oom_events")
                self.store.add_event(name, "oom", {"exit_code": term.get("exit_code")}, at=term["at"])
            self._oom_seen[name] = term["at"]
        try:
            metrics = self.custom.list_namespaced_custom_object("metrics.k8s.io", "v1beta1", self.ns, "pods", label_selector=f"{NAME}={name}")
        except Exception:  # noqa: BLE001 - metrics-server may be absent
            return out
        cpu = mem = 0.0
        for pod in metrics.get("items", []):
            for c in pod.get("containers", []):
                cpu += quantity(c["usage"].get("cpu"))
                mem += quantity(c["usage"].get("memory"))
        now = time.time()
        last_t, total = self._cpu.get(name, (now, 0.0))
        total += cpu * max(now - last_t, 0.0)  # integrate usage into a cumulative counter, like cAdvisor
        self._cpu[name] = (now, total)
        out["cpu_seconds"] = total
        out["memory_working_set"] = mem
        return out

    def watch_events(self) -> None:
        from kubernetes import watch

        while not self._stop.is_set():
            try:
                w = watch.Watch()
                for item in w.stream(self.core.list_namespaced_event, self.ns, timeout_seconds=300):
                    if self._stop.is_set():
                        break
                    e = item["object"]
                    kind = EVENT_TYPES.get(e.reason or "")
                    if kind is None or item["type"] != "ADDED":
                        continue
                    name = re.sub(r"-[a-z0-9]{8,10}(-[a-z0-9]{5})?$|-\d+$", "", e.involved_object.name or "")
                    at = (e.last_timestamp or e.event_time or e.first_timestamp)
                    attrs = {"reason": e.reason, "message": (e.message or "")[:300]}
                    if kind == "health_status":
                        attrs["status"] = "unhealthy"
                    self.store.add_event(name, kind, attrs, at=at.timestamp() if at else None)
            except Exception as exc:  # noqa: BLE001
                log.warning("event watch interrupted: %s", exc)
                time.sleep(2)

    # ---------------------------------------------------------------- unsupported in Kubernetes
    def image_id(self, image: str) -> str | None:
        return None

    def release_base_id(self, tag: str) -> str | None:
        return None

    def build_release_image(self, base_image: str, tag: str, version: str, notes: str) -> None:
        raise NotImplementedError("release images are built and pushed by CI in Kubernetes mode")

    def close(self) -> None:
        self._stop.set()
