"""Run one agent focus against a recorded dataset (debugging aid).

    uv run python scripts/replay_agent.py pool-exhaustion-payment metrics golden_signals [service] [--round N]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from incident_agents.agents import REGISTRY
from incident_agents.domain.models import IncidentState, TaskSpec
from incident_agents.evals.dataset import REPLAY_ROUND, load_dataset, replay_telemetry
from incident_agents.tools.base import ToolContext


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("case")
    ap.add_argument("agent")
    ap.add_argument("focus")
    ap.add_argument("service", nargs="?")
    ap.add_argument("--round", type=int, default=1)
    ap.add_argument("--offset", type=float, default=0.0, help="seconds after incident creation")
    args = ap.parse_args()
    dataset = load_dataset(Path("evals/datasets") / f"{args.case}.json.gz")
    meta = dataset["meta"]
    telemetry = replay_telemetry(dataset)
    if args.offset:
        telemetry.clock.base += timedelta(seconds=args.offset)
    REPLAY_ROUND.set(args.round)
    onset = datetime.fromtimestamp(meta["onset"], UTC)
    state = IncidentState(incident_id="replay", title=meta.get("title", args.case), start_time=onset)
    ctx = ToolContext(incident_id="replay", task_id="t", agent=args.agent, telemetry=telemetry, onset=onset)
    report = await REGISTRY[args.agent].run(TaskSpec(agent=args.agent, focus=args.focus, service=args.service), ctx, state)
    print(f"now={ctx.now.isoformat()} onset={onset.isoformat()} baseline={[t.isoformat() for t in ctx.baseline_window()]}")
    for e in report.evidence:
        print(f"- {e.signal:28s} {e.service or '-':10s} {e.polarity:7s} {e.strength:.2f} {e.summary}")
    if report.data:
        print(json.dumps(report.data, default=str)[:3000])


if __name__ == "__main__":
    asyncio.run(main())
