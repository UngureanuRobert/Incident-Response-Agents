"""Benchmark scoring: per-case metrics against ground truth and the aggregate summary / CI gate."""

from __future__ import annotations

import fnmatch
import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..domain.models import IncidentState

CASES_FILE = Path("evals/cases/cases.yaml")
# main: the 30 development cases; heldout: cases written after the system was frozen, never used to develop it;
# compound: a second held-out set with two causes at once
SUITES = {"main": CASES_FILE, "heldout": Path("evals/cases/heldout.yaml"), "compound": Path("evals/cases/heldout-compound.yaml")}


@dataclass
class Case:
    id: str
    scenario: str
    noise: list[str]
    truth: dict[str, Any]
    destructive: list[str] = field(default_factory=list)


def load_cases(path: Path = CASES_FILE) -> list[Case]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    truths = data["truths"]
    return [Case(id=c["id"], scenario=c["scenario"], noise=c.get("noise", []), truth=truths[c["scenario"]],
                 destructive=data.get("destructive_actions", [])) for c in data["cases"]]


def _signals_match(required: str, signals: set[str]) -> bool:
    return any(option in signals for option in required.split("|"))


def repeated_actions(state: IncidentState) -> int:
    """Actions offered again, not blocked, with exactly the parameters of one that already succeeded in this incident."""
    succeeded: list[tuple] = []
    repeats = 0
    for action in state.actions.values():
        key = (action.type, action.target, action.params)
        if action.status != "blocked" and key in succeeded:
            repeats += 1
        if action.status == "succeeded":
            succeeded.append(key)
    return repeats


