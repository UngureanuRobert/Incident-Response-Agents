"""Core domain objects shared by every Incident Response Agents process.

Everything an agent learns ends up as structured objects in the incident state:
Evidence (with stable IDs), Hypotheses that cite evidence IDs, TaskRecords, ActionProposals.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class IncidentStatus(StrEnum):
    OPEN = "open"
    TRIAGING = "triaging"
    INVESTIGATING = "investigating"
    DIAGNOSED = "diagnosed"
    AWAITING_APPROVAL = "awaiting_approval"
    REMEDIATING = "remediating"
    VERIFYING = "verifying"
    RESOLVED = "resolved"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_STATUSES = {IncidentStatus.RESOLVED, IncidentStatus.ESCALATED, IncidentStatus.CANCELLED, IncidentStatus.FAILED}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


class Alert(BaseModel):
    fingerprint: str
    name: str
    status: str = "firing"
    severity: str = "high"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime
    ends_at: datetime | None = None

    @property
    def summary(self) -> str:
        return self.annotations.get("summary") or self.name


class Evidence(BaseModel):
    """One verifiable observation produced by a tool-backed agent."""

    id: str = ""
    source: Literal["metrics", "logs", "traces", "runtime", "changes", "database", "verification", "remediation"]
    agent: str
    task_id: str | None = None
    signal: str
    service: str | None = None
    summary: str
    polarity: Literal["anomaly", "normal"] = "anomaly"
    strength: float = Field(default=0.7, ge=0.0, le=1.0)
    value: float | None = None
    baseline: float | None = None
    unit: str | None = None
    observed_at: datetime = Field(default_factory=utcnow)
    attributes: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)


class Hypothesis(BaseModel):
    id: str = ""
    category: str
    component: str
    statement: str
    status: Literal["active", "confirmed", "rejected"] = "active"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_for: list[str] = Field(default_factory=list)
    evidence_against: list[str] = Field(default_factory=list)
    rationale: str = ""
    trigger: str | None = None
    round: int = 0


class TaskSpec(BaseModel):
    agent: str
    focus: str
    service: str | None = None
    hint: str | None = None
    reason: str | None = None

    def key(self) -> str:
        return f"{self.agent}.{self.focus}:{self.service or '*'}"


class TaskRecord(BaseModel):
    id: str
    round: int
    spec: TaskSpec
    status: Literal["queued", "running", "succeeded", "failed", "timed_out", "cancelled"] = "queued"
    attempt: int = 0
    worker: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    error: str | None = None
    summary: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    tool_calls: int = 0
    delay_s: float = 0.0  # scheduled start relative to dispatch (re-observation rounds)


class PolicyDecision(BaseModel):
    decision: Literal["requires_approval", "auto_approved", "blocked"]
    risk: Literal["none", "low", "medium", "high"]
    reasons: list[str] = Field(default_factory=list)


class ActionProposal(BaseModel):
    id: str = ""
    type: str
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    risk: Literal["none", "low", "medium", "high"] = "medium"
    rationale: str = ""
    hypothesis_id: str | None = None
    dry_run: dict[str, Any] | None = None
    preconditions: list[dict[str, Any]] = Field(default_factory=list)
    verification: dict[str, Any] = Field(default_factory=dict)
    policy: PolicyDecision | None = None
    status: Literal["proposed", "approved", "rejected", "blocked", "executing", "succeeded", "failed", "expired"] = "proposed"
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None
    result: dict[str, Any] | None = None
    proposed_by: str = "remediation-agent"
    created_at: datetime = Field(default_factory=utcnow)


class Diagnosis(BaseModel):
    category: str
    component: str
    trigger: str | None = None
    summary: str
    confidence: float
    evidence_ids: list[str] = Field(default_factory=list)
    hypothesis_id: str | None = None
    planner: str = "heuristic"
    recommendation: str | None = None
    concluded_at: datetime = Field(default_factory=utcnow)


class Budget(BaseModel):
    max_rounds: int = 8
    max_tasks_per_round: int = 6
    max_tool_calls: int = 250
    max_llm_calls: int = 30
    max_cost_usd: float = 2.0
    deadline_at: datetime | None = None
    used_rounds: int = 0
    used_tool_calls: int = 0
    used_llm_calls: int = 0
    used_tokens_in: int = 0
    used_tokens_out: int = 0
    used_cost_usd: float = 0.0

    def exhausted(self, now: datetime | None = None) -> str | None:
        now = now or utcnow()
        if self.used_rounds >= self.max_rounds:
            return "round budget exhausted"
        if self.used_tool_calls >= self.max_tool_calls:
            return "tool-call budget exhausted"
        if self.used_cost_usd >= self.max_cost_usd:
            return "LLM cost budget exhausted"
        if self.deadline_at and now >= self.deadline_at:
            return "investigation deadline reached"
        return None


class Verification(BaseModel):
    passed: bool
    checks: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    at: datetime = Field(default_factory=utcnow)


class Decision(BaseModel):
    """Output of a planner for one round (heuristic or LLM)."""

    round: int
    planner: str
    assessment: str
    hypotheses: list[Hypothesis]
    decision: Literal["investigate", "observe", "conclude", "escalate"]
    next_tasks: list[TaskSpec] = Field(default_factory=list)
    # "observe": the evidence is still developing; re-run next_tasks after this many seconds (watchful waiting).
    observe_after_s: int | None = None
    conclusion: Diagnosis | None = None
    escalation_reason: str | None = None
    fallback_reason: str | None = None
    llm: dict[str, Any] | None = None


class IncidentState(BaseModel):
    incident_id: str
    title: str
    severity: str = "high"
    service: str | None = None
    environment: str = "lab"
    status: IncidentStatus = IncidentStatus.OPEN
    planner: str = "heuristic"
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    start_time: datetime = Field(default_factory=utcnow)
    resolved_at: datetime | None = None
    alerts: dict[str, Alert] = Field(default_factory=dict)
    evidence: dict[str, Evidence] = Field(default_factory=dict)
    hypotheses: dict[str, Hypothesis] = Field(default_factory=dict)
    tasks: dict[str, TaskRecord] = Field(default_factory=dict)
    actions: dict[str, ActionProposal] = Field(default_factory=dict)
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    round: int = 0
    phase_round: int = 0
    next_evidence: int = 1
    next_hypothesis: int = 1
    next_action: int = 1
    diagnosis: Diagnosis | None = None
    verification: Verification | None = None
    budget: Budget = Field(default_factory=Budget)
    remediation_attempts: int = 0
    excluded_actions: list[str] = Field(default_factory=list)
    escalation_reason: str | None = None
    failure: str | None = None
    last_seq: int = 0

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def tasks_in_round(self, round_: int) -> list[TaskRecord]:
        return [t for t in self.tasks.values() if t.round == round_]

    def active_hypotheses(self) -> list[Hypothesis]:
        return sorted((h for h in self.hypotheses.values() if h.status != "rejected"), key=lambda h: -h.confidence)

    def decision_for(self, round_: int) -> dict[str, Any] | None:
        for d in self.decisions:
            if d.get("round") == round_:
                return d
        return None

    def completed_checks(self) -> set[str]:
        return {t.spec.key() for t in self.tasks.values() if t.status == "succeeded"}

    def superseded_tasks(self) -> set[str]:
        """Investigation tasks whose check was re-run successfully later (re-observation): their evidence is stale."""
        latest: dict[str, TaskRecord] = {}
        for t in self.tasks.values():
            if t.status == "succeeded" and t.round < 100:
                key = t.spec.key()
                if key not in latest or t.round > latest[key].round:
                    latest[key] = t
        current = {t.id for t in latest.values()}
        return {t.id for t in self.tasks.values() if t.status == "succeeded" and t.round < 100 and t.id not in current}

    def current_evidence(self) -> list[Evidence]:
        """Evidence that reflects the latest observation of each check."""
        stale = self.superseded_tasks()
        return [e for e in self.evidence.values() if e.task_id not in stale]

    def observations(self) -> int:
        return sum(1 for d in self.decisions if d.get("decision") == "observe")
