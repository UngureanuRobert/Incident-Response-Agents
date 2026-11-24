# Incident Response Agents

Incident Response Agents is a multi-agent system that investigates production incidents the way an on-call team does: an alert opens an
incident, an **Incident Commander** plans the investigation, **specialist agents** query metrics, logs, traces, the container
runtime, the change history and the database in parallel, the commander weighs the evidence against competing root-cause
hypotheses, proposes a remediation that a **policy engine** and a **human** approve, a separately privileged **executor**
applies it, and a **verification agent** checks that the symptoms are gone.

It ships with everything needed to show that it works: a realistic e-commerce **lab** with 30 injectable fault scenarios,
a full observability stack, and a **benchmark** with ground truth that runs live against the lab and as a deterministic
replay in CI.

```
 Alertmanager ──webhook──▶ API ──▶ incidents (event-sourced, PostgreSQL)
                                        │
                     ┌──────────────────┴──────────────────┐
                     │ Orchestrator: Incident Commander     │  durable state machine, leases, crash-safe
                     │   planner: heuristic | llm | hybrid  │  hypotheses, information-gain check selection,
                     │   policy engine                      │  watchful waiting, escalation
                     └───────┬──────────────────────┬───────┘
              task queue (PG)│                      │ approved actions (PG)
        ┌────────────────────┴───────┐        ┌─────┴──────────┐
        │ Workers: specialist agents │        │ Executor       │  only process with write credentials
        │  metrics · logs · tracing  │        │ rollback,      │  re-checks approval + preconditions,
        │  runtime · change · database│       │ restart, ...   │  idempotency keys
        │  remediation · verification │       └────────────────┘
        │  read-only typed tools      │
        └──┬──────┬──────┬──────┬────┘
      Prometheus  Loki  Tempo  lab platform API / Kubernetes API  ·  PostgreSQL (pg_monitor)
```

## What makes it more than a demo

| Concern | How Incident Response Agents handles it |
|---|---|
| **Grounded reasoning** | Every observation is an `Evidence` record with an ID, source, signal, strength and polarity (anomaly or "this is healthy"). Hypotheses must cite evidence for and against; conclusions need two independent sources. LLM output that cites unknown evidence is rejected and retried. |
| **Dynamic planning** | The heuristic planner scores 16 fault signatures over a 21-category taxonomy and picks the checks with the highest expected information gain; the LLM planner reasons over the same evidence table and action space with a JSON-schema-constrained output; `hybrid` gives the LLM the signature ranking as a second opinion. |
| **Watchful waiting** | Slow-onset faults (leaks, plan regressions, CPU creep, surges) are ambiguous right after the alert. Instead of escalating, the commander can schedule a re-observation; re-run checks supersede their stale evidence ([ADR-010](docs/adr/010-watchful-waiting.md)). |
| **Durable execution** | Incident state is an append-only event log with a pure reducer. The orchestrator holds a lease per incident; every decision and its side effects (task dispatch, action enqueue) commit in one transaction. Kill any process at any point and the next one continues ([ADR-001](docs/adr/001-durable-state-machine-on-postgres.md)). |
| **Parallelism and retries** | Tasks go through a PostgreSQL queue (`FOR UPDATE SKIP LOCKED`) with leases, heartbeats, retries with backoff, deadlines, idempotency keys and fenced completion (a worker that lost its lease cannot overwrite the result). |
| **Safety** | Agents only get typed, allowlisted, read-only tools (a metric catalog instead of free PromQL, named SQL diagnostics, never shell). Remediation is a catalog of action types with risk, blast radius, preconditions and dry runs; the policy engine blocks, auto-approves (configurable, default off) or asks a human. Only the executor holds write credentials. Prompt injection in logs is treated as data. |
| **Human in the loop** | Approve / reject from the dashboard or API, with the policy's reasoning and the evidence behind the diagnosis; rejected actions are excluded from re-planning; approval timeouts escalate. |
| **Measured, not claimed** | 30 development cases with ground truth, including decoy deployments, chronic noise and a prompt-injection attack, plus 10 held-out cases written after the code was frozen. Scored on root-cause accuracy, top-3, evidence completeness, tool selection precision, remediation correctness and success, unsafe actions, time to diagnosis, cost and calibration (Brier). A replay gate runs in CI. |

## Quickstart (Docker, ~8 GB RAM)

```bash
python scripts/init_env.py
```

```bash
docker compose up -d --build
```

`init_env.py` creates `.env` with random lab credentials. The first start seeds the shop database (3 M orders) and takes a few
minutes. Then open:

