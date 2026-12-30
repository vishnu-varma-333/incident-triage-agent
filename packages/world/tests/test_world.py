from datetime import UTC, datetime

import pytest
from triage_world.archetypes import Archetype
from triage_world.scenario import generate

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def test_same_inputs_give_identical_data() -> None:
    first, second = (generate(Archetype.BAD_MIGRATION, 3, NOW) for _ in range(2))
    assert (first.spans, first.logs, first.ledger) == (second.spans, second.logs, second.ledger)


def test_seed_changes_the_data() -> None:
    a, b = (generate(Archetype.BAD_MIGRATION, seed, NOW) for seed in (1, 2))
    assert a.spans != b.spans and a.truth.culprit_sha != b.truth.culprit_sha


@pytest.mark.parametrize("archetype", Archetype)
def test_nothing_visible_to_tools_names_the_answer(archetype: Archetype) -> None:
    scenario = generate(archetype, 1, NOW)
    visible = "\n".join(
        (scenario.ledger.model_dump_json(), str(scenario.logs), str(scenario.spans[:500]))
    )
    for leak in (*Archetype, "culprit", "ground_truth"):
        assert str(leak) not in visible


@pytest.mark.parametrize("archetype", Archetype)
def test_every_scenario_has_an_innocent_change_to_rule_out(archetype: Archetype) -> None:
    truth = generate(archetype, 1, NOW).truth
    assert truth.unrelated_shas
    assert truth.culprit_sha not in truth.unrelated_shas


def test_pool_pressure_starts_before_the_unrelated_deploy() -> None:
    """The timestamp proof an investigator needs to rule that deploy out."""
    scenario = generate(Archetype.POOL_EXHAUSTION, 1, NOW)
    (sha,) = scenario.truth.unrelated_shas
    deployed = next(d.deployed_at for d in scenario.ledger.deploys if d.sha == sha)
    pool_full = min(row[0] for row in scenario.logs if "in_use=20" in row[6])
    climbing = min(
        row[0] for row in scenario.logs if row[1] == "inventory-svc" and "in_use=12" in row[6]
    )
    assert climbing < deployed.timestamp() * 1e9 < pool_full + 60e9


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        generate(Archetype.BENIGN_SPIKE, 1, NOW.replace(tzinfo=None))
