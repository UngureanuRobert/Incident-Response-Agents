"""Chaos test against the running Docker Compose stack: crash the control plane mid-incident and check the invariants.

    uv run python scripts/chaos.py                      # default scenario: pool_exhaustion_payment
    uv run python scripts/chaos.py --scenario conn_leak_payment

What it does, in one incident:
  1. resets the lab, waits for alerts to clear and for the baseline window, injects the fault;
  2. as soon as the incident exists, SIGKILLs the orchestrator and one worker while tasks are in flight, and starts them again
     only after their leases have expired (another process must take over the run and the tasks);
  3. when the incident waits for approval, approves the proposed action and SIGKILLs the executor immediately;
  4. waits for the incident to finish and checks:
     - the incident reached a terminal state with the expected diagnosis and was resolved;
     - every task of every round completed exactly once (no duplicate task.completed for a task id, no orphaned task);
     - the approved action executed exactly once (one action_executions row, one lab revision by the executor);
     - replaying the event log through the reducer reproduces the stored snapshot (event sourcing is consistent);
     - event sequence numbers are contiguous.
Exit code 0 when every invariant holds.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from incident_agents.domain.events import Event, replay  # noqa: E402

EXPECTED = {
    "pool_exhaustion_payment": ("db_pool_exhaustion", "payment"),
    "conn_leak_payment": ("db_connection_leak", "payment"),
    "bad_release_payment": ("bad_release_regression", "payment"),
    "memleak_catalog": ("memory_leak_oom", "catalog"),
}
TERMINAL = {"resolved", "escalated", "cancelled", "failed"}
LEASE_WAIT_S = 35  # run/task leases are 30 s


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


ENV = load_env()
API = httpx.Client(base_url="http://127.0.0.1:8000", headers={"X-API-Key": ENV.get("INCIDENT_AGENTS_ADMIN_KEY", "")}, timeout=30)
LAB = httpx.Client(base_url="http://127.0.0.1:8090", headers={"Authorization": f"Bearer {ENV.get('LAB_ADMIN_TOKEN', '')}"}, timeout=120)
PROM = httpx.Client(base_url="http://127.0.0.1:9090", timeout=10)


def log(msg: str) -> None:
    print(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {msg}", flush=True)


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True)


def firing_lab_alerts() -> int:
    rows = PROM.get("/api/v1/query", params={"query": 'ALERTS{alertstate="firing",env="lab"}'}).json()["data"]["result"]
    return len(rows)


def wait(predicate, timeout: float, interval: float = 2.0, what: str = ""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for {what}")


def incident_after(t0: datetime) -> str | None:
    for row in API.get("/v1/incidents", params={"limit": 5}).json()["incidents"]:
        if datetime.fromisoformat(row["created_at"]) > t0:
            return row["id"]
    return None


def get(incident_id: str) -> dict:
    return API.get(f"/v1/incidents/{incident_id}").json()


def events(incident_id: str) -> list[dict]:
    out, after = [], 0
    while True:
        rows = API.get(f"/v1/incidents/{incident_id}/events", params={"after": after, "limit": 2000}).json()["events"]
        if not rows:
            return out
        out += rows
        after = rows[-1]["seq"]


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="pool_exhaustion_payment", choices=sorted(EXPECTED))
    ap.add_argument("--warmup", type=int, default=225)
    args = ap.parse_args()
    expected = EXPECTED[args.scenario]

    log("reset lab")
    LAB.post("/v1/reset")
    reset_at = time.monotonic()
    wait(lambda: firing_lab_alerts() == 0, 300, 5, "alerts to clear")
    time.sleep(max(0, args.warmup - (time.monotonic() - reset_at)))
    t0 = datetime.now(UTC)
    log(f"inject {args.scenario}")
    LAB.post(f"/v1/faults/{args.scenario}").raise_for_status()
    incident_id = wait(lambda: incident_after(t0), 360, 0.1, "the incident")  # triage takes about a second: poll fast enough to catch it
    log(f"incident {incident_id} opened")

    wait(lambda: any(t["status"] in ("queued", "running") for t in get(incident_id)["tasks"].values()), 60, 0.05, "tasks in flight")
    log("SIGKILL orchestrator + worker-1 with tasks in flight")
    docker("kill", "incident-agents-orchestrator")
    docker("kill", "incident-agents-incident-agents-worker-1")
    time.sleep(LEASE_WAIT_S)
    log("restart orchestrator + worker-1 (leases have expired)")
    docker("start", "incident-agents-orchestrator")
    docker("start", "incident-agents-incident-agents-worker-1")

    state = wait(lambda: (s := get(incident_id))["status"] in TERMINAL | {"awaiting_approval"} and s, 900, 3, "a decision")
    action_id = None
    if state["status"] == "awaiting_approval":
        action_id = next(a["id"] for a in state["actions"].values() if a["status"] == "proposed")
        API.post(f"/v1/incidents/{incident_id}/actions/{action_id}/approve", json={"reason": "chaos test"}).raise_for_status()
        log(f"approved {action_id}; SIGKILL executor")
        time.sleep(0.3)
        docker("kill", "incident-agents-executor")
        time.sleep(LEASE_WAIT_S + 90)  # the restarted executor takes the action over when its 300 s lease expires
        log("restart executor")
        docker("start", "incident-agents-executor")
    state = wait(lambda: (s := get(incident_id))["status"] in TERMINAL and s, 900, 3, "the incident to finish")
    log(f"incident finished: {state['status']}")

    print("\ninvariants")
    ok = True
    diagnosis = state.get("diagnosis") or {}
    ok &= check("diagnosis", (diagnosis.get("category"), diagnosis.get("component")) == expected,
                f"{diagnosis.get('category')}@{diagnosis.get('component')} (expected {expected[0]}@{expected[1]})")
    ok &= check("resolved after remediation", state["status"] == "resolved", state["status"])

    rows = events(incident_id)
    seqs = [r["seq"] for r in rows]
    ok &= check("event sequence contiguous", seqs == list(range(1, len(seqs) + 1)), f"{len(seqs)} events")
    completed: dict[str, int] = {}
    for r in rows:
        if r["type"] == "task.completed":
            completed[r["payload"]["task_id"]] = completed.get(r["payload"]["task_id"], 0) + 1
    dupes = {k: v for k, v in completed.items() if v > 1}
    ok &= check("each task completed exactly once", not dupes, f"{len(completed)} tasks" + (f", duplicates {dupes}" if dupes else ""))
    orphans = [t["id"] for t in state["tasks"].values() if t["status"] in ("queued", "running")]
    ok &= check("no orphaned tasks", not orphans, ", ".join(orphans))

    if action_id:
        executions = [r for r in rows if r["type"] == "action.completed" and r["payload"].get("action_id") == action_id]
        ok &= check("approved action completed exactly once", len(executions) == 1,
                    f"{len(executions)} completion event(s), status {executions[0]['payload'].get('status') if executions else '-'}")
        target = state["actions"][action_id]["target"]
        changes = LAB.get("/v1/changes", params={"since": t0.timestamp()}).json()["changes"]
        by_executor = [c for c in changes if c.get("target") == target and "incident-agents-executor" in (c.get("actor") or "")]
        ok &= check("one change applied to the lab", len(by_executor) == 1, f"{len(by_executor)} change(s) by the executor on {target}")

    rebuilt = replay([Event(type=r["type"], actor=r["actor"], payload=r["payload"], at=r["created_at"]) for r in rows])
    stored = get(incident_id)
    same = (rebuilt.status.value == stored["status"] and set(rebuilt.tasks) == set(stored["tasks"])
            and set(rebuilt.evidence) == set(stored["evidence"]) and rebuilt.last_seq == stored["last_seq"]
            and {k: a.status for k, a in rebuilt.actions.items()} == {k: a["status"] for k, a in stored["actions"].items()})
    ok &= check("event log replays to the stored snapshot", same)
    print("\nRESULT:", "all invariants hold" if ok else "INVARIANT VIOLATED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
