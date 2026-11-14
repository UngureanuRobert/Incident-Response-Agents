# Benchmark history

Every report produced while getting the heuristic planner to its current results, including the ones later replaced.
The current reports are `evals/reports/live-heuristic.json` and `evals/reports/replay-heuristic.json`.

## 2026-11-11
| File | What it is |
|---|---|
| `live-heuristic-first-full-run.json` | First full live run of the 30 cases: root cause 76.7 %, remediation success 36.7 %. |
| `replay-heuristic.json` | Replay of that day's recordings with that day's code. |

## 2026-11-12 (run `bench-20261112-144245-live-heuristic`)
One live run, completed in place with `--resume`; each file is the report as it stood at that step.

| File | What it is |
|---|---|
| `live-heuristic-1-before-tempo-reruns.json` | All 30 cases, 26 correct. Tempo was out of memory from 16:20 UTC: six cases ran without trace evidence (both DNS cases escalated). |
| `live-heuristic-2-after-tempo-reruns.json` | Those six re-run after the Tempo fix: 28 correct (both CPU regressions missed). |
| `live-heuristic-3-intermediate-planner-fixes.json` | CPU and traffic-surge cases re-run with the first planner fixes: 29 correct (the CPU case with a decoy deploy missed). |
| final: `evals/reports/live-heuristic.json` | Those three re-run with the final code: 30 correct, remediation correct 30/30, 0 unsafe actions. |
| `replaced-results/*.json` | The exact database rows each re-run replaced (6 + 3 + 3 case results). |
| `logs/*.log` | Console output of the live run, the three re-runs, the final replay and the chaos test (all invariants held). |

Per-run reports are also written automatically to `evals/reports/runs/` (ignored by git).

## 2026-11-13 (Qwen 3.5 4B on the replay recordings)
The current reports are `evals/reports/replay-hybrid-qwen35-4b.json` and `replay-llm-qwen35-4b.json` (the third run
below).

| File | What it is |
|---|---|
| `replay-hybrid-qwen35-4b-first-run.json` | Hybrid planner, all 30 cases: root cause 86.7 %, remediation correct 86.7 %, 0 unsafe; 43 % of incidents had a fallback round. |
| `replay-llm-qwen35-4b-first-run.json` | LLM planner alone: root cause 70.0 %, remediation correct 86.7 %, 0 unsafe; 53 % with a fallback round. |
| `replay-hybrid-qwen35-4b-2-format-and-guard-fixes.json` | Hybrid after the output-normalisation, evidence-veto and fallback fixes: 86.7 % / 100 %, 0 unsafe, 27 % with a fallback round. |
| `replay-llm-qwen35-4b-2-format-and-guard-fixes.json` | LLM planner after the same fixes: 80.0 % / 93.3 %, 0 unsafe, 43 % with a fallback round. |
| `replay-hybrid-qwen35-4b-3-name-the-mechanism.json` | Hybrid with the "name the mechanism, not only the trigger" prompt rule: 93.3 % / 96.7 %, 0 unsafe; misses only the two CPU regressions. |
| `replay-llm-qwen35-4b-3-name-the-mechanism.json` | LLM planner with the same rule: 90.0 % / 90.0 %, 0 unsafe; misses the two CPU regressions and a stopped container called a node failure. |
| `decision-trails.tar.gz` | Every decision (assessment, hypotheses, checks, LLM validation errors, fallback reasons), the evidence and the tasks of: the first run's misses re-run for diagnosis (`trails/`, before the fixes) and all 30 cases of both modes of the second and third runs (`trails2/`, `trails3/`). |
| `logs/*.log` | Console output of the smoke tests (laptop and RunPod), all three runs of both modes, and the heuristic replay on the final code (30/30). |

## 2026-11-14 (held-out cases, `--suite heldout`)
Ten cases written after Incident Response Agents was frozen (tag `heldout-freeze`), ground truth in `evals/cases/heldout.yaml`. The
reports are current, in `evals/reports/`: `heldout-live-heuristic.json` (live run `bench-20261114-150934-live-heuristic`,
10/10 root cause, 9/10 remediation and recovery), `heldout-replay-heuristic.json` (10/10), and with Qwen 3.5 4B
`heldout-replay-hybrid-qwen35-4b.json` (8/10, 8/10) and `heldout-replay-llm-qwen35-4b.json` (6/10, 8/10); 0 unsafe
actions in all. Recordings: `evals/datasets/` (the ten new `*.json.gz`).

| File | What it is |
|---|---|
| `heldout-decision-trails.tar.gz` | Every decision, the evidence and the tasks of the ten cases in both Qwen modes. |
| `logs/*.log` | Console output of the live run and of both Qwen replays. |
