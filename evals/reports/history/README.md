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
