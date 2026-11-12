"""Debug a recorded case: run every agent focus over the dataset, print evidence and the heuristic ranking.

    uv run python scripts/replay_case.py dns-checkout-payment [--service checkout] [--round 2]
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from pathlib import Path

from incident_agents.agents import REGISTRY
from incident_agents.domain.models import IncidentState, TaskSpec
from incident_agents.domain.taxonomy import AGENT_FOCUSES
from incident_agents.evals.dataset import REPLAY_ROUND, load_dataset, replay_telemetry
from incident_agents.orchestrator.heuristic import score_all
from incident_agents.tools.base import ToolContext


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("case")
    ap.add_argument("--service", action="append", default=[])
    ap.add_argument("--round", type=int, default=1)
    args = ap.parse_args()
    dataset = load_dataset(Path("evals/datasets") / f"{args.case}.json.gz")
    meta = dataset["meta"]
    telemetry = replay_telemetry(dataset)
    REPLAY_ROUND.set(args.round)
    onset = datetime.fromtimestamp(meta["onset"], UTC)
    state = IncidentState(incident_id="replay", title=meta.get("title", args.case), start_time=onset)
    n = 1
    for agent, focuses in AGENT_FOCUSES.items():
        for focus, (_, _, needs_service) in focuses.items():
            services = args.service if needs_service else [None]
            for service in services:
                ctx = ToolContext(incident_id="replay", task_id="t", agent=agent, telemetry=telemetry, onset=onset, budget_remaining=500)
                try:
                    report = await REGISTRY[agent].run(TaskSpec(agent=agent, focus=focus, service=service), ctx, state)
                except Exception as exc:  # noqa: BLE001
                    print(f"  {agent}.{focus}({service}) failed: {exc}")
                    continue
                for e in report.evidence:
                    e.id = f"E{n}"
                    n += 1
                    state.evidence[e.id] = e
                    if e.polarity == "anomaly" or args.service:
                        print(f"{e.id:4s} {agent}.{focus}({service or '*'}) {e.signal:28s} {e.service or '-':10s} {e.strength:.2f} {e.summary[:150]}")
    print("\nheuristic ranking:")
    for s in score_all(list(state.evidence.values()))[:6]:
        print(f"  {s.probability:.2f} {s.score:6.2f} {s.signature.category}@{s.component}  for={[e.id for e in s.support]} against={[e.id for e in s.against]}")


if __name__ == "__main__":
    asyncio.run(main())