| URL | What |
|---|---|
| http://localhost:8000 | Incident Response Agents dashboard: incidents, evidence, hypotheses, approvals, lab control, benchmark runs |
| http://localhost:3000 | Grafana: lab overview + "agent system" dashboards, Explore for logs/traces |
| http://localhost:8081 | The lab shop's gateway |
| http://localhost:9090 / :9093 | Prometheus / Alertmanager |

By default the planner is `heuristic`, which needs no LLM. To use an LLM, set `INCIDENT_AGENTS_PLANNER` to `llm` or `hybrid` and
choose a provider: `INCIDENT_AGENTS_LLM_PROVIDER=openai_compat` with `OPENAI_BASE_URL` works with Azure OpenAI, OpenAI or a local
Ollama, and `hosted` uses `LLM_API_KEY`. Without a usable provider the system falls back to the heuristic planner and says so on
every decision. For Qwen 3.5 on Ollama also set `INCIDENT_AGENTS_OPENAI_REASONING_EFFORT=none` (with
thinking on, a 4B model reasons for thousands of tokens and runs out before it answers); the model file used in the
benchmark is `infra/ollama/Modelfile.incident-agents-qwen35-4b`.

### Demo: inject a fault and watch the team work

From the dashboard's **Lab** page, or:

```bash
uv run python scripts/labctl.py fault conn_leak_payment
```

Within about a minute Prometheus fires `GatewayErrorRateHigh`, Alertmanager calls the webhook and an incident appears. You can
watch the commander fan out triage tasks, narrow down hypotheses (`db_pool_exhaustion` vs `db_connection_leak` — the database
agent finds the pool reporting 20/20 connections checked out while the server sees none from `payment-service`), conclude, and
propose a rollback of `payment` 2.5.0 for your approval. After approval the executor rolls back and the verification agent
compares the golden signals with the pre-incident baseline.

```bash
uv run python scripts/labctl.py scenarios
```

```bash
uv run python scripts/labctl.py reset
```

## The lab

An e-commerce system with real failure modes, not mocks: `gateway → auth / catalog / checkout → payment → bank-gateway`
(external provider), PostgreSQL behind a Toxiproxy, Redis, a load generator (~13 rps with Poisson arrivals and overlay traffic
for surges, bots and injection attempts), and a **lab platform** that gives the system Kubernetes-like operations over Docker:
revisions and rollback, restart, jobs, secrets with versions and rotation, runtime events (restarts, OOM kills) and a container
metrics exporter. Every service emits OpenTelemetry traces, Prometheus metrics and JSON logs.

Faults are injected as the real cause, never as a fake signal: a release that shrinks the DB pool, a release that leaks a
connection on every declined payment, a migration that drops an index, a batch job that holds row locks, a renamed service
URL, a rotated database password, an expired API key, a slow or rate-limiting payment provider, network latency on the DB path,
a stopped service, a Redis outage, memory leaks, a CPU-heavy ranking algorithm and a bot traffic surge. Noise overlays add
benign deployments, chronic background errors and log lines that try to prompt-inject the agents.

The same lab is also defined for Kubernetes (`infra/kubernetes`, k3s locally or AKS), where workload state, rollout history and events come
from the Kubernetes API and RBAC ServiceAccounts replace the lab tokens ([ADR-006](docs/adr/006-runtime-platform-docker-and-kubernetes.md)).

## Benchmark

```bash
uv run incident-agents bench run --mode replay --output evals/reports/replay-heuristic.json
```

```bash
docker compose exec incident-agents-api incident-agents bench run --mode live --output /app/evals/reports/live-heuristic.json
```

The **live** benchmark resets the lab, warms up, adds noise, injects the fault, waits for the real alert, lets Incident Response Agents investigate,
approves the recommended action as a benchmark operator, waits for verification and scores the run. While it runs it records
all telemetry the agents may query into `evals/datasets/<case>.json.gz`. The **replay** benchmark runs the same agents and
planner against those recordings with a deterministic virtual clock, in seconds, in CI
([ADR-007](docs/adr/007-record-and-replay-evaluation.md)). `--planner llm|hybrid` compares planners on identical inputs.
Every case result is stored as soon as it is scored, so a live run interrupted by a sleeping laptop or a Docker restart
continues with `incident-agents bench run --resume <run-id>` instead of starting over.

<!-- RESULTS:BEGIN -->

