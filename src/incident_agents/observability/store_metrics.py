"""Whole-number gauges computed from the event store when Prometheus scrapes the API."""

from __future__ import annotations

from typing import Any

from ..domain.models import IncidentStatus
from .metrics import BLOCKED_ACTIONS_24H, INCIDENTS_24H, MEDIAN_TTD_24H


async def refresh_store_metrics(pool: Any) -> None:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT status, count(*) AS n FROM incidents WHERE created_at >= now() - interval '24 hours' GROUP BY status")).fetchall()
        blocked = await (await conn.execute(
            "SELECT count(*) AS n FROM incident_events WHERE type = 'action.proposed' "
            "AND payload->'action'->>'status' = 'blocked' AND created_at >= now() - interval '24 hours'")).fetchone()
        median = await (await conn.execute(
            "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (diagnosis->>'concluded_at')::timestamptz - created_at)) AS s "
            "FROM incidents WHERE diagnosis IS NOT NULL AND created_at >= now() - interval '24 hours'")).fetchone()
    counts = {r["status"]: r["n"] for r in rows}
    for status in IncidentStatus:
        INCIDENTS_24H.labels(status=status.value).set(counts.get(status.value, 0))
    BLOCKED_ACTIONS_24H.set(blocked["n"])
    MEDIAN_TTD_24H.set(float("nan") if median["s"] is None else float(median["s"]))
