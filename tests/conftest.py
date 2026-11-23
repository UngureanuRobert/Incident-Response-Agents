"""Shared fixtures. Integration tests need PostgreSQL: INCIDENT_AGENTS_TEST_DATABASE_URL (default: the compose incident-agents-db on :5433)."""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from incident_agents.domain.models import Evidence, IncidentState, utcnow


@pytest.fixture(scope="session")
def event_loop_policy():
    # psycopg's async mode cannot run on Windows' default Proactor loop
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


def _env_file() -> dict[str, str]:
    path = Path(__file__).resolve().parents[1] / ".env"
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    return out


def admin_url() -> str:
    if os.getenv("INCIDENT_AGENTS_TEST_DATABASE_URL"):
        return os.environ["INCIDENT_AGENTS_TEST_DATABASE_URL"]
    password = _env_file().get("INCIDENT_AGENTS_DB_PASSWORD", "incident-agents")
    return f"postgresql://incident_agents:{password}@127.0.0.1:5433/incident_agents"


@pytest.fixture
async def database_url():
    """A fresh, migrated database per test (created next to the configured one, dropped afterwards)."""
    import psycopg

    base = admin_url()
    name = f"incident_agents_test_{secrets.token_hex(4)}"
    try:
        conn = await psycopg.AsyncConnection.connect(base, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable for integration tests: {exc}")
    async with conn:
        await conn.execute(f"CREATE DATABASE {name}")
    url = base.rsplit("/", 1)[0] + f"/{name}"
    yield url
    async with await psycopg.AsyncConnection.connect(base, autocommit=True) as conn:
        await conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def make_state(**kw) -> IncidentState:
    now = utcnow()
    defaults = {"incident_id": "INC-TEST-0001", "title": "test", "start_time": now - timedelta(minutes=2)}
    defaults.update(kw)
    return IncidentState(**defaults)


def evidence(eid: str, signal: str, service: str | None, source: str = "metrics", strength: float = 0.8,
             polarity: str = "anomaly", **attributes) -> Evidence:
    return Evidence(id=eid, source=source, agent=source, signal=signal, service=service, summary=f"{signal} on {service}",
                    strength=strength, polarity=polarity, attributes=attributes)


def state_with(*items: Evidence, **kw) -> IncidentState:
    state = make_state(**kw)
    for e in items:
        state.evidence[e.id] = e
    state.next_evidence = len(items) + 1
    return state
