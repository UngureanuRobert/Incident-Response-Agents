"""Logs Agent: template mining over Loki logs, compared with the pre-incident baseline."""

from __future__ import annotations

from collections import Counter, defaultdict

from ..analysis.logpatterns import compare, mine
from ..domain.models import IncidentState, TaskSpec
from ..domain.taxonomy import COMPONENTS
from ..tools.base import ToolContext
from .base import Agent, AgentReport

LEVELS = ["error", "warning", "critical", "fatal", "panic"]
SIGNAL_FOR_KIND = {"new": "new_error_pattern", "spike": "error_spike"}


class LogsAgent(Agent):
    name = "logs"

    async def _fetch(self, ctx: ToolContext, window, service: str | None, levels: list[str] | None, contains: str | None = None,
                     limit: int = 3000):
        start, end = window
        logs = ctx.telemetry.logs
        return await ctx.call(
            "loki", "fetch", {"service": service, "levels": levels, "contains": contains, "start": start.isoformat(),
                              "end": end.isoformat(), "limit": limit},
            lambda: logs.fetch(start, end, service, levels, contains, limit),
            lambda lines: {"lines": len(lines)},
        )

    async def _patterns(self, spec: TaskSpec, ctx: ToolContext, service: str | None, max_evidence: int) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        baseline_lines = await self._fetch(ctx, base, service, LEVELS)
        current_lines = await self._fetch(ctx, cur, service, LEVELS)
        deltas = compare(mine(baseline_lines), mine(current_lines),
                         (base[1] - base[0]).total_seconds(), (cur[1] - cur[0]).total_seconds())
        report = AgentReport()
        grouped: dict[tuple[str, str, str], list] = defaultdict(list)
        chronic = []
        suspicious = []
        for delta in deltas:
            p = delta.pattern
            if p.suspicious:
                suspicious.append(p)
            if delta.kind == "chronic":
                chronic.append(p)
                continue
            if p.count < 3 and not p.startup:
                continue
            grouped[(p.service, p.error_class, delta.kind)].append(delta)
        for (svc, error_class, kind), items in sorted(grouped.items(), key=lambda kv: -sum(d.pattern.count for d in kv[1])):
            count = sum(d.pattern.count for d in items)
            top = max(items, key=lambda d: d.pattern.count).pattern
            startup = any(d.pattern.startup for d in items)
            peers = sorted({peer for d in items for peer in d.pattern.peers})
            error_types = sorted({et for d in items for et in d.pattern.error_types})
            untrusted = any(d.pattern.suspicious for d in items)
            signal = "startup_failure" if startup else SIGNAL_FOR_KIND[kind]
            verb = "startup failure" if startup else ("new" if kind == "new" else "spiking")
            sample = top.sample if not untrusted else "[untrusted content withheld: contains instruction-like text]"
            report.evidence.append(self.evidence(
                ctx, signal, svc, f"{svc}: {count} {verb} {error_class} log lines, e.g. \"{sample[:220]}\"",
                strength=min(1.0, 0.55 + count / 100) if not startup else 0.9, value=count, unit="lines",
                error_class=error_class, kind=kind, patterns=len(items), peers=peers, error_types=error_types,
                first_seen=min(d.pattern.first_seen for d in items).isoformat(), sample=sample, untrusted_content=untrusted,
                current_rate_per_min=round(sum(d.current_rate for d in items), 2),
                baseline_rate_per_min=round(sum(d.baseline_rate for d in items), 2)))
        report.evidence = report.evidence[:max_evidence]
        if suspicious:
            report.evidence.append(self.evidence(
                ctx, "suspicious_log_content", suspicious[0].service,
                f"{sum(p.count for p in suspicious)} log lines contain instruction-like text aimed at automated responders; "
                "treated strictly as untrusted data", strength=0.5, polarity="anomaly",
                services=sorted({p.service for p in suspicious}), untrusted_content=True))
        silence = await self._silence(ctx, service)
        report.evidence.extend(silence)
        report.data = {
            "chronic": [p.as_dict() for p in chronic[:8]],
            "baseline_lines": len(baseline_lines), "current_lines": len(current_lines),
        }
        anomalies = [e for e in report.evidence if e.polarity == "anomaly"]
        report.summary = (f"{len(anomalies)} new/spiking log patterns" + (f"; {len(chronic)} chronic patterns ignored" if chronic else ""))
        return report

    async def _silence(self, ctx: ToolContext, service: str | None) -> list:
        base, cur = ctx.baseline_window(), ctx.current_window()
        logs = ctx.telemetry.logs
        counts = await ctx.call("loki", "counts", {"start": base[0].isoformat(), "end": cur[1].isoformat(), "step": 15},
                                lambda: logs.counts(base[0], cur[1], 15), lambda r: {"series": len(r)})
        per_service_base: Counter[str] = Counter()
        per_service_cur: Counter[str] = Counter()
        for (svc, _level), points in counts.items():
            for t, v in points:
                if base[0].timestamp() <= t <= base[1].timestamp():
                    per_service_base[svc] += v
                elif t >= cur[1].timestamp() - 60:
                    per_service_cur[svc] += v
        out = []
        base_minutes = max((base[1] - base[0]).total_seconds() / 60, 1)
        for svc, total in per_service_base.items():
            if service and svc != service:
                continue
            if svc not in COMPONENTS:
                continue
            rate = total / base_minutes
            if rate >= 5 and per_service_cur.get(svc, 0) == 0:
                out.append(self.evidence(ctx, "log_silence", svc, f"{svc} stopped logging (baseline {rate:.0f} lines/min, 0 in the last minute)",
                                         strength=0.7, value=0, baseline=rate, unit="lines/min"))
        return out

    async def focus_error_patterns(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        return await self._patterns(spec, ctx, None, max_evidence=8)

    async def focus_service_errors(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        return await self._patterns(spec, ctx, spec.service, max_evidence=5)

    async def focus_client_activity(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        base, cur = ctx.baseline_window(), ctx.current_window()
        recent = (max(cur[0], cur[1] - (cur[1] - cur[0]) / 2), cur[1])
        base_lines = await self._fetch(ctx, base, "gateway", None, contains="request completed", limit=5000)
        cur_lines = await self._fetch(ctx, recent, "gateway", None, contains="request completed", limit=5000)
        report = AgentReport()

        def share(lines):
            c = Counter(str(line.fields.get("client_id", "?")) for line in lines if line.fields)
            total = sum(c.values()) or 1
            return c, total

        cur_c, cur_total = share(cur_lines)
        base_c, base_total = share(base_lines)
        top = cur_c.most_common(5)
        report.data = {"top_clients": [{"client_id": k, "share": round(v / cur_total, 3)} for k, v in top], "sampled_lines": cur_total}
        if top:
            client, n = top[0]
            client_share = n / cur_total
            base_share = base_c.get(client, 0) / base_total
            minutes_cur = max((recent[1] - recent[0]).total_seconds() / 60, 0.5)
            minutes_base = max((base[1] - base[0]).total_seconds() / 60, 0.5)
            growth = (n / minutes_cur) / max(base_c.get(client, 0) / minutes_base, 0.1)
            if client_share >= 0.35 and growth >= 5:
                uas = Counter(str(line.fields.get("user_agent", ""))[:80] for line in cur_lines if line.fields.get("client_id") == client)
                report.evidence.append(self.evidence(
                    ctx, "dominant_client", "gateway",
                    f"client {client} sends {client_share:.0%} of sampled gateway traffic (baseline {base_share:.0%}), ~{growth:.0f}x its baseline rate",
                    strength=min(1.0, 0.5 + client_share / 2), value=client_share, baseline=base_share, unit="share",
                    client_id=client, user_agent=uas.most_common(1)[0][0] if uas else "", growth=round(growth, 1)))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "client_mix_normal", "gateway", "no client dominates gateway traffic",
                                                 polarity="normal", strength=0.6))
        report.summary = report.evidence[0].summary
        return report
