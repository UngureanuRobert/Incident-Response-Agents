"""LLM Incident Commander (modes: llm, hybrid).

The model proposes; code disposes:
  * output is schema-constrained JSON, then validated semantically (cited evidence must exist,
    checks must be in the typed action space, categories/components must be known);
  * invalid output is retried with the validation errors fed back, then the round falls back to the
    heuristic planner (recorded as a fallback);
  * confidence is calibrated: support from a single source is capped, strong contradicting
    evidence caps it further, and "conclude" requires independent corroboration.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, ValidationError

from ..domain.models import Decision, Diagnosis, Hypothesis, IncidentState, TaskSpec
from ..domain.taxonomy import valid_task
from ..observability.metrics import LLM_CALLS, LLM_COST, LLM_LATENCY, LLM_TOKENS
from ..orchestrator.heuristic import HeuristicPlanner
from .prompts import SYSTEM_PROMPT, decision_schema, user_prompt
from .providers import LLMError, LLMProvider, LLMResult

log = logging.getLogger("incident_agents.llm.planner")

SINGLE_SOURCE_CAP = 0.6
CONTRADICTED_CAP = 0.5


class _Hyp(BaseModel):
    category: str
    component: str
    statement: str
    status: str
    confidence: float
    evidence_for: list[str]
    evidence_against: list[str]
    rationale: str


class _Check(BaseModel):
    agent: str
    focus: str
    service: str | None
    reason: str


class _Conclusion(BaseModel):
    category: str
    component: str
    trigger: str | None
    summary: str
    evidence_ids: list[str]
    confidence: float


class _Output(BaseModel):
    assessment: str
    hypotheses: list[_Hyp]
    decision: str
    next_checks: list[_Check]
    observe_after_s: int | None = None
    conclusion: _Conclusion | None
    escalation_reason: str | None


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])


class LLMPlanner:
    def __init__(self, provider: LLMProvider, settings, heuristic: HeuristicPlanner, hybrid: bool) -> None:
        self.provider = provider
        self.settings = settings
        self.heuristic = heuristic
        self.hybrid = hybrid
        self.name = "hybrid" if hybrid else "llm"
        self.schema = decision_schema()

    # ------------------------------------------------------------------ validation
    def _validate(self, out: _Output, state: IncidentState) -> list[str]:
        errors: list[str] = []
        known = set(state.evidence)
        for h in out.hypotheses:
            bad = [e for e in h.evidence_for + h.evidence_against if e not in known]
            if bad:
                errors.append(f"hypothesis {h.category}@{h.component} cites unknown evidence {bad}")
            if h.status == "active" and not h.evidence_for:
                errors.append(f"active hypothesis {h.category}@{h.component} cites no supporting evidence")
            if not 0.0 <= h.confidence <= 1.0:
                errors.append(f"confidence of {h.category}@{h.component} must be within [0, 1]")
        if out.decision not in ("investigate", "observe", "conclude", "escalate"):
            errors.append(f"invalid decision {out.decision!r}")
        if out.decision == "observe" and state.observations() >= self.settings.max_observations:
            errors.append(f"observation limit reached ({self.settings.max_observations}); investigate, conclude or escalate")
        if out.decision in ("investigate", "observe"):
            if not out.next_checks:
                errors.append(f"decision is {out.decision} but next_checks is empty")
            for c in out.next_checks:
                problem = valid_task(c.agent, c.focus, c.service)
                if problem:
                    errors.append(f"check {c.agent}.{c.focus}({c.service}): {problem}")
        if out.decision == "conclude":
            if out.conclusion is None:
                errors.append("decision is conclude but conclusion is null")
            else:
                bad = [e for e in out.conclusion.evidence_ids if e not in known]
                if bad:
                    errors.append(f"conclusion cites unknown evidence {bad}")
                if not out.conclusion.evidence_ids:
                    errors.append("conclusion cites no evidence")
        total = sum(h.confidence for h in out.hypotheses if h.status == "active")
        if total > 1.05:
            errors.append(f"active hypothesis confidences sum to {total:.2f} (> 1)")
        return errors

    def _calibrate(self, state: IncidentState, confidence: float, evidence_for: list[str], evidence_against: list[str]) -> tuple[float, str]:
        sources = {state.evidence[e].source for e in evidence_for if e in state.evidence}
        strong_against = [e for e in evidence_against if e in state.evidence and state.evidence[e].strength >= 0.8]
        notes = []
        if len(sources) < 2 and confidence > SINGLE_SOURCE_CAP:
            confidence = SINGLE_SOURCE_CAP
            notes.append(f"capped at {SINGLE_SOURCE_CAP}: single evidence source")
        if strong_against and confidence > CONTRADICTED_CAP:
            confidence = CONTRADICTED_CAP
            notes.append(f"capped at {CONTRADICTED_CAP}: contradicted by {strong_against}")
        return confidence, "; ".join(notes)

    # ------------------------------------------------------------------ decision
    async def decide(self, state: IncidentState, budget_reason: str | None = None) -> Decision:
        b = state.budget
        if budget_reason or b.used_llm_calls >= b.max_llm_calls or b.used_cost_usd >= b.max_cost_usd:
            decision = await self.heuristic.decide(state, budget_reason)
            decision.fallback_reason = budget_reason or "LLM budget exhausted"
            return decision
        ranking = None
        if self.hybrid:
            ranking = [{"category": s.signature.category, "component": s.component, "probability": s.probability,
                        "sources": sorted(s.sources())} for s in self.heuristic.rank(state)[:5]]
        messages: list[dict[str, Any]] = [self.provider.user(user_prompt(state, ranking))]
        calls: list[dict[str, Any]] = []
        last_error = ""
        for attempt in range(1, self.settings.llm_max_attempts + 1):
            try:
                result = await self.provider.complete(model=self.settings.commander_model, system=SYSTEM_PROMPT, messages=messages,
                                                      json_schema=self.schema, max_tokens=12000, effort=self.settings.commander_effort)
            except LLMError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                calls.append({"purpose": "commander", "provider": self.provider.name, "model": self.settings.commander_model,
                              "ok": False, "error": last_error[:300], "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "latency_ms": 0})
                LLM_CALLS.labels(purpose="commander", model=self.settings.commander_model, status="error").inc()
                break
            self._metrics(result)
            try:
                out = _Output.model_validate(_extract_json(result.text))
                errors = self._validate(out, state)
            except (ValueError, ValidationError) as exc:
                out, errors = None, [f"output is not valid JSON for the schema: {str(exc)[:400]}"]
            calls.append(result.record("commander", ok=not errors, error="; ".join(errors)[:500] if errors else None))
            if not errors and out is not None:
                return self._to_decision(state, out, calls, attempt)
            last_error = "; ".join(errors)
            messages += [result.assistant_message,
                         self.provider.user("Your previous answer was rejected by validation:\n- " + "\n- ".join(errors)
                                            + "\nReturn a corrected JSON answer.")]
        decision = await self.heuristic.decide(state, None)
        decision.fallback_reason = f"{self.name} planner output unusable: {last_error[:400]}"
        decision.llm = {"calls": calls}
        return decision

    def _metrics(self, result: LLMResult) -> None:
        LLM_CALLS.labels(purpose="commander", model=result.model, status="ok").inc()
        LLM_TOKENS.labels(model=result.model, kind="input").inc(result.usage.input_tokens)
        LLM_TOKENS.labels(model=result.model, kind="output").inc(result.usage.output_tokens)
        LLM_TOKENS.labels(model=result.model, kind="cache_read").inc(result.usage.cache_read_tokens)
        LLM_COST.labels(model=result.model).inc(result.cost_usd)
        LLM_LATENCY.labels(purpose="commander", model=result.model).observe(result.latency_ms / 1000)

    def _to_decision(self, state: IncidentState, out: _Output, calls: list[dict[str, Any]], attempts: int) -> Decision:
        hypotheses: list[Hypothesis] = []
        notes: list[str] = []
        for h in out.hypotheses:
            confidence, note = self._calibrate(state, h.confidence, h.evidence_for, h.evidence_against)
            if note:
                notes.append(f"{h.category}@{h.component}: {note}")
            hypotheses.append(Hypothesis(category=h.category, component=h.component, statement=h.statement,
                                         status="rejected" if h.status == "rejected" else "active", confidence=round(confidence, 4),
                                         evidence_for=h.evidence_for, evidence_against=h.evidence_against,
                                         rationale=h.rationale + (f" [calibration: {note}]" if note else ""), round=state.round))
        decision_type = out.decision
        conclusion = None
        tasks = [TaskSpec(agent=c.agent, focus=c.focus, service=c.service, reason=c.reason) for c in out.next_checks]
        assessment = out.assessment
        if decision_type == "conclude" and out.conclusion:
            c = out.conclusion
            confidence, note = self._calibrate(state, c.confidence, c.evidence_ids, [])
            sources = {state.evidence[e].source for e in c.evidence_ids if e in state.evidence}
            enough = confidence >= self.settings.conclude_confidence and len(sources) >= self.settings.min_independent_sources
            if not enough:
                done = state.completed_checks()
                fallback_checks = [spec for _, spec in self._heuristic_checks(state) if spec.key() not in done]
                if fallback_checks and state.round < state.budget.max_rounds:
                    decision_type, tasks = "investigate", fallback_checks[:3]
                    assessment += f" [policy: conclusion needs >= {self.settings.min_independent_sources} independent sources and confidence >= {self.settings.conclude_confidence}; investigating further]"
            if decision_type == "conclude":
                conclusion = Diagnosis(category=c.category, component=c.component, trigger=c.trigger, summary=c.summary,
                                       confidence=round(confidence, 4), evidence_ids=c.evidence_ids, planner=self.name)
        llm = {"calls": calls, "attempts": attempts, "calibration": notes}
        return Decision(round=state.round, planner=self.name, assessment=assessment, hypotheses=hypotheses, decision=decision_type,
                        next_tasks=tasks if decision_type in ("investigate", "observe") else [], conclusion=conclusion,
                        observe_after_s=(out.observe_after_s or self.settings.observe_after_seconds) if decision_type == "observe" else None,
                        escalation_reason=out.escalation_reason if decision_type == "escalate" else None, llm=llm)

    def _heuristic_checks(self, state: IncidentState):
        from ..orchestrator.heuristic import candidate_checks

        return candidate_checks(state, self.heuristic.rank(state))
