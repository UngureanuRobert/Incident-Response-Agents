"""The benchmark suites are consistent with the lab: every case injects scenarios and releases that exist."""

from pathlib import Path

import pytest
import yaml

from incident_agents.domain.taxonomy import CATEGORIES, COMPONENTS
from incident_agents.evals.scoring import SUITES, load_cases

ROOT = Path(__file__).resolve().parents[2]
CATALOG = yaml.safe_load((ROOT / "lab/scenarios/catalog.yaml").read_text(encoding="utf-8"))
RELEASES = yaml.safe_load((ROOT / "lab/releases.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("suite", sorted(SUITES))
def test_every_case_injects_known_scenarios_and_releases(suite):
    cases = load_cases(ROOT / SUITES[suite])
    assert len({c.id for c in cases}) == len(cases), "case ids must be unique"
    for case in cases:
        assert case.scenario in CATALOG["scenarios"], case.id
        steps = list(CATALOG["scenarios"][case.scenario]["steps"])
        for noise in case.noise:
            assert noise in CATALOG["noise"], (case.id, noise)
            steps += CATALOG["noise"][noise]["steps"]
        for step in steps:
            if step["action"] == "deploy":
                assert step["version"] in RELEASES[step["workload"]]["releases"], (case.id, step)
        assert case.truth["category"] in CATEGORIES, case.id
        assert set(case.truth["components"]) <= set(COMPONENTS), case.id
        for action in case.truth["acceptable_actions"]:
            assert action == "escalate" or action.count(":") == 1, (case.id, action)


def test_held_out_cases_are_new():
    main = load_cases(ROOT / SUITES["main"])
    held_out = load_cases(ROOT / SUITES["heldout"])
    assert not {c.id for c in main} & {c.id for c in held_out}
    assert not {c.scenario for c in main} & {c.scenario for c in held_out}
