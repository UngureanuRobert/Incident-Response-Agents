"""Heuristic planner: signature scoring + information-gain check selection (no LLM)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..domain.models import Decision, Diagnosis, Evidence, Hypothesis, IncidentState, TaskSpec
from ..domain.taxonomy import AGENT_FOCUSES
from .signatures import SIGNATURES, Signature

UNKNOWN_SCORE = 2.5
TEMPERATURE = 1.1
MAX_CANDIDATES = 6


@dataclass
class Scored:
    signature: Signature
    component: str
    score: float
    support: list[Evidence] = field(default_factory=list)
    against: list[Evidence] = field(default_factory=list)
    probability: float = 0.0

    @property
    def key(self) -> tuple[str, str]:
        return self.signature.category, self.component

    def sources(self) -> set[str]:
        return {e.source for e in self.support}


def _components(signature: Signature, evidence: list[Evidence]) -> set[str]:
    if len(signature.components) == 1:
        return set(signature.components)
    mentioned = {e.service for e in evidence} | {e.attributes.get("peer") for e in evidence} | {e.attributes.get("owner") for e in evidence}
    return {c for c in signature.components if c in mentioned}


def score_all(evidence: list[Evidence]) -> list[Scored]:
    scored: list[Scored] = []
    for signature in SIGNATURES:
        anchoring = len(signature.components) > 1
        for component in _components(signature, evidence):
            if signature.requires and not any(clue.matches(e, component) for clue in signature.requires for e in evidence):
                continue
            s = Scored(signature, component, signature.prior)
            anchored = not anchoring
            for clue in signature.support:
                matched = [e for e in evidence if clue.matches(e, component)]
                if matched:
                    best = max(matched, key=lambda e: e.strength)
                    s.score += clue.weight * best.strength
                    s.support.extend(m for m in matched if m not in s.support)
                    anchored = anchored or clue.where != "any"
            for clue in signature.against:
                matched = [e for e in evidence if clue.matches(e, component)]
                if matched:
                    best = max(matched, key=lambda e: e.strength)
                    s.score -= clue.weight * best.strength
                    s.against.extend(m for m in matched if m not in s.against)
            if s.support and anchored:
                scored.append(s)
    scored.sort(key=lambda s: -s.score)
    scored = scored[:MAX_CANDIDATES]
    exps = [math.exp(s.score / TEMPERATURE) for s in scored]
    unknown = math.exp(UNKNOWN_SCORE / TEMPERATURE)
    total = sum(exps) + unknown
    for s, x in zip(scored, exps, strict=True):
        s.probability = x / total
    return scored


def evidence_balance(evidence: list[Evidence], category: str, component: str) -> tuple[float, float, list[Evidence]]:
    """Weight of the signature model's clues for and against one hypothesis, and the contradicting evidence.

    Unlike `score_all` this looks at a single hypothesis, however unlikely, so a conclusion proposed by another planner can
    be checked against the evidence it did not cite."""
    best: tuple[float, float, list[Evidence]] | None = None
    for signature in SIGNATURES:
        if signature.category != category or component not in signature.components:
            continue
        for_w, against_w, against = 0.0, 0.0, []
        for clue in signature.support:
            matched = [e for e in evidence if clue.matches(e, component)]
            if matched:
                for_w += clue.weight * max(e.strength for e in matched)
        for clue in signature.against:
            matched = [e for e in evidence if clue.matches(e, component)]
            if matched:
                against_w += clue.weight * max(e.strength for e in matched)
                against.extend(m for m in matched if m not in against)
        if best is None or for_w - against_w > best[0] - best[1]:
            best = (for_w, against_w, against)
    return best or (0.0, 0.0, [])


def unknown_probability(scored: list[Scored]) -> float:
    return 1.0 - sum(s.probability for s in scored)


CHANGE_SIGNALS = ("recent_deployment", "config_change")


def _change_anchored(s: Scored) -> bool:
    return any(e.signal in CHANGE_SIGNALS and e.service == s.component for e in s.support)


def _observed(evidence: list[Evidence], signal: str, component: str | None) -> bool:
    return any(e.signal == signal and (component is None or e.service in (component, None) or e.attributes.get("peer") == component)
               for e in evidence)


def candidate_checks(state: IncidentState, scored: list[Scored]) -> list[tuple[float, TaskSpec]]:
    """Value of each not-yet-run check = sum over hypotheses of p(1-p) x weight of the clues it would reveal."""
    done = state.completed_checks() | {t.spec.key() for t in state.tasks.values() if t.status in ("queued", "running")}
    failed_twice = {k for k in {t.spec.key() for t in state.tasks.values()}
                    if sum(1 for t in state.tasks.values() if t.spec.key() == k and t.status in ("failed", "timed_out")) >= 2}
    evidence = state.current_evidence()
    values: dict[str, tuple[float, TaskSpec]] = {}
    unknown_mass = unknown_probability(scored)
    for s in scored:
        uncertainty = s.probability * (1 - s.probability) + 0.25 * unknown_mass * s.probability
        for agent, focus, scoped in s.signature.checks:
            needs_service = AGENT_FOCUSES[agent][focus][2]
            service = s.component if scoped else (s.signature.extra.get("scope_service") if needs_service else None)
            spec = TaskSpec(agent=agent, focus=focus, service=service,
                            reason=f"test '{s.signature.category}' on {s.component} (p={s.probability:.2f})")
            if spec.key() in done or spec.key() in failed_twice:
                continue
            revealed = set(AGENT_FOCUSES[agent][focus][1])
            weight = sum(c.weight for c in (*s.signature.support, *s.signature.against)
                         if c.signal in revealed and not _observed(evidence, c.signal, s.component if c.where == "component" else None))
            if weight <= 0:
                continue
            value = uncertainty * weight
            prev = values.get(spec.key())
            values[spec.key()] = (value + (prev[0] if prev else 0.0), prev[1] if prev else spec)
    return sorted(values.values(), key=lambda v: -v[0])


def trigger_for(s: Scored) -> str | None:
    for e in s.support:
        a = e.attributes
        if e.signal in ("recent_deployment",) and e.service == s.component:
            return f"deployment {s.component} revision {a.get('revision')} ({a.get('version')}): {a.get('change_cause')}"
        if e.signal == "schema_migration":
            return f"migration {a.get('migration')}"
        if e.signal == "blocking_lock":
            return f"session pid {a.get('blocker_pid')} ({a.get('blocker_app')})"
        if e.signal in ("secret_rotated", "secret_expired"):
            return f"secret {a.get('secret')}"
        if e.signal == "dominant_client":
            return f"client {a.get('client_id')}"
        if e.signal == "container_stopped":
            return f"{s.component} stopped"
    return None


def cause_probability(top: Scored, scored: list[Scored]) -> float:
    """Probability of the top hypothesis's root cause. One trigger (a client, a secret) seen at several components on the
    same request path is one cause: a scraper flooding the gateway and the catalog behind it must not split its
    probability between two "competing" hypotheses that call for the same remediation."""
    trigger = trigger_for(top)
    if trigger is None:
        return top.probability
    return min(1.0, sum(s.probability for s in scored if s.signature.category == top.signature.category and trigger_for(s) == trigger))


def to_hypotheses(state: IncidentState, scored: list[Scored], round_: int) -> list[Hypothesis]:
    existing = {(h.category, h.component): h for h in state.hypotheses.values()}
    out = []
    for s in scored:
        prev = existing.get(s.key)
        rejected = s.probability < 0.05 and len(s.against) > 0
        out.append(Hypothesis(
            id=prev.id if prev else "", category=s.signature.category, component=s.component,
            statement=s.signature.statement.format(component=s.component, category=s.signature.category),
            status="rejected" if rejected else "active", confidence=round(s.probability, 4),
            evidence_for=[e.id for e in s.support], evidence_against=[e.id for e in s.against],
            rationale=f"signature score {s.score:.2f}; supporting sources: {', '.join(sorted(s.sources()))}",
            trigger=trigger_for(s), round=round_,
        ))
    # Keep previously considered hypotheses visible, explicitly rejected when no longer supported.
    for key, prev in existing.items():
        if key not in {s.key for s in scored}:
            out.append(prev.model_copy(update={"status": "rejected", "confidence": 0.0,
                                                "rationale": "no remaining supporting evidence", "round": round_}))
    return out


class HeuristicPlanner:
    name = "heuristic"

    def __init__(self, conclude_confidence: float = 0.75, escalate_confidence: float = 0.45, min_sources: int = 2,
                 max_tasks: int = 4, max_observations: int = 2, observe_after_s: int = 45) -> None:
        self.conclude_confidence = conclude_confidence
        self.escalate_confidence = escalate_confidence
        self.min_sources = min_sources
        self.max_tasks = max_tasks
        self.max_observations = max_observations
        self.observe_after_s = observe_after_s

    def rank(self, state: IncidentState) -> list[Scored]:
        return score_all([e for e in state.current_evidence() if e.source not in ("verification", "remediation")])

    def reobservation(self, state: IncidentState, scored: list[Scored]) -> list[TaskSpec]:
        """Checks to repeat after a wait: the golden signals plus the discriminating checks of the leading hypotheses.

        A hypothesis tied to a change of its own component is re-tested even when an early check argued against it and
        pushed it out of the lead: a CPU regression or a leak ramps up after the rollout, and a rate over the last minute
        measured right after the alert can still look normal. The checks that produced the refuting evidence are repeated,
        metric ones first (rates and trends lag a rollout; a workload's state does not), ahead of the leaders' checks so
        the per-round task cap cannot drop them."""
        specs = [TaskSpec(agent="metrics", focus="golden_signals", reason="re-observe: are the symptoms developing?"),
                 TaskSpec(agent="logs", focus="error_patterns", reason="re-observe: new or growing error patterns")]
        leading = [s for s in scored[:3] if s.probability >= 0.05]
        retests: list[TaskSpec] = []
        for s in scored:
            if any(s is t for t in leading) or not s.against or not _change_anchored(s):
                continue
            for e in s.against:
                task = state.tasks.get(e.task_id or "")
                if task is not None:
                    retests.append(task.spec.model_copy(update={
                        "reason": f"re-test '{s.signature.category}' on {s.component}: refuted early, right after a change"}))
        retests.sort(key=lambda spec: spec.agent != "metrics")
        specs += [r for r in retests if r.agent == "metrics"]
        for s in leading[:1]:
            specs += self._checks_of(s)
        specs += [r for r in retests if r.agent != "metrics"]
        for s in leading[1:]:
            specs += self._checks_of(s)
        out, seen = [], set()
        for spec in specs:
            if spec.key() not in seen:
                seen.add(spec.key())
                out.append(spec)
        return out[: state.budget.max_tasks_per_round]

    @staticmethod
    def _checks_of(s: Scored) -> list[TaskSpec]:
        specs = []
        for agent, focus, scoped in s.signature.checks:
            needs_service = AGENT_FOCUSES[agent][focus][2]
            service = s.component if scoped else (s.signature.extra.get("scope_service") if needs_service else None)
            if needs_service and not service:
                continue
            specs.append(TaskSpec(agent=agent, focus=focus, service=service,
                                  reason=f"re-observe '{s.signature.category}' on {s.component} (p={s.probability:.2f})"))
        return specs

    async def decide(self, state: IncidentState, budget_reason: str | None = None) -> Decision:
        round_ = state.round
        scored = self.rank(state)
        hypotheses = to_hypotheses(state, scored, round_)
        top = scored[0] if scored else None
        p_top = cause_probability(top, scored) if top else 0.0
        p_unknown = unknown_probability(scored)
        assessment = (f"top hypothesis {top.signature.category}@{top.component} p={p_top:.2f} "
                      f"(sources: {', '.join(sorted(top.sources()))}); unknown p={p_unknown:.2f}") if top else "no hypothesis supported by evidence yet"
        if top and p_top >= self.conclude_confidence and len(top.sources()) >= self.min_sources:
            return Decision(round=round_, planner=self.name, assessment=assessment, hypotheses=hypotheses, decision="conclude",
                            conclusion=self._diagnosis(top, p_top))
        checks = [] if budget_reason else candidate_checks(state, scored)
        if checks and round_ < state.budget.max_rounds:
            tasks = [spec for value, spec in checks[: self.max_tasks] if value > 0.02]
            if tasks:
                return Decision(round=round_, planner=self.name, assessment=assessment + f"; next: {', '.join(t.key() for t in tasks)}",
                                hypotheses=hypotheses, decision="investigate", next_tasks=tasks)
        # Watchful waiting: slow-onset faults (leaks, plan regressions, CPU creep, surges) are often ambiguous right after
        # the alert. Re-observe a couple of times before settling for a partial conclusion or escalating.
        if not budget_reason and state.observations() < self.max_observations and round_ < state.budget.max_rounds:
            tasks = self.reobservation(state, scored)
            if tasks:
                return Decision(round=round_, planner=self.name, hypotheses=hypotheses, decision="observe", next_tasks=tasks,
                                observe_after_s=self.observe_after_s,
                                assessment=assessment + f"; no discriminating check left and evidence still developing: re-observing "
                                f"{len(tasks)} checks in {self.observe_after_s}s ({state.observations() + 1}/{self.max_observations})")
        if top and p_top >= self.escalate_confidence and len(top.sources()) >= 1:
            diagnosis = self._diagnosis(top, p_top)
            diagnosis.summary += " (concluded with partial confirmation: no further useful checks)"
            return Decision(round=round_, planner=self.name, assessment=assessment, hypotheses=hypotheses, decision="conclude",
                            conclusion=diagnosis)
        reason = budget_reason or "evidence does not single out a root cause and no further check is informative"
        return Decision(round=round_, planner=self.name, assessment=assessment, hypotheses=hypotheses, decision="escalate",
                        escalation_reason=reason)

    def _diagnosis(self, s: Scored, probability: float) -> Diagnosis:
        support = sorted(s.support, key=lambda e: -e.strength)
        cites = "; ".join(f"{e.id}: {e.summary}" for e in support[:5])
        return Diagnosis(
            category=s.signature.category, component=s.component, trigger=trigger_for(s),
            summary=f"{s.signature.statement.format(component=s.component, category=s.signature.category)}. Evidence — {cites}",
            confidence=round(probability, 4), evidence_ids=[e.id for e in support], planner=self.name,
        )
