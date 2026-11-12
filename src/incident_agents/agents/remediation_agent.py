"""Remediation Agent: turns the diagnosis into concrete, dry-run-checked action proposals (read-only)."""

from __future__ import annotations

from typing import Any

from ..actions.catalog import candidate_actions, escalation_recommendation
from ..domain.models import IncidentState, TaskSpec
from ..tools.base import ToolContext, ToolError
from .base import Agent, AgentReport

SUSPECT_SIGNALS = ("recent_deployment", "config_change")


def suspect_revision(incident: IncidentState, component: str) -> int | None:
    """The revision the diagnosis blames: the deployment or config change it cites, else the strongest such anomaly."""
    cited = set(incident.diagnosis.evidence_ids) if incident.diagnosis else set()
    candidates = [e for e in incident.evidence.values()
                  if e.signal in SUSPECT_SIGNALS and e.service == component and e.polarity == "anomaly"
                  and isinstance(e.attributes.get("revision"), int)]
    if not candidates:
        return None
    return max(candidates, key=lambda e: (e.id in cited, e.strength, e.attributes["revision"])).attributes["revision"]


def _spec(revision: dict[str, Any]) -> tuple[Any, Any]:
    return revision.get("image"), revision.get("env")


class RemediationAgent(Agent):
    name = "remediation"

    async def focus_plan(self, spec: TaskSpec, ctx: ToolContext, incident: IncidentState) -> AgentReport:
        report = AgentReport()
        diagnosis = incident.diagnosis
        if diagnosis is None:
            report.summary = "no diagnosis to remediate"
            return report
        lab = ctx.telemetry.lab
        proposals = []
        for action in candidate_actions(diagnosis, incident):
            checks = []
            try:
                if action.type == "rollback_deployment":
                    # Roll back to what ran before the blamed change, never to "the previous revision": after an earlier
                    # rollback the previous revision IS the bad release (the classic double `rollout undo`).
                    suspect = suspect_revision(incident, action.target)
                    to_revision, still_running = None, True
                    if suspect is not None:
                        history = sorted(await ctx.call("lab", "history", {"workload": action.target},
                                                        lambda a=action: lab.history(a.target), lambda r: {"revisions": len(r)}),
                                         key=lambda r: r["revision"])
                        blamed = next((r for r in history if r["revision"] == suspect), None)
                        earlier = [r for r in history if r["revision"] < suspect and (blamed is None or _spec(r) != _spec(blamed))]
                        to_revision = earlier[-1]["revision"] if earlier else None
                        still_running = blamed is None or not history or _spec(history[-1]) == _spec(blamed)
                    dry = await ctx.call("lab", "dry_run_rollback", {"workload": action.target, "to_revision": to_revision},
                                         lambda a=action, rev=to_revision: lab.dry_run_rollback(a.target, rev),
                                         lambda r: {"target_revision": r["target"]["revision"]})
                    action.dry_run = dry
                    action.params["to_revision"] = dry["target"]["revision"]
                    checks.append({"check": "previous revision exists", "ok": True,
                                   "detail": f"revision {dry['current']['revision']} ({dry['current']['version']}) -> {dry['target']['revision']} ({dry['target']['version']})"})
                    if suspect is not None:
                        checks.append({"check": "the blamed change is still running", "ok": still_running,
                                       "detail": f"blamed revision {suspect}; running revision {dry['current']['revision']} ({dry['current']['version']})"})
                        checks.append({"check": "rollback target predates the blamed change", "ok": dry["target"]["revision"] < suspect,
                                       "detail": f"target revision {dry['target']['revision']}, blamed revision {suspect}"})
                    checks.append({"check": "rollback reverts the suspicious change", "ok": bool(dry.get("diff")), "detail": dry.get("diff")})
                elif action.type == "terminate_db_session":
                    dry = await ctx.call("lab", "dry_run_terminate", {"pid": action.params["pid"]},
                                         lambda a=action: lab.dry_run_terminate(int(a.params["pid"])), lambda r: {"allowed": r.get("allowed")})
                    action.dry_run = dry
                    checks.append({"check": "session is not a protected/superuser session", "ok": bool(dry.get("allowed")), "detail": dry.get("session")})
                elif action.type in ("start_workload", "restart_workload"):
                    w = await ctx.call("runtime", "workload", {"name": action.target}, lambda a=action: lab.workload(a.target),
                                       lambda r: {"status": r.get("status")})
                    action.dry_run = {"current_state": w.get("status"), "effect": f"{action.type.split('_')[0]} {action.target}"}
                    checks.append({"check": "workload exists", "ok": True, "detail": w.get("status")})
                elif action.type in ("sync_secret", "rotate_secret"):
                    secrets = await ctx.call("lab", "secrets", {}, lab.secrets, lambda r: {"secrets": len(r)})
                    meta = next((s for s in secrets if s["name"] == action.target), None)
                    stale = [c["workload"] for c in (meta or {}).get("consumers", []) if not c.get("up_to_date")]
                    action.dry_run = {"secret": meta, "will_redeploy": stale or [c["workload"] for c in (meta or {}).get("consumers", [])]}
                    checks.append({"check": "secret exists", "ok": meta is not None, "detail": meta and f"v{meta['current_version']}"})
                elif action.type == "create_index":
                    action.dry_run = {"statement": f"CREATE INDEX CONCURRENTLY {action.params['name']} ON {action.params['table']} "
                                                   f"({', '.join(action.params['columns'])})", "locks": "none blocking writes (CONCURRENTLY)"}
                    checks.append({"check": "index definition derived from slow statement", "ok": True, "detail": action.params})
                elif action.type == "set_rate_limit":
                    action.dry_run = {"effect": f"gateway returns 429 to client {action.params['client_id']} above {action.params['rps']} req/s",
                                      "deployment": "new gateway revision with RATE_LIMITS updated"}
                    checks.append({"check": "single client identified", "ok": True, "detail": action.params["client_id"]})
            except ToolError as exc:
                checks.append({"check": "dry-run", "ok": False, "detail": str(exc)[:300]})
            action.preconditions = checks
            action.verification = {"service": diagnosis.component, "category": diagnosis.category}
            proposals.append(action.model_dump(mode="json"))
        recommendation = escalation_recommendation(diagnosis)
        report.data = {"proposals": proposals, "escalation_recommendation": recommendation}
        report.summary = (f"{len(proposals)} candidate action(s): " + ", ".join(f"{p['type']}({p['target']})" for p in proposals)
                          if proposals else f"no safe automated action for {diagnosis.category}; escalate")
        return report
