"""Docker Engine backend for the lab platform.

Implements Kubernetes-like primitives over plain containers: deploy (surge-first rollout of a
revision spec), restart, start/stop, one-off jobs, runtime status and an event watcher that
derives restarts and OOM kills from the Docker event stream.

Deploys behave like a single-replica rolling update with maxSurge=1: the new container starts
next to the old one (same network aliases, so Docker DNS spreads calls across both), the old one
is retired once the new one reports healthy, so a good release causes no outage. A release that
never becomes healthy within READY_DEADLINE_S still replaces the old container (the lab has no
replica to keep serving), which is how a broken release turns into an outage.
"""

from __future__ import annotations

import io
import logging
import re
import threading
import time
from typing import Any

import docker
from docker.errors import APIError, ImageNotFound, NotFound

from .store import Store

log = logging.getLogger("labplatform.docker")

LABEL_WORKLOAD = "incident-agents.lab.workload"
LABEL_KIND = "incident-agents.lab.kind"
LABEL_REVISION = "incident-agents.lab.revision"
VISIBLE_KINDS = {"service", "datastore", "job"}

HOST_CONFIG_KEYS = (
    "NetworkMode", "RestartPolicy", "Memory", "MemorySwap", "MemoryReservation", "NanoCpus", "CpuShares",
    "PidsLimit", "LogConfig", "PortBindings", "Init", "CapAdd", "CapDrop", "ExtraHosts", "Tmpfs", "ShmSize",
    "SecurityOpt", "ReadonlyRootfs", "Ulimits", "Dns", "DnsOptions", "DnsSearch", "GroupAdd", "OomKillDisable",
)
_SHORT_ID = re.compile(r"^[0-9a-f]{12}$")
READY_DEADLINE_S = 40.0


