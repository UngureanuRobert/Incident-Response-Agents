"""Database Agent: allowlisted, read-only PostgreSQL diagnostics (pg_monitor role)."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta

from ..domain.models import IncidentState, TaskSpec
from ..tools.base import ToolContext
from .base import Agent, AgentReport

APP_TO_SERVICE = {
    "auth-service": "auth", "catalog-service": "catalog", "checkout-service": "checkout", "payment-service": "payment",
}
SAMPLE_GAP_S = 6.0
_WHERE = re.compile(r"FROM\s+(\w+)\s+WHERE\s+(\w+)\s*=", re.I)
_ORDER = re.compile(r"ORDER BY\s+(\w+)(\s+DESC)?", re.I)


def index_advice(query: str) -> dict | None:
    where = _WHERE.search(query)
    if not where:
        return None
    columns = [where.group(2)]
    order = _ORDER.search(query)
    if order and order.group(1) != where.group(2):
        columns.append(order.group(1) + (" DESC" if order.group(2) else ""))
    return {"table": where.group(1), "columns": columns}


class DatabaseAgent(Agent):
    name = "database"

    async def _q(self, ctx: ToolContext, name: str):
        db = ctx.telemetry.database
        return await ctx.call("postgres", name, {}, lambda: db.query(name), lambda rows: {"rows": len(rows)})

    async def _pool_metric(self, ctx: ToolContext, metric_id: str) -> dict[str, float]:
        """Latest value per service of a pool gauge (the application's view of its connections)."""
        metrics = ctx.telemetry.metrics
        start, end = ctx.now - timedelta(minutes=2), ctx.now
        series = await ctx.call("prometheus", "range", {"metric": metric_id, "start": start.isoformat(), "end": end.isoformat(), "step": 15},
                                lambda: metrics.range(metric_id, start, end, 15), lambda r: {"series": len(r)})
        return {key[0]: points[-1][1] for key, points in series.items() if points}

    async def focus_connections(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        rows = await self._q(ctx, "connections_by_app")
        settings = (await self._q(ctx, "settings") or [{}])[0]
        report = AgentReport()
        per_app: dict[str, dict] = defaultdict(lambda: {"total": 0, "states": {}, "max_state_age_s": 0.0})
        for r in rows:
            app = r["application_name"] or r["usename"]
            per_app[app]["total"] += r["connections"]
            per_app[app]["states"][r["state"]] = per_app[app]["states"].get(r["state"], 0) + r["connections"]
            if r["state"] in ("idle in transaction", "idle in transaction (aborted)"):
                per_app[app]["max_state_age_s"] = max(per_app[app]["max_state_age_s"], float(r["max_state_age_s"] or 0))
        for app, info in per_app.items():
            idle_tx = sum(v for k, v in info["states"].items() if k.startswith("idle in transaction"))
            if idle_tx >= 4 and info["max_state_age_s"] >= 15:
                service = APP_TO_SERVICE.get(app, app)
                report.evidence.append(self.evidence(
                    ctx, "idle_connections_accumulating", service,
                    f"{app} holds {idle_tx} connections 'idle in transaction' (oldest {info['max_state_age_s']:.0f}s) — connections checked out and never returned",
                    strength=min(1.0, 0.6 + idle_tx / 40), value=idle_tx, unit="connections", application_name=app,
                    oldest_s=info["max_state_age_s"], states=info["states"]))
        # Cross-check the pools' own accounting against the server: connections a pool counts as checked out but
        # that have no session on the server were dropped without being returned (a leak whose sockets got closed).
        in_use, pool_max = await self._pool_metric(ctx, "pool_in_use"), await self._pool_metric(ctx, "pool_max")
        for app, service in APP_TO_SERVICE.items():
            size, used = pool_max.get(service), in_use.get(service)
            if not size or used is None or used < max(3.0, 0.8 * size):
                continue
            sessions = per_app.get(app, {}).get("total", 0)
            if sessions <= 0.5 * used:
                report.evidence.append(self.evidence(
                    ctx, "pool_connections_unaccounted", service,
                    f"{service}'s pool reports {used:.0f}/{size:.0f} connections checked out, but the database has only {sessions} "
                    f"session(s) from {app}: checked-out connections are dropped without being returned to the pool",
                    strength=0.9, value=used - sessions, unit="connections", application_name=app, pool_in_use=used,
                    pool_size=size, server_sessions=sessions))
        summary = ", ".join(f"{app}: {info['total']}" for app, info in sorted(per_app.items(), key=lambda kv: -kv[1]["total"]))
        report.evidence.append(self.evidence(
            ctx, "connections_by_app", "shop-db", f"connections by application: {summary} (max_connections {settings.get('max_connections')})",
            polarity="normal", strength=0.5, per_app={k: v for k, v in per_app.items()}, max_connections=settings.get("max_connections")))
        report.summary = report.evidence[0].summary
        return report

    async def focus_locks(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        blocking = await self._q(ctx, "blocking_locks")
        long_tx = await self._q(ctx, "long_transactions")
        report = AgentReport()
        blockers: dict[int, dict] = {}
        for row in blocking:
            b = blockers.setdefault(row["blocker_pid"], {**{k: row[k] for k in row if k.startswith("blocker")}, "blocked": [], "apps": set()})
            b["blocked"].append(row["blocked_pid"])
            b["apps"].add(row["blocked_app"])
        for pid, b in blockers.items():
            report.evidence.append(self.evidence(
                ctx, "blocking_lock", "shop-db",
                f"pid {pid} ({b['blocker_app'] or b['blocker_user']}, {b['blocker_state']}, transaction open {b['blocker_xact_age_s']}s) "
                f"blocks {len(b['blocked'])} sessions of {', '.join(sorted(a for a in b['apps'] if a))}; query: {b['blocker_query'][:160]}",
                strength=min(1.0, 0.75 + len(b["blocked"]) / 40), value=len(b["blocked"]), unit="blocked_sessions",
                blocker_pid=pid, blocker_app=b["blocker_app"], blocker_user=b["blocker_user"], blocker_query=b["blocker_query"],
                blocker_xact_age_s=b["blocker_xact_age_s"], blocked_apps=sorted(a for a in b["apps"] if a)))
        for row in long_tx:
            if row["pid"] in blockers or float(row["xact_age_s"] or 0) < 60:
                continue
            report.evidence.append(self.evidence(
                ctx, "long_transaction", "shop-db",
                f"pid {row['pid']} ({row['application_name'] or row['usename']}) has had a transaction open for {row['xact_age_s']}s ({row['state']})",
                strength=0.6, value=row["xact_age_s"], unit="s", pid=row["pid"], application_name=row["application_name"], query=row["query"]))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "no_lock_contention", "shop-db", "no blocked sessions and no long-running transactions",
                                                 polarity="normal", strength=0.8))
        report.summary = "; ".join(e.summary for e in report.evidence[:3])
        return report

    async def focus_slow_queries(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        # pg_stat_statements is cumulative: a statement that regressed a minute ago still has a low lifetime mean,
        # so the recent mean comes from the delta between two samples.
        first = {s["queryid"]: s for s in await self._q(ctx, "top_statements")}
        await ctx.telemetry.clock.sleep(SAMPLE_GAP_S)
        statements = await self._q(ctx, "top_statements")
        active = await self._q(ctx, "active_queries")
        report = AgentReport()
        slow = []
        for s in statements:
            before = first.get(s["queryid"])
            d_calls = s["calls"] - before["calls"] if before else 0
            if before and d_calls >= 3:
                recent_ms = (float(s["total_ms"]) - float(before["total_ms"])) / d_calls
                lifetime_ms = float(before["mean_ms"])
            elif s["calls"] >= 5:
                recent_ms = lifetime_ms = float(s["mean_ms"])
            else:
                continue
            if recent_ms > 40:
                slow.append((recent_ms, lifetime_ms, d_calls, s))
        for recent_ms, lifetime_ms, d_calls, s in sorted(slow, key=lambda x: -x[0])[:3]:
            advice = index_advice(s["query"])
            trend = (f"recent mean {recent_ms:.0f} ms over the last {d_calls} calls vs {lifetime_ms:.1f} ms lifetime mean"
                     if d_calls else f"averages {recent_ms:.0f} ms over {s['calls']} calls")
            report.evidence.append(self.evidence(
                ctx, "slow_statement", "shop-db", f"statement {trend}: {s['query'][:160]}",
                strength=min(1.0, 0.6 + recent_ms / 1000 + (0.15 if recent_ms > 5 * max(lifetime_ms, 1.0) else 0.0)),
                value=recent_ms / 1000, baseline=lifetime_ms / 1000, unit="s", query=s["query"], calls=s["calls"],
                recent_calls=d_calls, index_advice=advice))
        running = [a for a in active if a.get("wait_event_type") != "Lock" and float(a["running_s"]) > 1.0]
        for a in running[:2]:
            report.evidence.append(self.evidence(
                ctx, "slow_statement", "shop-db", f"query running for {a['running_s']}s ({a['application_name']}): {a['query'][:160]}",
                strength=0.65, value=float(a["running_s"]), unit="s", query=a["query"], index_advice=index_advice(a["query"])))
        if not report.evidence:
            worst = max((float(s["mean_ms"]) for s in statements), default=0.0)  # nothing recent > 40 ms either
            report.evidence.append(self.evidence(
                ctx, "db_server_fast", "shop-db", f"server-side execution is fast: slowest statement mean {worst:.1f} ms; no long-running queries",
                polarity="normal", strength=0.75, value=worst / 1000, unit="s"))
        report.data = {"top_statements": statements[:10]}
        report.summary = "; ".join(e.summary for e in report.evidence[:3])
        return report

    async def focus_table_scans(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        first = {r["relname"]: r for r in await self._q(ctx, "table_stats")}
        await ctx.telemetry.clock.sleep(SAMPLE_GAP_S)
        second = {r["relname"]: r for r in await self._q(ctx, "table_stats")}
        indexes = await self._q(ctx, "indexes")
        statements = await self._q(ctx, "top_statements")
        report = AgentReport()
        for name, row in second.items():
            before = first.get(name)
            if not before:
                continue
            gap = (row.get("sampled_at") or 0) - (before.get("sampled_at") or 0)
            gap = gap if gap > 0.5 else SAMPLE_GAP_S
            d_seq = row["seq_scan"] - before["seq_scan"]
            seq_rate = d_seq / gap
            idx_rate = (row["idx_scan"] - before["idx_scan"]) / gap
            # n_live_tup restarts from zero when statistics are reset (crash restart); the catalog estimate and the rows
            # each scan actually read are better measures of how big the scanned table is.
            rows_per_scan = (row["seq_tup_read"] - before["seq_tup_read"]) / d_seq if d_seq > 0 else 0
            size = max(row["n_live_tup"], row.get("reltuples") or 0, rows_per_scan)
            if size > 100_000 and seq_rate >= 0.2:
                table_indexes = [i["indexname"] for i in indexes if i["tablename"] == name]
                advice = next((index_advice(s["query"]) for s in statements
                               if index_advice(s["query"]) and index_advice(s["query"])["table"] == name), None)
                report.evidence.append(self.evidence(
                    ctx, "seq_scan_spike", "shop-db",
                    f"table {name} (~{size:,.0f} rows) is being sequentially scanned {seq_rate:.1f}/s (index scans {idx_rate:.1f}/s); "
                    f"indexes present: {', '.join(table_indexes) or 'none besides the primary key'}",
                    strength=min(1.0, 0.6 + seq_rate / 5), value=seq_rate, unit="scans/s", table=name, rows=int(size),
                    idx_scans_per_s=idx_rate, indexes=table_indexes, index_advice=advice))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "table_scans_normal", "shop-db", "no large table is being sequentially scanned",
                                                 polarity="normal", strength=0.7))
        report.summary = "; ".join(e.summary for e in report.evidence[:2])
        return report
