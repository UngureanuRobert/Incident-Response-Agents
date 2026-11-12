"""Postmortem report (Markdown) rendered from the event-sourced incident state."""

from __future__ import annotations

from datetime import datetime

from .domain.models import IncidentState


def _t(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC") if dt else "—"


def render_postmortem(state: IncidentState, events: list[dict] | None = None) -> str:
    lines = [f"# Incident {state.incident_id}: {state.title}", ""]
    lines += [
        f"- **Status:** {state.status.value}   **Severity:** {state.severity}   **Planner:** {state.planner}",
        f"- **Opened:** {_t(state.created_at)}   **Estimated onset:** {_t(state.start_time)}   **Resolved:** {_t(state.resolved_at)}",
        f"- **Budget used:** {state.budget.used_rounds} rounds, {state.budget.used_tool_calls} tool calls, "
        f"{state.budget.used_llm_calls} LLM calls, ${state.budget.used_cost_usd:.4f}",
        "",
    ]
    if state.alerts:
        lines += ["## Alerts", ""]
        for a in state.alerts.values():
            lines.append(f"- `{a.name}` ({a.severity}, {a.status}) — {a.summary} — started {_t(a.starts_at)}")
        lines.append("")
    if state.diagnosis:
        d = state.diagnosis
        lines += ["## Root cause", "", f"**{d.category}** in **{d.component}** (confidence {d.confidence:.2f}, planner {d.planner})", ""]
        if d.trigger:
            lines += [f"Trigger: {d.trigger}", ""]
        lines += [d.summary, ""]
        lines += ["### Supporting evidence", ""]
        for eid in d.evidence_ids:
            e = state.evidence.get(eid)
            if e:
                lines.append(f"- **{e.id}** [{e.source}/{e.signal}] {e.summary}")
        lines.append("")
    rejected = [h for h in state.hypotheses.values() if h.status == "rejected"]
    if rejected:
        lines += ["## Hypotheses ruled out", ""]
        for h in rejected:
            against = ", ".join(h.evidence_against) or "—"
            lines.append(f"- {h.category} @ {h.component}: {h.statement} (against: {against})")
        lines.append("")
    if state.actions:
        lines += ["## Remediation", ""]
        for a in state.actions.values():
            policy = a.policy.decision if a.policy else "?"
            lines.append(f"- **{a.id}** `{a.type}({a.target})` risk={a.risk} policy={policy} status=**{a.status}**"
                         + (f" — decided by {a.decided_by}" if a.decided_by else "") + f": {a.rationale}")
        lines.append("")
    if state.verification:
        v = state.verification
        lines += ["## Verification", "", f"{'PASSED' if v.passed else 'FAILED'} — {v.summary}", ""]
        for c in v.checks:
            lines.append(f"- {'✔' if c.get('ok') else '✘'} {c.get('check')}: {c.get('detail')}")
        lines.append("")
    if state.escalation_reason:
        lines += ["## Escalation", "", state.escalation_reason, ""]
    lines += ["## Investigation timeline", ""]
    for d in state.decisions:
        lines.append(f"- round {d.get('round')} ({d.get('planner')}): **{d.get('decision')}** — {d.get('assessment', '')[:300]}"
                     + (f" _(fallback: {d.get('fallback_reason')})_" if d.get("fallback_reason") else ""))
    lines.append("")
    lines += ["## Agent tasks", "", "| round | agent.focus | service | status | ms | evidence |", "|---|---|---|---|---|---|"]
    for t in sorted(state.tasks.values(), key=lambda t: (t.round, t.created_at)):
        lines.append(f"| {t.round} | {t.spec.agent}.{t.spec.focus} | {t.spec.service or '*'} | {t.status} | {t.duration_ms or ''} | "
                     f"{', '.join(t.evidence_ids)} |")
    lines.append("")
    lines += ["## All evidence", ""]
    for e in sorted(state.evidence.values(), key=lambda e: int(e.id[1:]) if e.id[1:].isdigit() else 0):
        lines.append(f"- **{e.id}** {'⚠' if e.polarity == 'anomaly' else '·'} [{e.source}/{e.signal}] {e.summary}")
    return "\n".join(lines) + "\n"
