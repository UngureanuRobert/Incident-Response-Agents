"""Small operator CLI for the lab: inject faults, reset, and watch the key signals.

    uv run --project lab python scripts/labctl.py status
    uv run --project lab python scripts/labctl.py fault pool_exhaustion_payment
    uv run --project lab python scripts/labctl.py watch --seconds 90
    uv run --project lab python scripts/labctl.py reset
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def load_env() -> dict[str, str]:
    env = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    env.update(os.environ)
    return env


ENV = load_env()
LAB = os.getenv("LAB_URL", "http://localhost:8090")
PROM = os.getenv("PROM_URL", "http://localhost:9090")
ADMIN = {"Authorization": f"Bearer {ENV.get('LAB_ADMIN_TOKEN', '')}"}

WATCH = {
    "5xx ratio": "route:gateway_errors:rate1m / clamp_min(route:gateway_requests:rate1m, 0.01)",
    "p95 (s)": "route:gateway_latency_p95:1m",
    "pool in use": "db_pool_in_use_connections",
    "pool waiting": "db_pool_waiting_requests",
    "cpu (cores)": "rate(container_cpu_usage_seconds_total[1m])",
    "mem (MiB)": "container_memory_working_set_bytes / 1048576",
    "restarts (5m)": "increase(container_restarts_total[5m]) > 0",
    "alerts": 'ALERTS{alertstate="firing"}',
}


def prom(query: str) -> list[dict]:
    r = httpx.get(f"{PROM}/api/v1/query", params={"query": query}, timeout=10)
    return r.json().get("data", {}).get("result", [])


def show(title: str, query: str) -> None:
    rows = prom(query)
    if not rows:
        return
    print(f"  {title}:")
    for row in rows:
        labels = {k: v for k, v in row["metric"].items() if k not in ("instance", "job", "env", "__name__", "kind")}
        print(f"    {json.dumps(labels, sort_keys=True)} = {float(row['value'][1]):.3f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("scenarios")
    sub.add_parser("reset")
    f = sub.add_parser("fault")
    f.add_argument("name")
    n = sub.add_parser("noise")
    n.add_argument("name")
    w = sub.add_parser("watch")
    w.add_argument("--seconds", type=int, default=60)
    w.add_argument("--every", type=int, default=15)
    args = ap.parse_args()

    if args.cmd == "status":
        print(json.dumps(httpx.get(f"{LAB}/v1/status", headers=ADMIN, timeout=30).json(), indent=2)[:4000])
    elif args.cmd == "scenarios":
        data = httpx.get(f"{LAB}/v1/scenarios", headers=ADMIN, timeout=30).json()
        for group, items in data.items():
            print(group)
            for key, val in items.items():
                print(f"  {key:32s} {val['title']}")
    elif args.cmd == "reset":
        print(json.dumps(httpx.post(f"{LAB}/v1/reset", headers=ADMIN, timeout=300).json(), indent=2))
    elif args.cmd in ("fault", "noise"):
        path = "faults" if args.cmd == "fault" else "noise"
        r = httpx.post(f"{LAB}/v1/{path}/{args.name}", headers=ADMIN, timeout=300)
        print(r.status_code, r.text[:1500])
    elif args.cmd == "watch":
        end = time.time() + args.seconds
        while True:
            print(time.strftime("%H:%M:%S"))
            for title, query in WATCH.items():
                show(title, query)
            if time.time() + args.every > end:
                break
            time.sleep(args.every)
    return 0


if __name__ == "__main__":
    sys.exit(main())
