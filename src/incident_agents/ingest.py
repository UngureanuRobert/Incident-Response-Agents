"""Incident creation: manual requests and Alertmanager webhooks (dedup + correlation)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .domain.events import ev
from .domain.models import SEVERITY_ORDER, Alert, IncidentState, utcnow
from .domain.taxonomy import ROUTE_OWNER
from .observability.metrics import INCIDENTS
from .services.context import AppContext


def budget_payload(settings) -> dict[str, Any]:
    return {
        "max_rounds": settings.max_rounds, "max_tool_calls": settings.max_tool_calls, "max_llm_calls": settings.max_llm_calls,
        "max_cost_usd": settings.max_cost_usd,
        "deadline_at": (utcnow() + timedelta(seconds=settings.investigation_deadline_seconds)).isoformat(),
    }


def alert_service(alert: Alert) -> str | None:
    labels = alert.labels
    return labels.get("service") or labels.get("workload") or (f"gateway{labels['route']}" if labels.get("route") else None)


async def create_incident(ctx: AppContext, title: str, severity: str = "high", service: str | None = None,
                          planner: str | None = None, alerts: list[Alert] | None = None, source: str = "manual",
                          start_time: datetime | None = None, conn=None) -> IncidentState:
    settings = ctx.settings
    alerts = alerts or []
    if planner is None:
        planner = await planner_override(ctx, conn)
    onset = start_time or (min(a.starts_at for a in alerts) - timedelta(seconds=settings.onset_lead_seconds) if alerts
                           else utcnow() - timedelta(seconds=settings.onset_lead_seconds))
    created = ev("incident.created", source, title=title, severity=severity, service=service, environment="lab",
                 planner=planner or settings.planner, start_time=onset.isoformat(), budget=budget_payload(settings),
                 alerts=[a.model_dump(mode="json") for a in alerts])
    state = await ctx.store.create_incident(created, source=source, conn=conn)
    INCIDENTS.labels(source=source).inc()
    return state


async def planner_override(ctx: AppContext, conn=None) -> str | None:
    async def read(c):
        row = await (await c.execute("SELECT value FROM runtime_config WHERE key = 'planner'")).fetchone()
        return row["value"] if row else None
    if conn is not None:
        return await read(conn)
    async with ctx.pool.connection() as c:
        return await read(c)


def parse_alertmanager(payload: dict[str, Any]) -> list[Alert]:
    out = []
    for raw in payload.get("alerts", []):
        labels = raw.get("labels", {})
        ends = raw.get("endsAt")
        out.append(Alert(
            fingerprint=raw.get("fingerprint") or "|".join(f"{k}={v}" for k, v in sorted(labels.items())),
            name=labels.get("alertname", "alert"), status=raw.get("status", "firing"), severity=labels.get("severity", "high"),
            labels=labels, annotations=raw.get("annotations", {}), starts_at=raw["startsAt"],
            ends_at=None if not ends or ends.startswith("0001") else ends,
        ))
    return out


async def ingest_alertmanager(ctx: AppContext, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Each firing alert either opens an incident or is attached to the open one it correlates with."""
    results = []
    window = timedelta(seconds=ctx.settings.correlation_window_seconds)
    for alert in parse_alertmanager(payload):
        async with ctx.pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(4242002)")  # serialize correlation decisions
            known = await (await conn.execute(
                "SELECT incident_id FROM alerts WHERE fingerprint=%s AND starts_at=%s", (alert.fingerprint, alert.starts_at)
            )).fetchone()
            if alert.status == "resolved":
                if known and known["incident_id"]:
                    await conn.execute("UPDATE alerts SET status='resolved' WHERE fingerprint=%s AND starts_at=%s",
                                       (alert.fingerprint, alert.starts_at))
                    state = await ctx.store.get(known["incident_id"])
                    if not state.terminal:
                        resolved = ev("alert.resolved", "alertmanager", fingerprint=alert.fingerprint,
                                      ends_at=alert.ends_at.isoformat() if alert.ends_at else None)
                        await ctx.store.transact(known["incident_id"], lambda _s, e=resolved: [e], conn=conn)
                results.append({"fingerprint": alert.fingerprint, "action": "resolved", "incident_id": known["incident_id"] if known else None})
                continue
            if known:
                results.append({"fingerprint": alert.fingerprint, "action": "duplicate", "incident_id": known["incident_id"]})
                continue
            incident_id = await ctx.store.find_open_for_correlation(conn, "lab", utcnow() - window)
            late = None if incident_id else await (await conn.execute(
                # a symptom that started before (or right after) a recently closed incident ended belongs to it; a cancelled
                # incident was dismissed by an operator, so what comes after it is a new incident
                "SELECT a.incident_id FROM alerts a JOIN incidents i ON i.id = a.incident_id "
                "WHERE i.status IN ('resolved','escalated','failed') AND i.updated_at > now() - interval '10 minutes' "
                "AND %s <= coalesce(i.resolved_at, i.updated_at) + interval '60 seconds' ORDER BY i.updated_at DESC LIMIT 1",
                (alert.starts_at,),
            )).fetchone()
            if late:
                incident_id, action = late["incident_id"], "attached_to_closed"
                await ctx.store.transact(incident_id, lambda s, alert=alert: [ev("alert.attached", "alertmanager",
                                                                              alert=alert.model_dump(mode="json"))], conn=conn)
            elif incident_id:
                def attach(s: IncidentState, alert=alert):
                    events = [ev("alert.attached", "alertmanager", alert=alert.model_dump(mode="json"))]
                    return events
                state = await ctx.store.transact(incident_id, attach, conn=conn)
                if SEVERITY_ORDER.get(alert.severity, 3) < SEVERITY_ORDER.get(state.severity, 3):
                    await conn.execute("UPDATE incidents SET severity=%s WHERE id=%s", (alert.severity, incident_id))
                action = "attached"
            else:
                route = alert.labels.get("route")
                service = ROUTE_OWNER.get(route) if route else alert_service(alert)
                state = await create_incident(ctx, alert.summary, alert.severity, service, alerts=[alert], source="alertmanager", conn=conn)
                incident_id, action = state.incident_id, "created"
            await conn.execute(
                "INSERT INTO alerts (fingerprint, starts_at, incident_id, status, name, labels, annotations) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (alert.fingerprint, alert.starts_at, incident_id, alert.status, alert.name,
                 _json(alert.labels), _json(alert.annotations)),
            )
            results.append({"fingerprint": alert.fingerprint, "action": action, "incident_id": incident_id})
    return results


def _json(value):
    from .db import jsonb
    return jsonb(value)
