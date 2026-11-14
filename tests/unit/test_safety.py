"""Safety fixes from the 2026-11-14 code review: dashboard path traversal, constant-time keys, closed incidents, replayed
lab outcomes."""

import pytest

from incident_agents.actions.executor import ActionFailed, Executor, replayed_outcome
from incident_agents.api.app import dashboard_file, secret_matches
from incident_agents.config import Settings
from incident_agents.domain.events import ev
from incident_agents.domain.models import ActionProposal, IncidentStatus, TaskSpec
from incident_agents.orchestrator.commander import Commander

from ..conftest import make_state


# ------------------------------------------------------------------ API
def test_dashboard_never_serves_files_outside_its_build(tmp_path):
    build = tmp_path / "dist"
    (build / "assets").mkdir(parents=True)
    (build / "index.html").write_text("<html>")
    (build / "assets" / "app.js").write_text("js")
    (tmp_path / ".env").write_text("LLM_API_KEY=secret")
    assert dashboard_file(build, "assets/app.js") == (build / "assets" / "app.js").resolve()
    assert dashboard_file(build, "../.env") is None  # what `..%2F.env` decodes to
    assert dashboard_file(build, "assets/../../.env") is None
    assert dashboard_file(build, "missing.js") is None
    assert dashboard_file(build, "") is None


def test_keys_are_compared_exactly():
    assert secret_matches("k3y-value", "k3y-value")
    assert not secret_matches("k3y-valuX", "k3y-value")
    assert not secret_matches(None, "k3y-value")
    assert not secret_matches("", "k3y-value")


# ------------------------------------------------------------------ commander
class FakeStore:
    def __init__(self, state):
        self.state = state
        self.written = []
        self.after_ran = False

    async def transact(self, incident_id, build, after=None):
        self.written += build(self.state)
        if after is not None:
            self.after_ran = True
            await after(None, self.state)
        return self.state


def _commander(state) -> Commander:
    commander = Commander.__new__(Commander)
    commander.store = FakeStore(state)
    commander.settings = Settings()
    return commander


async def test_a_late_decision_does_not_revive_a_cancelled_incident():
    """The operator cancelled while the planner was thinking: the round it decided on must not be written or queued."""
    state = make_state(status=IncidentStatus.CANCELLED)
    commander = _commander(state)
    result = await commander._start_round(state, [TaskSpec(agent="metrics", focus="golden_signals")], IncidentStatus.INVESTIGATING)
    assert result.status == IncidentStatus.CANCELLED
    assert commander.store.written == []  # no status change, no task dispatched (the enqueue hook did not fail either)
    await commander._append(state.incident_id, ev("status.changed", "commander", to=IncidentStatus.ESCALATED.value))
    assert commander.store.written == []


async def test_commander_writes_normally_to_an_open_incident():
    state = make_state(status=IncidentStatus.INVESTIGATING)
    commander = _commander(state)
    await commander._append(state.incident_id, ev("note.added", "commander", text="x"))
    assert [e.type for e in commander.store.written] == ["note.added"]


# ------------------------------------------------------------------ executor
def test_a_replayed_lab_operation_reports_its_first_outcome():
    fresh = {"idempotency_key": "k", "replayed": False, "status": "succeeded", "result": {}}
    assert replayed_outcome(fresh) is fresh
    assert replayed_outcome({**fresh, "replayed": True})["status"] == "succeeded"
    with pytest.raises(ActionFailed):
        replayed_outcome({**fresh, "replayed": True, "status": "failed", "result": {"error": "docker: no such container"}})
    with pytest.raises(ConnectionError):  # still running: retried later, not reported as done
        replayed_outcome({**fresh, "replayed": True, "status": "running", "result": None})


async def test_executor_refuses_an_approved_action_of_a_cancelled_incident():
    state = make_state(status=IncidentStatus.CANCELLED)
    state.actions["A1"] = ActionProposal(id="A1", type="rollback_deployment", target="payment", status="approved", decided_by="operator")

    class Store:
        async def get(self, incident_id):
            return state

    class Ctx:
        store = Store()

    class Backend:
        called = False

        async def execute(self, *args):
            Backend.called = True
            return {}

    executor = Executor.__new__(Executor)
    executor.ctx, executor.backend, executor.owner = Ctx(), Backend(), "executor-test"
    completed = []

    async def complete(row, status, result, error):
        completed.append((status, error))

    executor._complete = complete
    await executor.handle({"incident_id": state.incident_id, "action_id": "A1", "type": "rollback_deployment", "target": "payment",
                           "params": {}, "idempotency_key": "incident-agents:x:A1", "approved_by": "operator", "attempt": 1})
    assert not Backend.called
    assert completed == [("failed", "refused: incident is cancelled")]
