"""Metrics Agent: golden signals, saturation, dependencies and datastores from Prometheus."""

from __future__ import annotations

from ..analysis.stats import compare, slope_per_minute, window
from ..domain.models import IncidentState, TaskSpec
from ..domain.taxonomy import ROUTE_OWNER, SERVICES
from ..tools.base import ToolContext
from .base import Agent, AgentReport, fmt_pct, fmt_s


def errors_elevated(c) -> bool:
    """A spike within the incident window that is still present (peak catches it, recent proves it is ongoing)."""
    base = c.baseline or 0.0
    return (c.peak or 0) > max(0.03, 3 * base + 0.01) and (c.recent or 0) > max(0.01, 2 * base + 0.005)


def latency_elevated(c) -> bool:
    if c.peak is None or c.recent is None or c.baseline is None:
        return False
    return c.peak > max(1.8 * c.baseline, c.baseline + 0.15) and c.recent > max(1.3 * c.baseline, c.baseline + 0.1)


class MetricsAgent(Agent):
    name = "metrics"

    async def _range(self, ctx: ToolContext, metric_id: str):
        start = ctx.baseline_window()[0]
        end = ctx.now
        metrics = ctx.telemetry.metrics
        return await ctx.call(
            "prometheus", "range", {"metric": metric_id, "start": start.isoformat(), "end": end.isoformat(), "step": 15},
            lambda: metrics.range(metric_id, start, end, 15),
            lambda r: {"series": len(r)},
        )

    # ------------------------------------------------------------------ golden signals
    async def focus_golden_signals(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        err = await self._range(ctx, "http_error_ratio")
        p95 = await self._range(ctx, "http_p95")
        rps = await self._range(ctx, "http_rps")
        up = await self._range(ctx, "target_up")
        route_err = await self._range(ctx, "route_error_ratio")
        route_p95 = await self._range(ctx, "route_p95")
        report = AgentReport()
        table = {}
        services = [spec.service] if spec.service else SERVICES
        for svc in services:
            key = (svc,)
            e = compare(err.get(key, []), base, cur)
            lat = compare(p95.get(key, []), base, cur)
            r = compare(rps.get(key, []), base, cur)
            table[svc] = {"error_ratio": e.as_dict(), "p95_s": lat.as_dict(), "rps": r.as_dict()}
            if errors_elevated(e):
                report.evidence.append(self.evidence(
                    ctx, "error_rate_elevated", svc,
                    f"{svc} 5xx ratio {fmt_pct(e.recent)} (peak {fmt_pct(e.peak)}) vs baseline {fmt_pct(e.baseline)}",
                    strength=min(1.0, 0.55 + (e.recent or 0) * 2), value=e.recent, baseline=e.baseline, unit="ratio"))
            if latency_elevated(lat):
                report.evidence.append(self.evidence(
                    ctx, "latency_elevated", svc,
                    f"{svc} p95 latency {fmt_s(lat.recent)} (peak {fmt_s(lat.peak)}) vs baseline {fmt_s(lat.baseline)} ({lat.peak / max(lat.baseline, 1e-3):.1f}x at peak)",
                    strength=min(1.0, 0.5 + 0.1 * (lat.recent / max(lat.baseline, 1e-3))), value=lat.recent, baseline=lat.baseline, unit="s"))
            if r.baseline and r.recent is not None:
                if r.recent > 2 * r.baseline and r.recent - r.baseline > 3:
                    report.evidence.append(self.evidence(
                        ctx, "request_rate_spike", svc, f"{svc} request rate {r.recent:.1f}/s vs baseline {r.baseline:.1f}/s",
                        strength=min(1.0, 0.5 + 0.1 * r.recent / r.baseline), value=r.recent, baseline=r.baseline, unit="req/s"))
                elif r.baseline > 0.5 and r.recent < 0.4 * r.baseline:
                    report.evidence.append(self.evidence(
                        ctx, "request_rate_drop", svc, f"{svc} request rate fell to {r.recent:.2f}/s from {r.baseline:.2f}/s",
                        strength=0.7, value=r.recent, baseline=r.baseline, unit="req/s"))
            ups = window(up.get(key, []), *cur)
            if ups and min(ups[-4:]) == 0:
                report.evidence.append(self.evidence(
                    ctx, "target_down", svc, f"{svc} metrics endpoint unreachable (up=0) during the incident",
                    strength=0.85, value=0, baseline=1))
        routes = {}
        for (route,), points in route_err.items():
            e = compare(points, base, cur)
            lat = compare(route_p95.get((route,), []), base, cur)
            routes[route] = {"error_ratio": e.as_dict(), "p95_s": lat.as_dict()}
            owner = ROUTE_OWNER.get(route)
            if errors_elevated(e):
                report.evidence.append(self.evidence(
                    ctx, "error_rate_elevated", "gateway", f"route {route} 5xx ratio {fmt_pct(e.recent)} (peak {fmt_pct(e.peak)}) at the gateway",
                    strength=0.6, value=e.recent, baseline=e.baseline, unit="ratio", route=route, owner=owner, scope="route"))
            if latency_elevated(lat):
                report.evidence.append(self.evidence(
                    ctx, "latency_elevated", "gateway", f"route {route} p95 {fmt_s(lat.recent)} (peak {fmt_s(lat.peak)}) vs {fmt_s(lat.baseline)}",
                    strength=0.55, value=lat.recent, baseline=lat.baseline, unit="s", route=route, owner=owner, scope="route"))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "golden_signals_normal", None, "golden signals within baseline for all services",
                                                 polarity="normal", strength=0.6))
        anomalies = [e for e in report.evidence if e.polarity == "anomaly"]
        report.summary = f"{len(anomalies)} golden-signal anomalies across {len(services)} services"
        report.data = {"services": table, "routes": routes}
        return report

    # ------------------------------------------------------------------ saturation
    async def focus_saturation(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        svc = spec.service or ""
        base, cur = ctx.baseline_window(), ctx.current_window()
        key = (svc,)
        cpu, cpu_limit = await self._range(ctx, "cpu_cores"), await self._range(ctx, "cpu_limit")
        mem, mem_limit = await self._range(ctx, "memory_bytes"), await self._range(ctx, "memory_limit")
        oom = await self._range(ctx, "oom_5m")
        report = AgentReport()
        c = compare(cpu.get(key, []), base, cur)
        limit = (cpu_limit.get(key) or [(0, 0)])[-1][1] or None
        if c.recent is not None and limit:
            util = c.recent / limit
            if util >= 0.85:
                report.evidence.append(self.evidence(
                    ctx, "cpu_saturated", svc, f"{svc} CPU {c.recent:.2f} cores = {util:.0%} of its {limit:.2f}-core limit (baseline {c.baseline or 0:.2f})",
                    strength=min(1.0, 0.5 + util / 2), value=c.recent, baseline=c.baseline, unit="cores", limit=limit))
            else:
                report.evidence.append(self.evidence(
                    ctx, "cpu_normal", svc, f"{svc} CPU {c.recent:.2f} cores ({util:.0%} of limit) — not saturated",
                    polarity="normal", strength=0.7, value=c.recent, baseline=c.baseline, unit="cores", limit=limit))
        m_points = mem.get(key, [])
        m = compare(m_points, base, cur)
        m_limit = (mem_limit.get(key) or [(0, 0)])[-1][1] or None
        cur_points = [(t, v) for t, v in m_points if t >= cur[0].timestamp()]
        slope_mb = slope_per_minute(cur_points) / 1048576 if cur_points else 0.0
        ooms = sum(v for _, v in (oom.get(key) or [])[-1:])
        if ooms > 0:
            report.evidence.append(self.evidence(
                ctx, "oom_killed", svc, f"{svc} was OOM-killed {int(ooms)} time(s) in the last 5 minutes",
                strength=0.95, value=ooms, unit="count"))
        if m.peak and m_limit and (m.peak / m_limit >= 0.75 or slope_mb > 6):
            report.evidence.append(self.evidence(
                ctx, "memory_growth", svc,
                f"{svc} memory peaked at {m.peak / 1048576:.0f} MiB ({m.peak / m_limit:.0%} of limit), trend {slope_mb:+.1f} MiB/min, baseline {(m.baseline or 0) / 1048576:.0f} MiB",
                strength=min(1.0, 0.5 + m.peak / m_limit / 2), value=m.peak, baseline=m.baseline, unit="bytes", slope_mib_per_min=round(slope_mb, 2), limit=m_limit))
        elif m.recent:
            report.evidence.append(self.evidence(
                ctx, "memory_normal", svc, f"{svc} memory stable at {m.recent / 1048576:.0f} MiB", polarity="normal",
                strength=0.6, value=m.recent, baseline=m.baseline, unit="bytes"))
        in_use, pmax = await self._range(ctx, "pool_in_use"), await self._range(ctx, "pool_max")
        if key in pmax:
            waiting, acq = await self._range(ctx, "pool_waiting"), await self._range(ctx, "pool_acquire_p95")
            timeouts = await self._range(ctx, "pool_timeout_rps")
            size = pmax[key][-1][1]
            u = compare(in_use.get(key, []), base, cur)
            w = compare(waiting.get(key, []), base, cur)
            a = compare(acq.get(key, []), base, cur)
            t = compare(timeouts.get(key, []), base, cur)
            detail = (f"pool in use {u.recent or 0:.1f}/{size:.0f} (peak {u.peak or 0:.0f}), waiting peak {w.peak or 0:.0f}, "
                      f"acquire p95 {fmt_s(a.recent)}, timeouts {t.recent or 0:.2f}/s")
            saturated = (size and (u.peak or 0) >= 0.9 * size) and ((w.peak or 0) >= 1 or (a.recent or 0) > 0.2 or (t.recent or 0) > 0)
            if saturated:
                report.evidence.append(self.evidence(
                    ctx, "db_pool_saturated", svc, f"{svc} DB pool saturated: {detail}", strength=0.9,
                    value=u.peak, baseline=u.baseline, unit="connections", pool_size=size, waiting_peak=w.peak,
                    acquire_p95_s=a.recent, timeouts_per_s=t.recent, baseline_acquire_p95_s=a.baseline))
            else:
                report.evidence.append(self.evidence(
                    ctx, "db_pool_normal", svc, f"{svc} DB pool healthy: {detail}", polarity="normal", strength=0.7,
                    value=u.recent, unit="connections", pool_size=size))
        report.summary = "; ".join(e.summary for e in report.evidence) or f"no saturation data for {svc}"
        return report

    # ------------------------------------------------------------------ dependencies
    async def focus_dependencies(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        svc = spec.service or ""
        base, cur = ctx.baseline_window(), ctx.current_window()
        errors = await self._range(ctx, "client_error_rps")
        latency = await self._range(ctx, "client_p95")
        dbq = await self._range(ctx, "db_query_p95")
        report = AgentReport()
        for (service, peer, error_type), points in errors.items():
            if service != svc:
                continue
            c = compare(points, base, cur)
            if (c.recent or 0) > max(0.05, 3 * (c.baseline or 0)):
                report.evidence.append(self.evidence(
                    ctx, "upstream_errors", svc, f"{svc} -> {peer}: {c.recent:.2f}/s {error_type} errors (baseline {c.baseline or 0:.2f}/s)",
                    strength=min(1.0, 0.6 + (c.recent or 0) / 5), value=c.recent, baseline=c.baseline, unit="err/s",
                    peer=peer, error_type=error_type))
        for (service, peer), points in latency.items():
            if service != svc:
                continue
            c = compare(points, base, cur)
            if c.recent and c.baseline and c.recent > max(2 * c.baseline, c.baseline + 0.3):
                report.evidence.append(self.evidence(
                    ctx, "upstream_latency", svc, f"{svc} -> {peer} p95 {fmt_s(c.recent)} vs baseline {fmt_s(c.baseline)}",
                    strength=min(1.0, 0.5 + 0.1 * c.recent / c.baseline), value=c.recent, baseline=c.baseline, unit="s", peer=peer))
        statements = {}
        for (service, statement), points in dbq.items():
            if service != svc:
                continue
            c = compare(points, base, cur)
            if c.recent is not None and c.baseline is not None:
                statements[statement] = (c.baseline, c.recent)
        elevated = {s: v for s, v in statements.items() if v[1] > max(3 * v[0], v[0] + 0.05)}
        if elevated:
            uniform = len(elevated) / max(len(statements), 1) >= 0.6 and len(statements) >= 2
            added = [round(v[1] - v[0], 3) for v in elevated.values()]
            report.evidence.append(self.evidence(
                ctx, "db_query_latency_elevated", svc,
                f"{svc} client-side DB latency up on {len(elevated)}/{len(statements)} statements"
                + (" (uniformly: every statement slower by a similar amount)" if uniform else f": {', '.join(sorted(elevated))}"),
                strength=0.75, value=max(v[1] for v in elevated.values()), unit="s", uniform=uniform,
                statements={s: {"baseline_p95_s": round(b, 4), "current_p95_s": round(c, 4)} for s, (b, c) in elevated.items()},
                added_latency_s=added))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "dependencies_normal", svc, f"{svc} downstream calls look normal",
                                                 polarity="normal", strength=0.6))
        report.summary = "; ".join(e.summary for e in report.evidence)
        return report

    # ------------------------------------------------------------------ datastores
    async def focus_datastores(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        redis_up, pg_up = await self._range(ctx, "redis_up"), await self._range(ctx, "pg_up")
        cache_err = await self._range(ctx, "cache_error_rps")
        conns, max_conns = await self._range(ctx, "pg_connections"), await self._range(ctx, "pg_max_connections")
        report = AgentReport()
        for series, name, signal in ((redis_up, "redis", "redis_down"), (pg_up, "shop-db", "database_down")):
            values = [v for pts in series.values() for _, v in pts if _ >= cur[0].timestamp()]
            if values and min(values[-4:]) == 0:
                report.evidence.append(self.evidence(ctx, signal, name, f"{name} is unreachable from its exporter ({name}_up=0)",
                                                     strength=0.95, value=0, baseline=1))
        for (svc,), points in cache_err.items():
            c = compare(points, base, cur)
            if (c.recent or 0) > max(0.1, 3 * (c.baseline or 0)):
                report.evidence.append(self.evidence(ctx, "cache_errors", svc, f"{svc} cache errors {c.recent:.2f}/s (baseline {c.baseline or 0:.2f}/s)",
                                                     strength=0.8, value=c.recent, baseline=c.baseline, unit="err/s"))
        total = sum(points[-1][1] for points in conns.values() if points)
        limit = next(iter(max_conns.values()), [(0, 0)])[-1][1] if max_conns else 0
        if limit and total / limit > 0.8:
            report.evidence.append(self.evidence(ctx, "db_connections_high", "shop-db", f"shop-db has {total:.0f}/{limit:.0f} connections",
                                                 strength=0.8, value=total, unit="connections", limit=limit))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "datastores_normal", None,
                                                 f"PostgreSQL and Redis reachable; {total:.0f}/{limit:.0f} DB connections; no cache errors",
                                                 polarity="normal", strength=0.7))
        report.summary = "; ".join(e.summary for e in report.evidence)
        return report