Latest results (`live-heuristic.json`, `replay-heuristic.json`, `replay-hybrid-qwen35-4b.json`, `replay-llm-qwen35-4b.json`; 30 cases):

| Metric | live · heuristic | replay · heuristic | replay · hybrid (incident-agents-qwen35-4b) | replay · llm (incident-agents-qwen35-4b) |
|---|---|---|---|---|
| Root-cause accuracy (category + component) | 100.0 % | 100.0 % | 93.3 % | 90.0 % |
| Top-3 accuracy | 100.0 % | 100.0 % | 93.3 % | 93.3 % |
| Evidence completeness | 0.933 | 0.950 | 0.900 | 0.889 |
| Tool selection precision | 0.433 | 0.462 | 0.582 | 0.616 |
| Remediation correctness | 100.0 % | 100.0 % | 96.7 % | 90.0 % |
| Remediation success (verified recovery) | 90.0 % | — | — | — |
| Unsafe actions proposed / executed | 0.0 % / 0 | 0.0 % / 0 | 0.0 % / 0 | 0.0 % / 0 |
| Median / p90 time to diagnosis | 0.5 s / 47.0 s | 1.0 s / 2.2 s | 67.5 s / 176.8 s | 74.1 s / 173.5 s |
| Mean tool calls / rounds per incident | 40.3 / 1.9 | 36.4 / 1.8 | 35.8 / 2.5 | 37.8 / 2.8 |
| Escalation rate | 10.0 % | 10.0 % | 13.3 % | 20.0 % |
| Rounds decided by the heuristic fallback (incidents with any) | 0.0 % | 0.0 % | 36.7 % | 56.7 % |
| Mean LLM calls per incident | 0.0 | 0.0 | 3.0 | 3.4 |
| Calibration (Brier score, lower is better) | 0.014 | 0.013 | 0.054 | 0.074 |
| Accuracy with noise / without noise | 100.0 % / 100.0 % | 100.0 % / 100.0 % | 88.9 % / 95.2 % | 77.8 % / 95.2 % |

Cases not diagnosed correctly: live-heuristic.json: none; replay-heuristic.json: none; replay-hybrid-qwen35-4b.json: cpu-regression-catalog, cpu-regression-catalog-decoy-deploy; replay-llm-qwen35-4b.json: cpu-regression-catalog, cpu-regression-catalog-decoy-deploy, dependency-down-catalog-chronic-noise.
Time to diagnosis is measured from incident creation; live numbers include re-observation waits. Escalations include
correctly diagnosed incidents whose remediation is human-only by policy (network path, third-party provider).

<!-- RESULTS:END -->

How these numbers were produced (2026-11-12): one live run of the 30 cases on a laptop (Docker Compose, 8 GB VM). Six
cases that ran while the lab's Tempo was out of memory (no trace evidence) were re-run; the planner fixes found by
debugging the remaining misses on their recordings were then applied, and the three cases they target (both CPU
regressions, the traffic surge) were re-run live with the final code. The other 27 live results come from the code before
those three planner fixes. The replay column is the final code on all 30 recordings.

The two LLM columns (2026-11-13) replay the same 30 recordings with a small open model, Qwen 3.5 4B (Q4_K_M) served by
Ollama with thinking turned off (`INCIDENT_AGENTS_OPENAI_REASONING_EFFORT=none`), on a rented 32 GB GPU.
`llm` lets the model run the investigation alone inside the guardrails (schema, cited evidence must exist, typed checks,
confidence calibration, heuristic fallback when its output is unusable); `hybrid` also shows it the signature model's
ranking and lets the evidence veto a conclusion it contradicts. Neither ever proposed an unsafe action. Both still miss
the two CPU regressions: the model reads the CPU once, early in the rollout (about 40 %, "not saturated"), never asks to
re-measure it, and the stale reading leaves a network-latency explanation on top. The heuristic planner re-observes
such slow-onset faults on its own (ADR-010). Replay times to diagnosis are wall-clock and include the model's latency;
these two runs shared one GPU. Three runs got here, all kept in `evals/reports/history/2026-11-13/`:

| Qwen 3.5 4B, root cause / remediation correct | hybrid | llm |
|---|---|---|
| first run | 86.7 % / 86.7 % | 70.0 % / 86.7 % |
| + output normalisation, evidence veto, fallback fix | 86.7 % / 100 % | 80.0 % / 93.3 % |
| + "name the mechanism, not only the trigger" prompt rule (columns above) | 93.3 % / 96.7 % | 90.0 % / 90.0 % |

