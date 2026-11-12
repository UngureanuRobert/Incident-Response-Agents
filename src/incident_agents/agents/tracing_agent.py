"""Tracing Agent: where errors originate and which operations got slower (Tempo + span metrics)."""

from __future__ import annotations

import asyncio

from ..analysis.stats import compare
from ..analysis.traces import error_origins, unknown_hosts, unreachable_peers
from ..domain.models import IncidentState, TaskSpec
from ..domain.taxonomy import COMPONENTS
from ..tools.base import ToolContext
from .base import Agent, AgentReport, fmt_s

IGNORED_SPANS = ("http send", "http receive")
CHRONIC_MIN_RPS = 0.01  # client-side errors per second before the onset for an origin to count as everyday failure
CHRONIC_FACTOR = 2.0  # ...as long as the rate now is at most this multiple of it


def _edge_error_rates(series, base, cur) -> dict[tuple[str, str], tuple[float, float]]:
    """(service, peer) -> (baseline, recent) outbound error rate summed over error types."""
    out: dict[tuple[str, str], tuple[float, float]] = {}
    for key, points in series.items():
        service, peer = key[0], key[1]
        c = compare(points, base, cur)
        b, r = out.get((service, peer), (0.0, 0.0))
        out[(service, peer)] = (b + (c.baseline or 0.0), r + (c.recent or 0.0))
    return out


