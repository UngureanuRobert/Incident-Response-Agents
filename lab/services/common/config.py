"""Environment configuration and release behaviours.

The running version comes from APP_VERSION, which is baked into each release image.
Release-specific behaviours (the "code" that differs between versions) are declared in
lab/releases.yaml so the lab platform and the services share one source of truth.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml


class ConfigError(RuntimeError):
    """Raised at startup when configuration is missing or invalid."""


def env_str(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise ConfigError(f"required environment variable {name} is not set")
    return value or ""


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid integer for {name}: {raw!r}") from exc


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid number for {name}: {raw!r}") from exc


def app_version() -> str:
    return os.getenv("APP_VERSION", "0.0.0")


@lru_cache(maxsize=1)
def _releases() -> dict:
    path = Path(os.getenv("RELEASES_FILE", Path(__file__).resolve().parents[2] / "releases.yaml"))
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def behaviors(service: str, version: str | None = None) -> set[str]:
    version = version or app_version()
    release = (_releases().get(service, {}).get("releases", {}) or {}).get(version, {}) or {}
    return set(release.get("behaviors", []) or [])


def has_behavior(service: str, name: str) -> bool:
    return name in behaviors(service)
