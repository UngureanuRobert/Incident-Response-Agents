"""Process wiring: database pool, notifier, stores/queues, telemetry sources and planners."""

from __future__ import annotations

import logging
import os
import socket
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from ..config import Settings
from ..db import Notifier, create_pool, migrate
from ..orchestrator.heuristic import HeuristicPlanner
from ..tools.base import Telemetry
from ..tools.sources import LabHttpSource, LokiSource, PostgresDiagSource, PrometheusSource, TempoSource
from ..workflow.queues import ExecutionQueue, RunQueue, TaskQueue
from ..workflow.store import EventStore

log = logging.getLogger("incident-agents")

CHANNELS = ["incident_agents_runs", "incident_agents_tasks", "incident_agents_tasks_new", "incident_agents_actions", "incident_agents_actions_new", "incident_agents_events"]


def owner_id(kind: str) -> str:
    return f"{kind}@{socket.gethostname()}:{os.getpid()}"


@dataclass
class AppContext:
    settings: Settings
    pool: AsyncConnectionPool
    notifier: Notifier
    store: EventStore
    runs: RunQueue
    tasks: TaskQueue
    executions: ExecutionQueue

    async def close(self) -> None:
        await self.notifier.stop()
        await self.pool.close()


async def build_context(settings: Settings, pool_size: int = 10, run_migrations: bool = True) -> AppContext:
    pool = await create_pool(settings.database_url, max_size=pool_size, name=settings.process_name)
    if run_migrations:
        await migrate(pool)
    notifier = Notifier(settings.database_url, CHANNELS)
    await notifier.start()
    return AppContext(settings, pool, notifier, EventStore(pool), RunQueue(pool), TaskQueue(pool), ExecutionQueue(pool))


def live_telemetry(settings: Settings) -> Telemetry:
    if settings.runtime_backend == "kubernetes":
        from ..tools.kubernetes import KubernetesLabSource

        lab = KubernetesLabSource(settings.kube_namespace, LabHttpSource(settings.lab_url, settings.lab_read_token))
    else:
        lab = LabHttpSource(settings.lab_url, settings.lab_read_token)
    return Telemetry(
        metrics=PrometheusSource(settings.prometheus_url),
        logs=LokiSource(settings.loki_url),
        traces=TempoSource(settings.tempo_url),
        lab=lab,
        database=PostgresDiagSource(settings.shop_db_monitor_dsn),
    )


def build_planners(settings: Settings) -> dict:
    heuristic = HeuristicPlanner(settings.conclude_confidence, settings.escalate_confidence, settings.min_independent_sources,
                                 max_observations=settings.max_observations, observe_after_s=settings.observe_after_seconds)
    planners: dict = {"heuristic": heuristic}
    if settings.llm_provider not in ("none", ""):
        try:
            from ..llm.planner import LLMPlanner
            from ..llm.providers import build_provider

            provider = build_provider(settings)
            planners["llm"] = LLMPlanner(provider, settings, heuristic, hybrid=False)
            planners["hybrid"] = LLMPlanner(provider, settings, heuristic, hybrid=True)
        except Exception as exc:  # noqa: BLE001 - run without LLM rather than not at all
            log.warning("LLM planner unavailable (%s); llm/hybrid incidents fall back to heuristic", exc)
    return planners


def build_agents(settings: Settings) -> dict:
    """Specialists in playbook mode, or wrapped in an LLM ReAct loop when INCIDENT_AGENTS_SPECIALIST_MODE=react."""
    from ..agents import REGISTRY

    if settings.specialist_mode != "react" or settings.llm_provider in ("none", ""):
        return dict(REGISTRY)
    try:
        from ..llm.providers import build_provider
        from ..llm.react import ReactAgent

        provider = build_provider(settings)
    except Exception as exc:  # noqa: BLE001
        log.warning("ReAct specialists unavailable (%s); using playbooks", exc)
        return dict(REGISTRY)
    return {name: (agent if name in ("remediation", "verification") else ReactAgent(agent, provider, settings))
            for name, agent in REGISTRY.items()}
