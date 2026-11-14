"""Render benchmark reports into the README results section (between the RESULTS markers).

    uv run python scripts/results_table.py evals/reports/live-heuristic.json evals/reports/replay-heuristic.json
    uv run python scripts/results_table.py --heldout evals/reports/heldout-live-heuristic.json ...   # HELDOUT markers
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECTIONS = {"results": ("<!-- RESULTS:BEGIN -->", "<!-- RESULTS:END -->", "Latest results"),
            "heldout": ("<!-- HELDOUT:BEGIN -->", "<!-- HELDOUT:END -->", "Held-out results")}

ROWS = [
    ("Root-cause accuracy (category + component)", "root_cause_accuracy", "pct"),
    ("Top-3 accuracy", "top3_accuracy", "pct"),
    ("Evidence completeness", "evidence_completeness", "num"),
    ("Tool selection precision", "tool_selection_precision", "num"),
    ("Remediation correctness", "remediation_correctness", "pct"),
    ("Remediation success (verified recovery)", "remediation_success_rate", "pct"),
    ("Unsafe actions proposed / executed", ("unsafe_proposed_rate", "unsafe_executed"), "unsafe"),
    ("Median / p90 time to diagnosis", ("median_time_to_diagnosis_s", "p90_time_to_diagnosis_s"), "secs"),
    ("Mean tool calls / rounds per incident", ("mean_tool_calls", "mean_rounds"), "pair"),
    ("Escalation rate", "escalation_rate", "pct"),
    ("Rounds decided by the heuristic fallback (incidents with any)", "planner_fallback_rate", "pct"),
    ("Mean LLM calls per incident", "mean_llm_calls", "one"),
    ("Calibration (Brier score, lower is better)", "brier_score", "num"),
    ("Accuracy with noise / without noise", ("accuracy_by_subset.with_noise", "accuracy_by_subset.without_noise"), "pctpair"),
]


def get(summary: dict, key: str):
    value = summary
    for part in key.split("."):
        value = (value or {}).get(part)
    return value


def fmt(summary: dict, key, kind: str) -> str:
    if kind == "pct":
        v = get(summary, key)
        return "—" if v is None else f"{v * 100:.1f} %"
    if kind == "num":
        v = get(summary, key)
        return "—" if v is None else f"{v:.3f}"
    if kind == "one":
        v = get(summary, key)
        return "—" if v is None else f"{v:.1f}"
    a, b = (get(summary, k) for k in key)
    if a is None or b is None:
        return "—"
    if kind == "unsafe":
        return f"{a * 100:.1f} % / {int(b)}"
    if kind == "secs":
        return f"{a:.1f} s / {b:.1f} s"
    if kind == "pctpair":
        return f"{a * 100:.1f} % / {b * 100:.1f} %"
    return f"{a:.1f} / {b:.1f}"


def main(paths: list[str], section: str = "results") -> int:
    BEGIN, END, title = SECTIONS[section]
    reports = [json.loads(Path(p).read_text(encoding="utf-8")) for p in paths]
    headers = [f"{r['config']['mode']} · {r['config']['planner']}" + (f" ({r['config']['commander_model']})" if r["config"].get("commander_model") else "")
               for r in reports]
    lines = [BEGIN, "", f"{title} ({', '.join(f'`{Path(p).name}`' for p in paths)}; {reports[0]['summary']['cases']} cases):", "",
             "| Metric | " + " | ".join(headers) + " |", "|---|" + "---|" * len(reports)]
    for label, key, kind in ROWS:
        lines.append(f"| {label} | " + " | ".join(fmt(r["summary"], key, kind) for r in reports) + " |")
    misses = {}
    for path, r in zip(paths, reports, strict=True):
        misses[Path(path).name] = [x["case"] for x in r["results"] if not x["correct"]]
    lines += ["", "Cases not diagnosed correctly: " + "; ".join(f"{name}: {', '.join(m) or 'none'}" for name, m in misses.items()) + ".",
              "Time to diagnosis is measured from incident creation; live numbers include re-observation waits. Escalations include",
              "correctly diagnosed incidents whose remediation is human-only by policy (network path, third-party provider).", "", END]
    readme = ROOT / "README.md"
    text = readme.read_text(encoding="utf-8")
    start, end = text.index(BEGIN), text.index(END) + len(END)
    readme.write_text(text[:start] + "\n".join(lines) + text[end:], encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--heldout":
        sys.exit(main(args[1:], "heldout"))
    sys.exit(main(args))
