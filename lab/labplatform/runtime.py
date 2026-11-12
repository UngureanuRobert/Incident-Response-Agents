"""Runtime contract the lab controller relies on (implemented for Docker and Kubernetes)."""

from __future__ import annotations

from typing import Any, Protocol


class Runtime(Protocol):
    supports_image_builds: bool

    def current_spec(self, workload: str) -> dict[str, Any] | None:
        """{"image", "env" (deployment-level), "version", "managed" (deployed by the platform)}."""

    def list_status(self) -> list[dict[str, Any]]:
        """Status of every agent-visible workload (services, datastores, jobs)."""

    def status(self, workload: str) -> dict[str, Any] | None: ...

    def deploy(self, workload: str, image: str, env: dict[str, str], revision: int) -> str: ...

    def restart(self, workload: str) -> None: ...

    def start(self, workload: str) -> None: ...

    def stop(self, workload: str, timeout: int = 5) -> None: ...

    def run_job(self, name: str, image: str, command: list[str], env: dict[str, str], network: str,
                extra_labels: dict[str, str] | None = None) -> str: ...

    def remove_job(self, name: str) -> None: ...

    def jobs(self) -> list[str]: ...

    def sample(self, workload: dict[str, Any]) -> dict[str, Any]:
        """Resource sample: running, healthy, cpu_seconds (cumulative), memory_working_set, limits, kind."""

    def watch_events(self) -> None:
        """Blocking loop that records runtime events (start/die/oom/restart/...) into the store."""

    # image builds (Docker only)
    def image_id(self, image: str) -> str | None: ...

    def release_base_id(self, tag: str) -> str | None: ...

    def build_release_image(self, base_image: str, tag: str, version: str, notes: str) -> None: ...

    def close(self) -> None: ...
