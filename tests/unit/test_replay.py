"""Replay sources and pacing (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from incident_agents.domain.models import TaskRecord, TaskSpec
from incident_agents.evals.dataset import ReplayClock, _Lab, live_round_seconds

from ..conftest import make_state

BASE = datetime(2026, 11, 12, 12, 41, 26, tzinfo=UTC)


def _rev(revision: int, version: str, seconds: float, by: str, cause: str) -> dict:
    return {"workload": "auth", "revision": revision, "version": version, "image": f"incident-agents-lab/auth:{version}",
            "env": {"V": version}, "deployed_at": (BASE + timedelta(seconds=seconds)).timestamp(), "deployed_by": by,
            "change_cause": cause}


async def test_the_live_runs_own_remediation_is_invisible_to_the_replay():
    history = [_rev(15, "1.4.0", -3000, "lab-reset", "restore baseline (revision 1)"),
               _rev(16, "1.4.1", -19, "github-actions", "release 1.4.1"),
               _rev(17, "1.4.0", 22, "incident-agents-executor (approved by benchmark-operator)", "rollback to revision 15")]
    changes = [{"kind": "rollback", "target": "auth", "at": r["deployed_at"], "actor": r["deployed_by"], "details": r} for r in history]
    # incident opened at BASE; the live executor rolled back 22 s later; the replay is now 200 s in
    lab = _Lab({"history": {"auth": history}, "changes": changes}, {}, ReplayClock(BASE + timedelta(seconds=200)),
               incident_at=BASE.timestamp())
    assert [r["revision"] for r in await lab.history("auth")] == [15, 16]
    assert [c["details"]["revision"] for c in await lab.changes(BASE - timedelta(hours=1))] == [15, 16]
    dry = await lab.dry_run_rollback("auth", to_revision=15)
    assert (dry["current"]["revision"], dry["target"]["revision"]) == (16, 15) and dry["diff"]


async def test_remediations_of_earlier_cases_stay_in_the_replayed_history():
    """A bad release Incident Response Agents rolled back during an earlier case is superseded history, not a change still running."""
    history = [_rev(20, "2.3.1", -1500, "github-actions", "release 2.3.1: pool size 2"),
               _rev(21, "2.3.0", -1380, "incident-agents-executor (approved by benchmark-operator)", "rollback to revision 19"),
               _rev(22, "2.5.0", -40, "github-actions", "release 2.5.0")]
    changes = [{"kind": "deployment", "target": "auth", "at": r["deployed_at"], "actor": r["deployed_by"], "details": r} for r in history]
    lab = _Lab({"history": {"auth": history}, "changes": changes}, {}, ReplayClock(BASE))
    assert [r["revision"] for r in await lab.history("auth")] == [20, 21, 22]
    assert [c["details"]["revision"] for c in await lab.changes(BASE - timedelta(hours=1))] == [20, 21, 22]


def test_round_pace_ignores_rounds_after_the_first_remediation():
    state = make_state()

    def task(round_: int, seconds: float) -> TaskRecord:
        return TaskRecord(id=f"t{round_}-{seconds}", round=round_, spec=TaskSpec(agent="metrics", focus="golden_signals"),
                          created_at=BASE + timedelta(seconds=seconds), started_at=BASE + timedelta(seconds=seconds))

    for t in (task(1, 0), task(2, 2), task(3, 4), task(100, 5), task(200, 30), task(4, 210)):
        state.tasks[t.id] = t
    assert live_round_seconds(state) == 2.0
