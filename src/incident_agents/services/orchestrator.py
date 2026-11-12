"""Orchestrator service: claims workflow runs (leases + heartbeat) and drives them with the Commander."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from ..domain.events import ev
from ..domain.models import IncidentStatus
from ..observability.metrics import ACTIVE_RUNS, RUN_CLAIMS
from ..orchestrator.commander import Commander
from .context import AppContext, build_planners, owner_id

log = logging.getLogger("incident_agents.orchestrator")
LEASE_SECONDS = 30
MAX_CLAIMS = 60


class LeaseLost(RuntimeError):
    pass


class OrchestratorService:
    def __init__(self, ctx: AppContext, planners: dict | None = None) -> None:
        self.ctx = ctx
        self.owner = owner_id("orchestrator")
        self.commander = Commander(ctx.store, ctx.runs, ctx.tasks, ctx.executions, ctx.notifier, ctx.settings,
                                   planners or build_planners(ctx.settings))
        self.active: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        log.info("orchestrator %s started", self.owner)
        try:
            while not self._stop.is_set():
                for incident_id, task in list(self.active.items()):
                    if task.done():
                        self.active.pop(incident_id, None)
                claimed = False
                while len(self.active) < self.ctx.settings.max_concurrent_incidents:
                    incident_id = await self.ctx.runs.claim(self.owner, LEASE_SECONDS)
                    if incident_id is None:
                        break
                    claimed = True
                    self.active[incident_id] = asyncio.create_task(self._drive(incident_id), name=f"drive-{incident_id}")
                ACTIVE_RUNS.set(len(self.active))
                if not claimed:
                    await self.ctx.notifier.wait("incident_agents_runs", "*", timeout=2.0)
        except asyncio.CancelledError:
            # hard stop (like a crash): drivers die with the process and keep their leases until they expire
            for task in self.active.values():
                task.cancel()
            raise
        await self.shutdown()

    async def shutdown(self) -> None:
        for incident_id, task in list(self.active.items()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            await self.ctx.runs.release(incident_id, self.owner)

    async def _heartbeat(self, incident_id: str) -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            if not await self.ctx.runs.heartbeat(incident_id, self.owner, LEASE_SECONDS):
                raise LeaseLost(incident_id)

    async def _drive(self, incident_id: str) -> None:
        async with self.ctx.pool.connection() as conn:
            row = await (await conn.execute("SELECT claims FROM workflow_runs WHERE incident_id=%s", (incident_id,))).fetchone()
        claims = row["claims"] if row else 0
        RUN_CLAIMS.labels(resumed=str(claims > 1).lower()).inc()
        if claims > MAX_CLAIMS:
            await self.ctx.store.append(incident_id, ev("status.changed", "orchestrator", to=IncidentStatus.FAILED.value,
                                                        failure="workflow could not make progress after repeated attempts"))
            await self.ctx.runs.finish(incident_id, self.owner)
            return
        if claims > 1:
            log.info("resuming %s (claim #%s)", incident_id, claims)
        heartbeat = asyncio.create_task(self._heartbeat(incident_id))
        driver = asyncio.create_task(self.commander.drive(incident_id, self.owner))
        try:
            done, _ = await asyncio.wait({heartbeat, driver}, return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in done:
                driver.cancel()
                log.warning("lost lease on %s", incident_id)
                return
            driver.result()
        except asyncio.CancelledError:
            driver.cancel()
            raise
        except Exception:
            log.exception("driving %s failed; releasing run", incident_id)
            await asyncio.sleep(3)
            await self.ctx.runs.release(incident_id, self.owner)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, LeaseLost):
                await heartbeat