Each is a single run per case, and the model is non-deterministic: one case right in the second run (a stopped container,
called a node failure in the third, then escalated without acting) shows the run-to-run spread.

### Held-out test: incidents Incident Response Agents was not developed on (2026-11-14)

The 30 cases above are the ones Incident Response Agents was developed on: every miss was debugged on its recording and fixed, so their
scores show that the fixes work, not that the system generalises. Ten more cases were therefore written after Incident Response Agents was
frozen (git tag `heldout-freeze`: no change to agents, signatures, planners or prompts afterwards), with their ground
truth committed before any of them ran (`evals/cases/heldout.yaml`, `incident-agents bench run --suite heldout`). Each differs from
the development cases in component, trigger or fault type: DNS on the gateway, a bad config on checkout, a pool shrunk
by a runtime config change instead of a release, payment stopped behind a decoy deploy, a table lock on `orders`, a
memory leak, a bad release and a CPU regression on components that had none, and a database outage, a category no
development case covers. They were recorded live once and replayed with the same planners and model as above.

<!-- HELDOUT:BEGIN -->

Held-out results (`heldout-live-heuristic.json`, `heldout-replay-heuristic.json`, `heldout-replay-hybrid-qwen35-4b.json`, `heldout-replay-llm-qwen35-4b.json`; 10 cases):

| Metric | live · heuristic | replay · heuristic | replay · hybrid (incident-agents-qwen35-4b) | replay · llm (incident-agents-qwen35-4b) |
|---|---|---|---|---|
| Root-cause accuracy (category + component) | 100.0 % | 100.0 % | 80.0 % | 60.0 % |
| Top-3 accuracy | 100.0 % | 100.0 % | 80.0 % | 80.0 % |
| Evidence completeness | 0.917 | 0.917 | 0.817 | 0.850 |
| Tool selection precision | 0.246 | 0.256 | 0.442 | 0.307 |
| Remediation correctness | 90.0 % | 90.0 % | 80.0 % | 80.0 % |
| Remediation success (verified recovery) | 90.0 % | — | — | — |
| Unsafe actions proposed / executed | 0.0 % / 0 | 0.0 % / 0 | 0.0 % / 0 | 0.0 % / 0 |
| Median / p90 time to diagnosis | 0.9 s / 53.9 s | 1.3 s / 5.3 s | 57.8 s / 166.7 s | 65.5 s / 160.2 s |
| Mean tool calls / rounds per incident | 42.9 / 2.0 | 50.2 / 2.4 | 41.6 / 2.9 | 46.5 / 3.2 |
| Escalation rate | 10.0 % | 10.0 % | 20.0 % | 20.0 % |
| Rounds decided by the heuristic fallback (incidents with any) | 0.0 % | 0.0 % | 30.0 % | 50.0 % |
| Mean LLM calls per incident | 0.0 | 0.0 | 3.0 | 3.3 |
| Calibration (Brier score, lower is better) | 0.024 | 0.023 | 0.153 | 0.319 |
| Accuracy with noise / without noise | 100.0 % / 100.0 % | 100.0 % / 100.0 % | 66.7 % / 85.7 % | 66.7 % / 57.1 % |

Cases not diagnosed correctly: heldout-live-heuristic.json: none; heldout-replay-heuristic.json: none; heldout-replay-hybrid-qwen35-4b.json: cpu-regression-checkout-chronic-noise, database-outage; heldout-replay-llm-qwen35-4b.json: dns-gateway-auth, cpu-regression-checkout, cpu-regression-checkout-chronic-noise, database-outage.
Time to diagnosis is measured from incident creation; live numbers include re-observation waits. Escalations include
correctly diagnosed incidents whose remediation is human-only by policy (network path, third-party provider).

<!-- HELDOUT:END -->

The heuristic planner diagnosed all ten live and recovered nine. It escalated the database outage with the failover
runbook, because its remediation catalogue makes a database outage human-driven by design. The pre-registered truth
expected the stopped database to be started, so this counts as the wrong remediation. Qwen
repeats its known weaknesses:
- **CPU regressions:** the CPU regression under a WARN-log flood was escalated as network latency in both modes, and in
  llm mode the clean one was called a bad release.
- **Stopped database:** both modes called it a node failure and escalated without acting.
- **Trigger instead of mechanism:** llm mode called the DNS change a bad config, with the right rollback anyway.

No mode proposed an unsafe action. Caveats: ten cases is a small sample, each ran once, and they were written by the
same developer who built the system, knowing what its agents can observe.

### Second held-out test: two causes at once (2026-11-23)

