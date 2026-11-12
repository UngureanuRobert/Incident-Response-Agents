"""Runtime Agent: workload state (containers or pods), restarts, OOM kills, stopped workloads, jobs."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from ..domain.models import IncidentState, TaskSpec
from ..tools.base import ToolContext
from .base import Agent, AgentReport

RECENT_BEFORE_ONSET_S = 120


def restarts_or_dies(counts: Counter) -> bool:
    return bool(counts.get("restart") or counts.get("die") or counts.get("oom"))


class RuntimeAgent(Agent):
    name = "runtime"

    async def _state(self, ctx: ToolContext, workload: str | None):
        lab = ctx.telemetry.lab
        since = ctx.onset - timedelta(minutes=10)
        if workload:
            workloads = [await ctx.call("runtime", "workload", {"name": workload}, lambda: lab.workload(workload),
                                        lambda w: {"status": w.get("status"), "restarts": w.get("restart_count")})]
        else:
            workloads = await ctx.call("runtime", "list_workloads", {}, lab.workloads, lambda ws: {"workloads": len(ws)})
        events = await ctx.call("runtime", "events", {"since": since.isoformat(), "workload": workload},
                                lambda: lab.events(since, None, workload), lambda es: {"events": len(es)})
        return workloads, events

    def _analyse(self, ctx: ToolContext, workloads: list[dict], events: list[dict]) -> AgentReport:
        report = AgentReport()
        per = {w["name"]: Counter() for w in workloads}
        older = {w["name"]: Counter() for w in workloads}
        last_die = {}
        recent_from = (ctx.onset - timedelta(seconds=RECENT_BEFORE_ONSET_S)).timestamp()
        for e in events:
            # only events around/after the onset count as symptoms; earlier ones are context
            bucket = per if e["at"] >= recent_from else older
            bucket.setdefault(e["workload"], Counter())[e["type"]] += 1
            if e["type"] == "die" and e["at"] >= recent_from:
                last_die[e["workload"]] = e
        healthy = []
        for w in workloads:
            name, counts = w["name"], per.get(w["name"], Counter())
            term = (last_die.get(name) or {}).get("attributes") or (
                w.get("last_termination") if (w.get("last_termination") or {}).get("at", 0) >= recent_from else None)
            restarts = counts.get("restart", 0)
            if w.get("kind") == "job":
                if w.get("running"):
                    report.evidence.append(self.evidence(
                        ctx, "job_running", name, f"one-off job '{name}' is running (started {w.get('started_at')}, image {w.get('image')})",
                        strength=0.6, job=name, started_at=w.get("started_at"), image=w.get("image")))
                continue
            if counts.get("oom", 0) or ((term or {}).get("reason") == "OOMKilled" and restarts_or_dies(counts)):
                report.evidence.append(self.evidence(
                    ctx, "oom_killed", name, f"{name} was OOM-killed {max(counts.get('oom', 0), 1)} time(s) (memory limit {round(((w.get('limits') or {}).get('memory_bytes') or 0) / 1048576)} MiB)",
                    strength=0.95, value=counts.get("oom", 0) or 1, unit="count", limits=w.get("limits")))
            if not w.get("running") and not w.get("restarting"):
                stopped_manually = counts.get("stop", 0) > 0 or counts.get("kill", 0) > 0
                report.evidence.append(self.evidence(
                    ctx, "container_stopped", name,
                    f"{name} is not running (state {w.get('status')}, exit code {w.get('exit_code')}, since {w.get('finished_at')})"
                    + (" after an explicit stop" if stopped_manually else ""),
                    strength=0.95, exit_code=w.get("exit_code"), stopped_manually=stopped_manually, state=w.get("status")))
            elif restarts > 0 or w.get("restarting"):
                reason = (term or {}).get("reason")
                report.evidence.append(self.evidence(
                    ctx, "container_restarting", name,
                    f"{name} restarted {restarts} time(s) since the incident window opened (last exit code {(term or {}).get('exit_code')}, reason {reason})",
                    strength=min(1.0, 0.6 + 0.1 * restarts), value=restarts, unit="restarts",
                    last_exit_code=(term or {}).get("exit_code"), last_reason=reason, revision=w.get("revision"), version=w.get("version")))
            elif w.get("health") == "unhealthy":
                report.evidence.append(self.evidence(ctx, "unhealthy", name, f"{name} healthcheck is failing", strength=0.7))
            else:
                healthy.append(f"{name}@{w.get('version') or '-'}")
        if healthy:
            report.evidence.append(self.evidence(
                ctx, "runtime_healthy", None, f"running and stable: {', '.join(healthy)}", polarity="normal", strength=0.6,
                workloads=healthy))
        report.data = {"workloads": workloads, "event_counts": {k: dict(v) for k, v in per.items()},
                       "earlier_event_counts": {k: dict(v) for k, v in older.items() if v}}
        anomalies = [e for e in report.evidence if e.polarity == "anomaly"]
        report.summary = "; ".join(e.summary for e in anomalies) or "all workloads running and stable"
        return report

    async def focus_workload_health(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        workloads, events = await self._state(ctx, None)
        return self._analyse(ctx, workloads, events)

    async def focus_workload_detail(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        workloads, events = await self._state(ctx, spec.service)
        report = self._analyse(ctx, workloads, events)
        report.data["events"] = events[-30:]
        return report
