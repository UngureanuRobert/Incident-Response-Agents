"""Verification Agent: after remediation, confirm symptoms are gone and stay gone for a stability window."""

from __future__ import annotations

from datetime import timedelta

from ..analysis.stats import mean, window
from ..domain.models import IncidentState, TaskSpec
from ..domain.taxonomy import SERVICES
from ..tools.base import ToolContext, ToolError
from .base import Agent, AgentReport, fmt_pct, fmt_s

REQUIRED_PASSES = 3
INTERVAL_S = 15
INITIAL_WAIT_S = 30
RESTART_SETTLE_S = 30  # scrape interval + query step: counter samples this soon after the remediation predate it


class VerificationAgent(Agent):
    name = "verification"
    window_seconds = 150

    async def _range(self, ctx: ToolContext, metric_id: str):
        start, end = ctx.baseline_window()[0], ctx.now
        metrics = ctx.telemetry.metrics
        return await ctx.call("prometheus", "range", {"metric": metric_id, "start": start.isoformat(), "end": end.isoformat(), "step": 15},
                              lambda: metrics.range(metric_id, start, end, 15), lambda r: {"series": len(r)})

    async def _check(self, ctx: ToolContext, services: list[str], routes: list[str], component: str | None, since) -> list[dict]:
        base = ctx.baseline_window()
        recent = (ctx.now - timedelta(seconds=35), ctx.now)
        checks = []
        err, p95 = await self._range(ctx, "http_error_ratio"), await self._range(ctx, "http_p95")
        for svc in services:
            b_err, r_err = mean(window(err.get((svc,), []), *base)) or 0.0, window(err.get((svc,), []), *recent)
            b_lat, r_lat = mean(window(p95.get((svc,), []), *base)), window(p95.get((svc,), []), *recent)
            if r_err:
                ok = max(r_err) <= max(0.02, b_err + 0.01)
                checks.append({"check": f"{svc} 5xx ratio", "ok": ok, "detail": f"{fmt_pct(max(r_err))} (baseline {fmt_pct(b_err)})"})
            if r_lat and b_lat is not None:
                ok = max(r_lat) <= max(1.5 * b_lat, b_lat + 0.15)
                checks.append({"check": f"{svc} p95 latency", "ok": ok, "detail": f"{fmt_s(max(r_lat))} (baseline {fmt_s(b_lat)})"})
        if routes:
            r_err_series, r_p95_series = await self._range(ctx, "route_error_ratio"), await self._range(ctx, "route_p95")
            for route in routes:
                b_err = mean(window(r_err_series.get((route,), []), *base)) or 0.0
                cur = window(r_err_series.get((route,), []), *recent)
                if cur:
                    checks.append({"check": f"route {route} 5xx", "ok": max(cur) <= max(0.02, b_err + 0.01), "detail": fmt_pct(max(cur))})
                b_lat = mean(window(r_p95_series.get((route,), []), *base))
                cur_lat = window(r_p95_series.get((route,), []), *recent)
                if cur_lat and b_lat is not None:
                    checks.append({"check": f"route {route} p95", "ok": max(cur_lat) <= max(1.5 * b_lat, b_lat + 0.15),
                                   "detail": f"{fmt_s(max(cur_lat))} (baseline {fmt_s(b_lat)})"})
        if component in SERVICES or component in ("redis", "shop-db"):
            running = await self._range(ctx, "container_running")
            values = window(running.get((component,), []), *recent)
            checks.append({"check": f"{component} running", "ok": bool(values) and min(values) == 1, "detail": values[-1:] or "no data"})
            new_restarts = await self._restarts_since(ctx, component, since)
            if new_restarts is not None:
                checks.append({"check": f"{component} not restarting since remediation", "ok": new_restarts < 1,
                               "detail": f"{new_restarts:.0f} restarts since {since.strftime('%H:%M:%S')}"})
        return checks

    async def _restarts_since(self, ctx: ToolContext, component: str, since) -> float | None:
        """Restarts after the remediation completed, from runtime events (exact timestamps). The cumulative counter is
        only a fallback: it is scraped every 15 s, so the crash-looping old container's last restart during the rollout
        shows up in the first sample after the remediation and would be blamed on the new one."""
        lab = ctx.telemetry.lab
        try:
            events = await ctx.call("runtime", "events", {"since": since.isoformat(), "workload": component},
                                    lambda: lab.events(since, None, component), lambda es: {"events": len(es)})
            return float(sum(1 for e in events if e.get("type") in ("restart", "oom") and float(e.get("at", 0)) > since.timestamp()))
        except ToolError:
            pass
        restarts = await self._range(ctx, "restarts_total")
        points = restarts.get((component,), [])
        settled = since.timestamp() + RESTART_SETTLE_S
        before = [v for t, v in points if t <= settled]
        after = [v for t, v in points if t > settled]
        if not after:
            return None
        return max(after) - (before[-1] if before else min(after))

    async def focus_post_remediation(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        component = spec.service
        services = sorted({s for s in (component, "gateway") if s in SERVICES})
        routes = sorted({e.attributes.get("route") for e in incident.evidence.values() if e.attributes.get("route")})
        since = ctx.now
        await ctx.telemetry.clock.sleep(INITIAL_WAIT_S)
        passes, history, checks = 0, [], []
        deadline = ctx.now + timedelta(seconds=self.window_seconds)
        while ctx.now < deadline:
            checks = await self._check(ctx, services, routes, component, since)
            ok = bool(checks) and all(c["ok"] for c in checks)
            history.append({"at": ctx.now.isoformat(), "ok": ok, "failed": [c["check"] for c in checks if not c["ok"]]})
            passes = passes + 1 if ok else 0
            if passes >= REQUIRED_PASSES:
                break
            await ctx.telemetry.clock.sleep(INTERVAL_S)
        passed = passes >= REQUIRED_PASSES
        report = AgentReport()
        summary = (f"symptoms resolved and stable for {REQUIRED_PASSES} consecutive checks" if passed
                   else "symptoms persist: " + ", ".join(c["check"] for c in checks if not c["ok"]))
        report.evidence.append(self.evidence(ctx, "verification_passed" if passed else "verification_failed", component, summary,
                                             polarity="normal" if passed else "anomaly", strength=0.9, checks=checks))
        report.data = {"passed": passed, "checks": checks, "history": history}
        report.summary = summary
        return report