class TracingAgent(Agent):
    name = "tracing"

    async def _range(self, ctx: ToolContext, metric_id: str):
        start, end = ctx.baseline_window()[0], ctx.now
        metrics = ctx.telemetry.metrics
        return await ctx.call("prometheus", "range", {"metric": metric_id, "start": start.isoformat(), "end": end.isoformat(), "step": 15},
                              lambda: metrics.range(metric_id, start, end, 15), lambda r: {"series": len(r)})

    async def focus_error_origins(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        report = AgentReport()
        edges, failed = await self._range(ctx, "edge_rps"), await self._range(ctx, "edge_failed_rps")
        failing = []
        for (client, server), points in failed.items():
            if client not in COMPONENTS and client != "user":
                continue
            c = compare(points, base, cur)
            total = compare(edges.get((client, server), []), base, cur)
            if (c.recent or 0) > max(0.05, 3 * (c.baseline or 0)):
                ratio = (c.recent or 0) / max(total.recent or 0, 1e-3)
                failing.append((client, server, c.recent or 0, ratio))
        for client, server, rate, ratio in sorted(failing, key=lambda f: -f[2])[:4]:
            report.evidence.append(self.evidence(
                ctx, "failing_edge", client, f"trace service graph: {client} -> {server} failing {rate:.2f}/s ({min(ratio, 1):.0%} of calls)",
                strength=min(1.0, 0.55 + ratio / 2), value=rate, unit="err/s", peer=server, failure_ratio=round(min(ratio, 1.0), 3)))
        traces_src = ctx.telemetry.traces
        summaries = await ctx.call(
            "tempo", "search", {"service": spec.service, "errors_only": True, "start": cur[0].isoformat(), "end": cur[1].isoformat(), "limit": 15},
            lambda: traces_src.search(cur[0], cur[1], spec.service, True, None, 15), lambda r: {"traces": len(r)})
        ids = [s.trace_id for s in summaries[:8]]
        fetched = await asyncio.gather(*[
            ctx.call("tempo", "get_trace", {"trace_id": tid}, lambda tid=tid: traces_src.get(tid), lambda spans: {"spans": len(spans)})
            for tid in ids
        ], return_exceptions=True)
        traces = {tid: spans for tid, spans in zip(ids, fetched, strict=True) if isinstance(spans, list)}
        # A sample of failing traces also contains the system's everyday failures (declined cards, a flaky provider).
        # An origin whose client-side error rate is no higher than before the onset is chronic, not this incident.
        rates = _edge_error_rates(await self._range(ctx, "client_error_rps"), base, cur)

        def chronic(service: str, peer: str | None) -> bool:
            baseline, recent = rates.get((service, peer or ""), (0.0, 0.0))
            return baseline >= CHRONIC_MIN_RPS and recent <= CHRONIC_FACTOR * baseline

        origins = error_origins(traces)
        chronic_origins = [o for o in origins if chronic(o.service, o.peer)]
        for origin in [o for o in origins if o not in chronic_origins][:3]:
            peer = f" calling {origin.peer}" if origin.peer else ""
            msg = f": {origin.message[:160]}" if origin.message else ""
            report.evidence.append(self.evidence(
                ctx, "error_origin", origin.service, f"errors originate in {origin.service} span '{origin.operation}'{peer} ({origin.count}/{len(traces)} failing traces){msg}",
                strength=min(1.0, 0.5 + origin.count / max(len(traces), 1) / 2), value=origin.count, unit="traces",
                operation=origin.operation, peer=origin.peer, message=origin.message[:300], example_traces=origin.traces))
        for host, (client, count) in unknown_hosts(traces).items():
            report.evidence.append(self.evidence(
                ctx, "unknown_peer_host", client,
                f"{client} sends requests to host '{host}', which is not a known service ({count} failing calls in sampled traces)",
                strength=0.9, value=count, unit="calls", peer=host))
        unreachable = [(pair, count) for pair, count in unreachable_peers(traces).most_common() if not chronic(*pair)]
        for (client, peer), count in unreachable[:3]:
            report.evidence.append(self.evidence(
                ctx, "missing_server_span", client,
                f"{client} calls to '{peer}' fail with no server-side span in {count} traces: the request never reached a {peer} instance",
                strength=0.8, value=count, unit="traces", peer=peer))
        if not report.evidence:
            summary = "no failing traces or failing service-graph edges"
            if chronic_origins:
                summary = ("sampled failing traces only show failures that occurred at the same rate before the onset: "
                           + ", ".join(f"{o.service} calling {o.peer}" for o in chronic_origins[:3]))
            report.evidence.append(self.evidence(ctx, "traces_normal", spec.service, summary, polarity="normal",
                                                 strength=0.4 if chronic_origins else 0.6))
        report.data = {"error_traces_sampled": len(traces), "failing_edges": [list(f) for f in failing],
                       "chronic_origins": [f"{o.service} -> {o.peer} ({o.count})" for o in chronic_origins]}
        report.summary = "; ".join(e.summary for e in report.evidence[:3])
        return report

    async def focus_latency_hotspots(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        p95, rps = await self._range(ctx, "span_p95"), await self._range(ctx, "span_rps")
        report = AgentReport()
        candidates = []
        for (svc, span_name), points in p95.items():
            if (spec.service and svc != spec.service) or svc not in COMPONENTS:
                continue
            if any(x in span_name for x in IGNORED_SPANS):
                continue
            c = compare(points, base, cur)
            r = compare(rps.get((svc, span_name), []), base, cur)
            if c.recent is None or (r.recent or 0) < 0.05:
                continue
            baseline = c.baseline if c.baseline is not None else 0.0
            if c.recent > max(2 * baseline, baseline + 0.05):
                candidates.append((c.recent - baseline, svc, span_name, baseline, c.recent, r.recent))
        candidates.sort(reverse=True)
        for delta, svc, span_name, baseline, current, rate in candidates[:4]:
            report.evidence.append(self.evidence(
                ctx, "slow_operation", svc, f"{svc} span '{span_name}' p95 {fmt_s(current)} vs baseline {fmt_s(baseline)} (+{fmt_s(delta)})",
                strength=min(1.0, 0.5 + delta), value=current, baseline=baseline, unit="s", operation=span_name, rate=round(rate or 0, 3)))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "latency_normal", spec.service, "no operation got significantly slower",
                                                 polarity="normal", strength=0.6))
        report.summary = "; ".join(e.summary for e in report.evidence[:3])
        return report