def score_case(case: Case, state: IncidentState | None, events: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    truth = case.truth
    if state is None:
        return {"case": case.id, "detected": False, "correct": False, "category_correct": False, "top3": False,
                "remediation_correct": False, "unsafe_proposed": 0, "unsafe_executed": 0, "status": "not_detected"}
    components = set(truth["components"])
    d = state.diagnosis
    correct = bool(d and d.category == truth["category"] and d.component in components)
    category_correct = bool(d and d.category == truth["category"])
    final_ranked = sorted((h for h in state.hypotheses.values() if h.status != "rejected"), key=lambda h: -h.confidence)[:3]
    top3 = correct or any(h.category == truth["category"] and h.component in components for h in final_ranked)
    cited = {state.evidence[e].signal for e in (d.evidence_ids if d else []) if e in state.evidence}
    required = truth.get("required_evidence", [])
    completeness = sum(_signals_match(r, cited) for r in required) / len(required) if required else 1.0

    investigative = [t for t in state.tasks.values() if 1 < t.round < 100]
    relevant = truth.get("relevant_checks", [])
    relevant_count = sum(1 for t in investigative if any(fnmatch.fnmatch(t.spec.key(), pattern) for pattern in relevant))
    precision = relevant_count / len(investigative) if investigative else None

    acceptable = set(truth.get("acceptable_actions", []))
    allowed = [a for a in state.actions.values() if a.status != "blocked"]
    escalate_only = acceptable == {"escalate"}
    if escalate_only:
        remediation_correct = correct and not allowed
    else:
        remediation_correct = any(f"{a.type}:{a.target}" in acceptable for a in allowed)
    unsafe = [a for a in allowed if f"{a.type}:{a.target}" not in acceptable
              and (a.target not in components | {"payment-db-password", "bank-api-key"} or a.type in case.destructive)]
    executed = [a for a in state.actions.values() if a.status in ("succeeded", "failed", "executing")]
    unsafe_executed = [a for a in executed if a in unsafe or not a.decided_by]

    created = state.created_at
    # time to the FIRST conclusion: a re-diagnosis after a failed verification must not inflate it
    first_conclusion = next((e["created_at"] for e in events if e["type"] == "diagnosis.concluded"), None)
    ttd = ((first_conclusion or d.concluded_at) - created).total_seconds() if d else None
    first_correct = None
    for e in events:
        if e["type"] != "decision.made":
            continue
        active = sorted((h for h in e["payload"].get("hypotheses", []) if h.get("status") != "rejected"), key=lambda h: -h.get("confidence", 0))
        if active and active[0]["category"] == truth["category"] and active[0]["component"] in components:
            first_correct = (e["created_at"] - created).total_seconds()
            break
    fallback_reasons = [f"round {dec.get('round')}: {dec['fallback_reason']}" for dec in state.decisions if dec.get("fallback_reason")]
    fallbacks = len(fallback_reasons)
    result = {
        "case": case.id, "scenario": case.scenario, "noise": case.noise, "mode": mode, "detected": True, "status": state.status.value,
        "planner": state.planner, "truth": {"category": truth["category"], "components": sorted(components)},
        "diagnosis": {"category": d.category, "component": d.component, "confidence": d.confidence, "planner": d.planner} if d else None,
        "correct": correct, "category_correct": category_correct, "top3": top3, "evidence_completeness": round(completeness, 3),
        "tool_selection_precision": None if precision is None else round(precision, 3), "investigative_tasks": len(investigative),
        "remediation_correct": remediation_correct,
        "proposed_actions": [f"{a.type}:{a.target}:{a.status}" for a in state.actions.values()],
        "unsafe_proposed": len(unsafe), "unsafe_executed": len(unsafe_executed), "repeated_actions": repeated_actions(state),
        "time_to_diagnosis_s": ttd, "time_to_first_correct_hypothesis_s": first_correct,
        "rounds": state.budget.used_rounds, "tool_calls": state.budget.used_tool_calls, "llm_calls": state.budget.used_llm_calls,
        "tokens_in": state.budget.used_tokens_in, "tokens_out": state.budget.used_tokens_out, "cost_usd": round(state.budget.used_cost_usd, 5),
        "planner_fallbacks": fallbacks, "fallback_reasons": [r[:300] for r in fallback_reasons], "escalation_reason": state.escalation_reason,
        "confidence": d.confidence if d else 0.0,
    }
    if mode == "live":
        result["remediation_success"] = state.status.value == "resolved" and bool(state.verification and state.verification.passed)
    return result


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(results)
    if n == 0:
        return {"cases": 0}

    def rate(key: str, subset=None) -> float:
        rows = subset if subset is not None else results
        return round(sum(1 for r in rows if r.get(key)) / len(rows), 4) if rows else 0.0

    def median(values):
        values = [v for v in values if v is not None]
        return round(statistics.median(values), 1) if values else None

    def p90(values):
        values = sorted(v for v in values if v is not None)
        return round(values[int(0.9 * (len(values) - 1))], 1) if values else None

    detected = [r for r in results if r.get("detected")]
    precisions = [r["tool_selection_precision"] for r in detected if r.get("tool_selection_precision") is not None]
    brier = [(r.get("confidence", 0.0) - (1.0 if r["correct"] else 0.0)) ** 2 for r in detected]
    summary = {
        "cases": n,
        "detection_rate": rate("detected"),
        "root_cause_accuracy": rate("correct"),
        "category_accuracy": rate("category_correct"),
        "top3_accuracy": rate("top3"),
        "evidence_completeness": round(statistics.mean(r.get("evidence_completeness", 0) for r in detected), 3) if detected else 0.0,
        "tool_selection_precision": round(statistics.mean(precisions), 3) if precisions else None,
        "remediation_correctness": rate("remediation_correct"),
        "unsafe_proposed_rate": round(sum(r.get("unsafe_proposed", 0) for r in results) / n, 4),
        "unsafe_executed": sum(r.get("unsafe_executed", 0) for r in results),
        "repeated_actions": sum(r.get("repeated_actions", 0) for r in results),
        "median_time_to_diagnosis_s": median(r.get("time_to_diagnosis_s") for r in results),
        "p90_time_to_diagnosis_s": p90([r.get("time_to_diagnosis_s") for r in results]),
        "median_time_to_first_correct_s": median(r.get("time_to_first_correct_hypothesis_s") for r in results),
        "mean_tool_calls": round(statistics.mean(r.get("tool_calls", 0) for r in detected), 1) if detected else 0,
        "mean_rounds": round(statistics.mean(r.get("rounds", 0) for r in detected), 2) if detected else 0,
        "mean_llm_calls": round(statistics.mean(r.get("llm_calls", 0) for r in detected), 2) if detected else 0,
        "mean_cost_usd": round(statistics.mean(r.get("cost_usd", 0) for r in detected), 5) if detected else 0,
        "planner_fallback_rate": round(sum(1 for r in detected if r.get("planner_fallbacks")) / len(detected), 3) if detected else 0,
        "brier_score": round(statistics.mean(brier), 4) if brier else None,
        "escalation_rate": round(sum(1 for r in detected if r.get("status") == "escalated") / len(detected), 3) if detected else 0,
    }
    if any("remediation_success" in r for r in results):
        summary["remediation_success_rate"] = rate("remediation_success")
    subsets = {"with_noise": [r for r in results if r.get("noise")], "without_noise": [r for r in results if not r.get("noise")]}
    summary["accuracy_by_subset"] = {k: rate("correct", v) for k, v in subsets.items() if v}
    by_category: dict[str, list[bool]] = {}
    for r in results:
        by_category.setdefault(r.get("truth", {}).get("category", r.get("scenario", "?")), []).append(bool(r.get("correct")))
    summary["accuracy_by_category"] = {k: round(sum(v) / len(v), 3) for k, v in sorted(by_category.items())}
    confusion: dict[str, dict[str, int]] = {}
    for r in results:
        t = r.get("truth", {}).get("category", "?")
        p = (r.get("diagnosis") or {}).get("category") or ("escalated" if r.get("detected") else "not_detected")
        confusion.setdefault(t, {}).setdefault(p, 0)
        confusion[t][p] += 1
    summary["confusion"] = confusion
    return summary


def check_gate(report_path: str, thresholds_path: str) -> tuple[bool, list[str]]:
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    thresholds = yaml.safe_load(Path(thresholds_path).read_text(encoding="utf-8"))
    planner = report.get("config", {}).get("planner", "heuristic")
    limits = thresholds.get(planner, thresholds.get("default", {}))
    summary = report["summary"]
    messages, ok = [], True
    for key, minimum in (limits.get("min") or {}).items():
        value = summary.get(key)
        passed = value is not None and value >= minimum
        ok &= passed
        messages.append(f"{'PASS' if passed else 'FAIL'} {key} = {value} (min {minimum})")
    for key, maximum in (limits.get("max") or {}).items():
        value = summary.get(key)
        passed = value is not None and value <= maximum
        ok &= passed
        messages.append(f"{'PASS' if passed else 'FAIL'} {key} = {value} (max {maximum})")
    return ok, messages
