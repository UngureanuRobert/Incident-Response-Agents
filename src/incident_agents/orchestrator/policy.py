"""Action policy: what may be proposed, what needs a human, what is blocked outright."""

from __future__ import annotations

from ..actions.catalog import ACTION_TYPES, RISK_ORDER
from ..domain.models import ActionProposal, IncidentState, PolicyDecision

MIN_CONFIDENCE_FOR_ACTION = 0.6
SECRET_CONSUMERS = {"payment-db-password": {"payment"}, "bank-api-key": {"payment"}}
DB_CATEGORIES = {"db_lock_contention", "slow_query_missing_index"}


def evaluate(action: ActionProposal, state: IncidentState, auto_approve_max_risk: str = "none") -> PolicyDecision:
    reasons: list[str] = []
    spec = ACTION_TYPES.get(action.type)
    if spec is None:
        return PolicyDecision(decision="blocked", risk="high", reasons=[f"action type {action.type!r} is not in the catalog"])
    risk = spec.risk
    if action.type == "restart_workload" and action.target in ("shop-db",):
        return PolicyDecision(decision="blocked", risk="high", reasons=["restarting the primary database is never automated"])
    if action.target not in spec.targets:
        reasons.append(f"target {action.target!r} is not allowed for {action.type}")
    diagnosis = state.diagnosis
    if diagnosis is None:
        reasons.append("no diagnosis")
    else:
        if diagnosis.confidence < MIN_CONFIDENCE_FOR_ACTION:
            reasons.append(f"diagnosis confidence {diagnosis.confidence:.2f} below {MIN_CONFIDENCE_FOR_ACTION}")
        allowed_targets = {diagnosis.component}
        if diagnosis.category in DB_CATEGORIES:
            allowed_targets.add("shop-db")
        if diagnosis.category == "traffic_surge":
            allowed_targets.add("gateway")
        if diagnosis.category == "redis_outage":
            allowed_targets.add("redis")
        for secret, consumers in SECRET_CONSUMERS.items():
            if diagnosis.component in consumers:
                allowed_targets.add(secret)
        if action.target not in allowed_targets:
            reasons.append(f"blast radius: {action.target} is not the diagnosed component ({diagnosis.component})")
    if f"{action.type}:{action.target}" in state.excluded_actions:
        reasons.append("an operator already rejected this action for this incident")
    if any(a.status == "succeeded" and (a.type, a.target, a.params) == (action.type, action.target, action.params)
           for a in state.actions.values()):
        reasons.append("this exact action already succeeded in this incident and did not resolve it")
    failed_preconditions = [p for p in action.preconditions if not p.get("ok", True)]
    if failed_preconditions:
        reasons.append("failed preconditions: " + ", ".join(p["check"] for p in failed_preconditions))
    if reasons:
        return PolicyDecision(decision="blocked", risk=risk, reasons=reasons)
    if RISK_ORDER[risk] <= RISK_ORDER.get(auto_approve_max_risk, 0) and auto_approve_max_risk != "none":
        return PolicyDecision(decision="auto_approved", risk=risk, reasons=[f"risk {risk} <= auto-approve threshold {auto_approve_max_risk}"])
    return PolicyDecision(decision="requires_approval", risk=risk,
                          reasons=[f"{risk}-risk write action: human approval required ({'irreversible' if not spec.reversible else 'reversible'})"])
