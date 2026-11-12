"""Change Agent: deployments, config diffs, schema migrations and secret rotations before the incident."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from ..domain.models import IncidentState, TaskSpec
from ..tools.base import ToolContext
from ..tools.sources import from_ts
from .base import Agent, AgentReport

LOOKBACK = timedelta(minutes=30)
ROLLBACK_CAUSE = re.compile(r"^(rollback|roll back|restore|revert)", re.I)
ROLLOUT_KINDS = ("deployment", "rollback", "config_change")
# A rollout replaced at least this long before the onset was not the running revision when the incident began.
SUPERSEDED_MARGIN = timedelta(minutes=1)


def proximity_strength(minutes_before_onset: float) -> float:
    """Changes right before (or just after) the onset are the most suspicious."""
    if -3 <= minutes_before_onset <= 10:
        return 0.85
    if minutes_before_onset <= 20:
        return 0.6
    return 0.4


class ChangeAgent(Agent):
    name = "change"

    def _deployment(self, ctx: ToolContext, service: str, at: datetime, details: dict, change_cause: str, kind: str) -> list:
        minutes = (ctx.onset - at).total_seconds() / 60
        diff = details.get("diff") or {}
        when = f"{abs(minutes):.1f} min {'before' if minutes >= 0 else 'after'} the estimated onset"
        image = diff.get("image")
        out = [self.evidence(
            ctx, "recent_rollback" if kind == "rollback" else "recent_deployment", service,
            f"{service} {kind} to revision {details.get('revision')} ({details.get('version')}) {when}: {change_cause}"
            + (f"; image {image[0]} -> {image[1]}" if image else ""),
            strength=proximity_strength(minutes), value=round(minutes, 2), unit="min_before_onset",
            revision=details.get("revision"), from_revision=details.get("from_revision"), version=details.get("version"),
            change_cause=change_cause, image_changed=bool(image), env_changed=sorted((diff.get("env") or {}).keys()),
            kind=kind, minutes_before_onset=round(minutes, 2), at=at.isoformat())]
        if kind == "rollback":
            out[0].strength = 0.3
            return out  # a rollback restores a known-good revision; its env diff is not a new configuration change
        for key, (old, new) in (diff.get("env") or {}).items():
            out.append(self.evidence(
                ctx, "config_change", service, f"{service} config {key}: {old!r} -> {new!r} (revision {details.get('revision')}, {when})",
                strength=proximity_strength(minutes), key=key, old=old, new=new, revision=details.get("revision"),
                minutes_before_onset=round(minutes, 2)))
        return out

    async def _secrets(self, ctx: ToolContext) -> list:
        lab = ctx.telemetry.lab
        secrets = await ctx.call("lab", "secrets", {}, lab.secrets, lambda s: {"secrets": len(s)})
        out = []
        now = ctx.now
        for s in secrets:
            stale = [c for c in s.get("consumers", []) if not c.get("up_to_date")]
            rotated_at = from_ts(s["last_rotated_at"]) if s.get("last_rotated_at") else None
            if stale and rotated_at:
                minutes = (ctx.onset - rotated_at).total_seconds() / 60
                out.append(self.evidence(
                    ctx, "secret_rotated", stale[0]["workload"],
                    f"secret {s['name']} rotated to v{s['current_version']} {abs(minutes):.1f} min {'before' if minutes >= 0 else 'after'} onset by "
                    f"{s.get('rotated_by')}, but {', '.join(c['workload'] + ' still uses v' + str(c.get('version_in_use')) for c in stale)}",
                    strength=0.9, secret=s["name"], current_version=s["current_version"],
                    stale_consumers=[c["workload"] for c in stale], minutes_before_onset=round(minutes, 2)))
            if s.get("expires_at") and s["expires_at"] < now.timestamp():
                expired = from_ts(s["expires_at"])
                consumers = [c["workload"] for c in s.get("consumers", [])]
                out.append(self.evidence(
                    ctx, "secret_expired", consumers[0] if consumers else None,
                    f"secret {s['name']} (v{s['current_version']}, used by {', '.join(consumers)}) expired at {expired.isoformat()}",
                    strength=0.9, secret=s["name"], expired_at=expired.isoformat(), consumers=consumers))
        return out

    async def focus_recent_changes(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        lab = ctx.telemetry.lab
        since = ctx.onset - LOOKBACK
        changes = await ctx.call("lab", "changes", {"since": since.isoformat()}, lambda: lab.changes(since, None),
                                 lambda c: {"changes": len(c)})
        report = AgentReport()
        rollouts = sorted((c for c in changes if c["kind"] in ROLLOUT_KINDS), key=lambda c: c["at"])
        for change in changes:
            at = from_ts(change["at"])
            details = change.get("details") or {}
            if change["kind"] in ROLLOUT_KINDS:
                replaced_by = next((c for c in rollouts if c["target"] == change["target"] and c["at"] > change["at"]), None)
                if replaced_by and from_ts(replaced_by["at"]) < ctx.onset - SUPERSEDED_MARGIN:
                    minutes = (ctx.onset - at).total_seconds() / 60
                    report.evidence.append(self.evidence(
                        ctx, "superseded_change", change["target"],
                        f"{change['target']} {change['kind']} to revision {details.get('revision')} ({details.get('version')}) "
                        f"{minutes:.1f} min before onset was replaced by revision {(replaced_by.get('details') or {}).get('revision')} "
                        f"before the incident began: not running when it started",
                        polarity="normal", strength=0.5, revision=details.get("revision"),
                        replaced_by=(replaced_by.get("details") or {}).get("revision"), minutes_before_onset=round(minutes, 2)))
                    continue
                report.evidence.extend(self._deployment(ctx, change["target"], at, details,
                                                        details.get("change_cause", change["summary"]), change["kind"]))
            elif change["kind"] == "schema_migration":
                minutes = (ctx.onset - at).total_seconds() / 60
                report.evidence.append(self.evidence(
                    ctx, "schema_migration", "shop-db",
                    f"schema migration {details.get('name')} applied by {change['actor']} {abs(minutes):.1f} min {'before' if minutes >= 0 else 'after'} onset: {details.get('statement', '')}",
                    strength=proximity_strength(minutes), migration=details.get("name"), statement=details.get("statement"),
                    minutes_before_onset=round(minutes, 2)))
        report.evidence.extend(await self._secrets(ctx))
        if not any(e.polarity == "anomaly" for e in report.evidence):
            report.evidence.append(self.evidence(
                ctx, "no_recent_changes", None, f"no deployments, config changes, migrations or secret rotations in the {int(LOOKBACK.total_seconds() // 60)} min before the incident",
                polarity="normal", strength=0.75))
        report.data = {"changes": changes}
        report.summary = "; ".join(e.summary for e in report.evidence[:4])
        return report

    async def focus_config_diff(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        lab = ctx.telemetry.lab
        svc = spec.service or ""
        history = await ctx.call("lab", "rollout_history", {"workload": svc}, lambda: lab.history(svc), lambda h: {"revisions": len(h)})
        report = AgentReport()
        if history:
            latest = history[-1]
            at = from_ts(latest["deployed_at"])
            if at >= ctx.onset - LOOKBACK:
                # Only the declared cause says it was a rollback: re-deploying a version that ran before can just as well be
                # a bad release shipped again.
                kind = "rollback" if ROLLBACK_CAUSE.match(latest.get("change_cause") or "") else "deployment"
                report.evidence.extend(self._deployment(ctx, svc, at, latest, latest.get("change_cause", ""), kind))
            else:
                report.evidence.append(self.evidence(ctx, "no_recent_changes", svc, f"{svc} last deployed {at.isoformat()} (revision {latest['revision']})",
                                                     polarity="normal", strength=0.7))
        report.data = {"history": history[-5:]}
        report.summary = "; ".join(e.summary for e in report.evidence[:3]) or f"no rollout history for {svc}"
        return report

    async def focus_secrets(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        report = AgentReport(evidence=await self._secrets(ctx))
        if not report.evidence:
            report.evidence.append(self.evidence(ctx, "secrets_normal", None, "all secrets current, unexpired and in sync with consumers",
                                                 polarity="normal", strength=0.7))
        report.summary = "; ".join(e.summary for e in report.evidence)
        return report