class DockerRuntime:
    def __init__(self, store: Store) -> None:
        self.client = docker.from_env(timeout=60)
        self.api = self.client.api
        self.store = store
        self._lock = threading.RLock()
        self._last_die: dict[str, dict] = {}
        self._oom_at: dict[str, float] = {}
        self._stopped: set[str] = set()
        self._stop = threading.Event()

    # ------------------------------------------------------------------ discovery
    def containers(self, include_hidden: bool = False) -> list[dict]:
        items = self.api.containers(all=True, filters={"label": LABEL_WORKLOAD})
        items.sort(key=lambda c: c["Created"], reverse=True)
        out, seen = [], set()
        for c in items:
            kind = c["Labels"].get(LABEL_KIND, "service")
            if not include_hidden and kind not in VISIBLE_KINDS:
                continue
            workload = c["Labels"].get(LABEL_WORKLOAD)
            if workload in seen:
                continue  # a container being retired by a rollout
            seen.add(workload)
            out.append(c)
        return out

    def find(self, workload: str) -> dict | None:
        items = self.api.containers(all=True, filters={"label": f"{LABEL_WORKLOAD}={workload}"})
        if not items:
            return None
        items.sort(key=lambda c: c["Created"], reverse=True)
        return self.api.inspect_container(items[0]["Id"])

    def image_env(self, image: str) -> dict[str, str]:
        try:
            info = self.api.inspect_image(image)
        except ImageNotFound:
            return {}
        return _env_to_dict(info["Config"].get("Env") or [])

    def container_spec_env(self, inspect: dict) -> dict[str, str]:
        """Container-level env (what a deployment sets), excluding values inherited from the image."""
        env = _env_to_dict(inspect["Config"].get("Env") or [])
        image_env = self.image_env(inspect["Config"]["Image"])
        return {k: v for k, v in env.items() if image_env.get(k) != v}

    def image_exists(self, image: str) -> bool:
        try:
            self.api.inspect_image(image)
            return True
        except ImageNotFound:
            return False

    def image_id(self, image: str) -> str | None:
        try:
            return self.api.inspect_image(image)["Id"]
        except ImageNotFound:
            return None

    def release_base_id(self, tag: str) -> str | None:
        """Id of the base image a release tag was built from (stale release images get rebuilt)."""
        try:
            labels = self.api.inspect_image(tag)["Config"].get("Labels") or {}
        except ImageNotFound:
            return None
        return labels.get("org.incident_agents.base-image-id")

    def build_release_image(self, base_image: str, tag: str, version: str, notes: str) -> None:
        base_id = self.image_id(base_image)
        dockerfile = (
            f"FROM {base_image}\n"
            f"ENV APP_VERSION={version}\n"
            f'LABEL org.opencontainers.image.version="{version}" org.opencontainers.image.description="{notes}" '
            f'org.incident_agents.base-image-id="{base_id}"\n'
        )
        self.client.images.build(fileobj=io.BytesIO(dockerfile.encode()), tag=tag, rm=True, pull=False)

    # ------------------------------------------------------------------ runtime-neutral interface
    supports_image_builds = True

    def current_spec(self, workload: str) -> dict[str, Any] | None:
        inspect = self.find(workload)
        if inspect is None:
            return None
        image = inspect["Config"]["Image"]
        return {"image": image, "env": self.container_spec_env(inspect),
                "version": self.image_env(image).get("APP_VERSION", "unknown"),
                "managed": (inspect["Config"].get("Labels") or {}).get(LABEL_REVISION) is not None}

    def list_status(self) -> list[dict[str, Any]]:
        return [self.workload_status(self.api.inspect_container(c["Id"])) for c in self.containers()]

    def status(self, workload: str) -> dict[str, Any] | None:
        inspect = self.find(workload)
        if inspect is None or (inspect["Config"].get("Labels") or {}).get(LABEL_KIND) not in VISIBLE_KINDS:
            return None
        return self.workload_status(inspect)

    def jobs(self) -> list[str]:
        return [c["Labels"][LABEL_WORKLOAD] for c in self.containers() if c["Labels"].get(LABEL_KIND) == "job"]

    def sample(self, workload: dict[str, Any]) -> dict[str, Any]:
        """Point-in-time resource sample for the container exporter."""
        inspect = self.find(workload["name"])
        if inspect is None:
            return {}
        state, host = inspect["State"], inspect["HostConfig"]
        out = {"running": 1.0 if state.get("Running") else 0.0,
               "healthy": {"healthy": 1.0, "unhealthy": 0.0}.get((state.get("Health") or {}).get("Status"), -1.0),
               "memory_limit": float(host.get("Memory") or 0), "cpu_limit": float(host.get("NanoCpus") or 0) / 1e9,
               "kind": (inspect["Config"].get("Labels") or {}).get(LABEL_KIND, "service"), "cpu_seconds": None, "memory_working_set": None}
        if state.get("Running"):
            stats = self.stats(inspect["Id"])
            if stats:
                cpu = ((stats.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage")
                if cpu is not None:
                    out["cpu_seconds"] = cpu / 1e9
                mem = stats.get("memory_stats") or {}
                if mem.get("usage") is not None:
                    out["memory_working_set"] = float(max(mem["usage"] - (mem.get("stats") or {}).get("inactive_file", 0), 0))
        return out

    # ------------------------------------------------------------------ status
    def workload_status(self, inspect: dict) -> dict[str, Any]:
        state = inspect["State"]
        labels = inspect["Config"].get("Labels") or {}
        env = _env_to_dict(inspect["Config"].get("Env") or [])
        host = inspect["HostConfig"]
        workload = labels.get(LABEL_WORKLOAD)
        health = (state.get("Health") or {}).get("Status")
        return {
            "name": workload,
            "kind": labels.get(LABEL_KIND, "service"),
            "container": inspect["Name"].lstrip("/"),
            "image": inspect["Config"]["Image"],
            "version": env.get("APP_VERSION"),
            "revision": int(labels[LABEL_REVISION]) if labels.get(LABEL_REVISION, "").isdigit() else None,
            "status": state.get("Status"),
            "running": bool(state.get("Running")),
            "restarting": bool(state.get("Restarting")),
            "health": health,
            "restart_count": inspect.get("RestartCount", 0),
            "exit_code": state.get("ExitCode"),
            "oom_killed": bool(state.get("OOMKilled")),
            "started_at": state.get("StartedAt"),
            "finished_at": state.get("FinishedAt") if not state.get("Running") else None,
            "created_at": inspect.get("Created"),
            "limits": {
                "memory_bytes": host.get("Memory") or None,
                "cpu_cores": (host.get("NanoCpus") or 0) / 1e9 or None,
            },
            "last_termination": self.last_termination(workload, inspect["Id"]),
        }

    def last_termination(self, workload: str | None, container_id: str) -> dict | None:
        """Last termination of the *current* container (like a pod's lastState.terminated)."""
        if not workload:
            return None
        events = self.store.events(time.time() - 3600, workload=workload, limit=200)
        dies = [e for e in events if e["type"] == "die" and e["attributes"].get("container_id") == container_id[:12]]
        if not dies:
            return None
        last = dies[-1]
        return {"at": last["at"], "exit_code": last["attributes"].get("exit_code"), "reason": last["attributes"].get("reason")}

    # ------------------------------------------------------------------ actions
    def deploy(self, workload: str, image: str, env: dict[str, str], revision: int) -> str:
        """Roll the workload to a new image/env, keeping networks, limits and labels (surge first, see module doc)."""
        with self._lock:
            old = self.find(workload)
            if old is None:
                raise RuntimeError(f"workload {workload} has no container to replace")
            name = old["Name"].lstrip("/")
            cfg = old["Config"]
            networks = old["NetworkSettings"]["Networks"] or {}
            labels = dict(cfg.get("Labels") or {})
            labels[LABEL_REVISION] = str(revision)
            host_config = {k: old["HostConfig"][k] for k in HOST_CONFIG_KEYS if old["HostConfig"].get(k) is not None}
            if old["HostConfig"].get("Mounts"):
                host_config["Mounts"] = old["HostConfig"]["Mounts"]
            elif old["HostConfig"].get("Binds"):
                host_config["Binds"] = old["HostConfig"]["Binds"]
            net_items = list(networks.items())
            aliases = {net: [a for a in (data.get("Aliases") or []) if not _SHORT_ID.match(a)] or [workload]
                       for net, data in net_items}
            # Host port bindings cannot be shared, and a stopped container has nothing to hand over: recreate.
            surge = bool(old["State"].get("Running")) and not any(old["HostConfig"].get("PortBindings") or {})
            if surge:
                self.api.rename(old["Id"], f"{name}-retiring-r{revision}")
            else:
                self._retire(old["Id"])
            primary_net = net_items[0][0] if net_items else None
            networking = None
            if primary_net:
                networking = self.api.create_networking_config({
                    primary_net: self.api.create_endpoint_config(aliases=aliases[primary_net])
                })
            try:
                created = self.api.create_container(
                    image=image,
                    name=name,
                    environment=[f"{k}={v}" for k, v in sorted(env.items())],
                    labels=labels,
                    command=cfg.get("Cmd"),
                    entrypoint=cfg.get("Entrypoint"),
                    working_dir=cfg.get("WorkingDir") or None,
                    healthcheck=cfg.get("Healthcheck"),
                    host_config=host_config,
                    networking_config=networking,
                    stop_signal=cfg.get("StopSignal"),
                    ports=list((cfg.get("ExposedPorts") or {}).keys()) or None,
                )
            except APIError:
                if surge:  # keep serving from the old container
                    self.api.rename(old["Id"], name)
                raise
            for net, _ in net_items[1:]:
                self.api.connect_container_to_network(created["Id"], net, aliases=aliases[net])
            self.api.start(created["Id"])
            if surge:
                ready = self._wait_ready(created["Id"], READY_DEADLINE_S)
                if not ready:
                    log.warning("%s revision %s not healthy after %.0fs; retiring the old container anyway", workload, revision,
                                READY_DEADLINE_S)
                self._retire(old["Id"])
            return created["Id"]

    def _wait_ready(self, container_id: str, deadline_s: float) -> bool:
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            try:
                state = self.api.inspect_container(container_id)["State"]
            except NotFound:
                return False
            health = (state.get("Health") or {}).get("Status")
            if state.get("Running") and health in (None, "healthy"):
                if health is None:
                    time.sleep(2)  # no healthcheck: give the process a moment to bind
                return True
            if state.get("Status") == "exited" and not state.get("Restarting"):
                return False
            time.sleep(0.5)
        return False

    def _retire(self, container_id: str) -> None:
        self._stopped.add(container_id)
        try:
            self.api.stop(container_id, timeout=10)  # SIGTERM: in-flight requests drain
        except (APIError, NotFound):
            pass
        try:
            self.api.remove_container(container_id, force=True)
        except NotFound:
            pass

    def restart(self, workload: str) -> None:
        inspect = self.find(workload)
        if inspect is None:
            raise NotFound(f"workload {workload} not found")
        self.api.restart(inspect["Id"], timeout=5)

    def start(self, workload: str) -> None:
        inspect = self.find(workload)
        if inspect is None:
            raise NotFound(f"workload {workload} not found")
        self.api.start(inspect["Id"])

    def stop(self, workload: str, timeout: int = 5) -> None:
        inspect = self.find(workload)
        if inspect is None:
            raise NotFound(f"workload {workload} not found")
        self.api.stop(inspect["Id"], timeout=timeout)

    def run_job(self, name: str, image: str, command: list[str], env: dict[str, str], network: str,
                extra_labels: dict[str, str] | None = None) -> str:
        self.remove_job(name)
        labels = {LABEL_WORKLOAD: name, LABEL_KIND: "job", "incident-agents.lab.job": "true", **(extra_labels or {})}
        created = self.api.create_container(
            image=image, name=f"incident-agents-job-{name}", command=command,
            environment=[f"{k}={v}" for k, v in env.items()], labels=labels,
            host_config=self.api.create_host_config(network_mode=network, mem_limit="128m"),
        )
        self.api.start(created["Id"])
        return created["Id"]

    def remove_job(self, name: str) -> None:
        for c in self.api.containers(all=True, filters={"label": f"{LABEL_WORKLOAD}={name}"}):
            if c["Labels"].get(LABEL_KIND) == "job":
                self.api.remove_container(c["Id"], force=True)

    def stats(self, container_id: str) -> dict | None:
        try:
            return self.api.stats(container_id, stream=False, one_shot=True)
        except (APIError, NotFound):
            return None

    # ------------------------------------------------------------------ event watcher
    def watch_events(self) -> None:
        while not self._stop.is_set():
            try:
                stream = self.client.events(decode=True, filters={"type": "container", "label": LABEL_WORKLOAD})
                for event in stream:
                    if self._stop.is_set():
                        break
                    self._handle_event(event)
            except Exception as exc:  # noqa: BLE001 - reconnect on daemon hiccups
                log.warning("docker event stream interrupted: %s", exc)
                time.sleep(2)

    def _handle_event(self, event: dict) -> None:
        action = event.get("Action", "")
        if action.startswith("exec_") or action in ("attach", "resize", "top", "copy", "export", "commit"):
            return
        attrs = (event.get("Actor") or {}).get("Attributes") or {}
        workload = attrs.get(LABEL_WORKLOAD)
        if not workload:
            return
        cid = (event.get("Actor") or {}).get("ID") or event.get("id", "")
        at = event.get("timeNano", time.time_ns()) / 1e9
        kind = attrs.get(LABEL_KIND, "service")
        if action == "oom":
            self._oom_at[cid] = at
            self.store.incr(workload, "oom_events")
            self.store.add_event(workload, "oom", {"container": attrs.get("name")}, at=at)
            return
        if action == "die":
            exit_code = int(attrs.get("exitCode", "0") or 0)
            oom = cid in self._oom_at and at - self._oom_at[cid] < 5
            reason = "OOMKilled" if oom else ("Completed" if exit_code == 0 else ("Killed" if exit_code == 137 else "Error"))
            self._last_die[cid] = {"at": at, "exit_code": exit_code}
            self.store.add_event(workload, "die", {"exit_code": exit_code, "reason": reason, "image": attrs.get("image"),
                                                   "container_id": cid[:12]}, at=at)
            return
        if action == "start":
            if cid in self._last_die and cid not in self._stopped:
                self.store.incr(workload, "restarts")
                self.store.add_event(workload, "restart", {"image": attrs.get("image"), "kind": kind}, at=at)
            else:
                self.store.add_event(workload, "start", {"image": attrs.get("image"), "kind": kind}, at=at)
            self._last_die.pop(cid, None)
            self._stopped.discard(cid)  # later crashes of this container count as restarts again
            return
        if action.startswith("health_status"):
            status = action.split(":", 1)[1].strip() if ":" in action else attrs.get("health_status", "")
            self.store.add_event(workload, "health_status", {"status": status}, at=at)
            return
        if action in ("stop", "kill"):
            self._stopped.add(cid)
        if action in ("stop", "kill", "create", "destroy"):
            details = {"image": attrs.get("image")}
            if action == "kill":
                details["signal"] = attrs.get("signal")
            self.store.add_event(workload, action, details, at=at)

    def close(self) -> None:
        self._stop.set()


def _env_to_dict(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        key, _, value = item.partition("=")
        out[key] = value
    return out