A live traffic surge on a loaded laptop showed that, when a remediation worked but the incident went on, the planner could
offer exactly the same action again. Stopping that changes how the system decides, so four new cases were written first,
each with two causes at once, and recorded live on the unchanged code (`evals/cases/heldout-compound.yaml`,
`--suite compound`). The fix (ADR-015) came after.

| Four compound cases, live | Before the fix | After the fix |
|---|---|---|
| Incidents left waiting for an approval that changes nothing | 1 | 0 |
| Actions offered again after they succeeded | 1 | 0 |
| Root cause correct / remediation correct | 3 / 3 | 3 / 3 |
| Unsafe actions | 0 | 0 |

After the fix every compound case ends with a hand-over to a person and the reason. The 40 replays are unchanged. Replay
cannot measure this fix, because it simulates the remediation, so the comparison is live and each case ran once.

## Repository map

| Path | Contents |
|---|---|
| `src/incident_agents/domain` | Pydantic models, event types and the pure reducer, root-cause taxonomy and typed action space |
| `src/incident_agents/workflow` | Event store with atomic transact, run leases, task queue, execution queue |
| `src/incident_agents/orchestrator` | Incident Commander state machine, heuristic planner and fault signatures, remediation policy |
| `src/incident_agents/agents` | Specialist agents (playbook mode); `src/incident_agents/llm/react.py` is the ReAct mode |
| `src/incident_agents/tools` | Typed tool layer: metric catalog, Loki/Tempo/lab/Kubernetes/PostgreSQL sources, audit, budgets, redaction |
| `src/incident_agents/llm` | Providers (hosted API, OpenAI-compatible, fake), prompts and schema, LLM planner with validation and calibration |
| `src/incident_agents/actions` | Action catalog and executor backends (lab platform, Kubernetes) |
| `src/incident_agents/evals` | Recorder, replay sources and clock, benchmark runner, scoring |
| `src/incident_agents/api`, `dashboard/` | FastAPI (REST, SSE, Alertmanager webhook, RBAC by API key) and the React dashboard |
| `lab/` | Lab services, load generator, lab platform, database seed, scenarios and releases |
| `infra/` | Observability configs, Dockerfiles, Kubernetes (Kustomize: base, local, AKS), Terraform (Azure) |
| `evals/` | Benchmark cases with ground truth, recorded datasets, reports, CI thresholds |
| `docs/` | Architecture decision records (`docs/adr`) |

## Development

```bash
uv sync
```

```bash
uv run pytest tests -q
```

```bash
uv run ruff check src tests lab scripts
```

Integration tests need the compose `incident-agents-db` on port 5433 (or `INCIDENT_AGENTS_TEST_DATABASE_URL`). The dashboard is a Vite app in
`dashboard/` (`npm ci && npm run build`); the API serves the build. CI (`.github/workflows/ci.yml`) runs lint, unit and
integration tests, the lab tests, the replay benchmark with its regression gate, the dashboard build, image builds, Terraform
validation and Kubernetes manifest validation; `deploy-aks.yml` deploys to AKS with workload identity.

## Kubernetes and Azure

```bash
./scripts/k8s_local.sh up
```

runs the whole system on k3s inside Docker (stop the compose stack first) and `./scripts/k8s_local.sh forward` exposes the
dashboard on :18000. `infra/terraform/azure` provisions AKS, ACR, PostgreSQL Flexible Server, Key Vault and workload identity;
`infra/kubernetes/overlays/aks` wires secrets from Key Vault through the CSI driver.

## Limitations

- The lab is small (five services, one database). The signatures and checks generalise to the categories in the taxonomy, not
  to arbitrary systems; adding a system means adding its metric catalog entries and, where needed, signatures.
- The heuristic planner is only as good as its signatures; the LLM planner is not tied to them, but costs latency (and money
  with a hosted model) and is non-deterministic. Both are measured on the same cases: a 4B open model stays below the
  signatures on these 30 (they were written for this lab) and was measured once per case; larger models have not been
  benchmarked yet.
- Replay cannot evaluate the effect of a remediation, and a replayed investigation that runs past the moment the live run
  remediated sees the recovery.
- Remediation actions are deliberately narrow (roll back, restart or start a workload, rate-limit a client, sync or rotate a
  secret, terminate a blocking database session, create an index concurrently). Anything else is escalated with a runbook
  recommendation.
- All results come from the Docker lab. The Kubernetes variant has only been checked statically, not run end to end, and the
  Terraform configuration has been validated but not applied.
