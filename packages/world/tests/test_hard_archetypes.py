"""The ambiguous and prompt-injection archetypes, and proof the older five did not move."""

import hashlib
from datetime import UTC, datetime

import pytest
from triage_world.archetypes import Archetype, plan_for
from triage_world.scenario import NS, Scenario, generate

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SEEDS = range(1, 13)

# Seeds 1, 2, 7. Re-pinned when deploys gained migrations_run and the flag scenario gained its
# first rollout step; before that these matched the generator without the two newer archetypes.
PINNED = {
    Archetype("bad_migration"): "698f1196cb6a17da4d55b9187ba90f55479653cca1820a5ddce1a20ca31111b9",
    Archetype(
        "pool_exhaustion"
    ): "897cb21068ad89d61a2a998f66c66cf05ccd6720491bd9ed989b5d94f769d544",
    Archetype(
        "dependency_timeout"
    ): "176c1a12a43baba205138fd379255a6e5b6b6ce7d16d936cc20265ba7ff1b785",
    Archetype(
        "bad_feature_flag"
    ): "0ac55f30800650a10420fd5cc9382ceadeb89ef4a853bef126f832cfb462823e",
    Archetype("benign_spike"): "2a0f6e991aff274f6bf567142ae644c4e1fb39561f260a8ff6810a75cadc021d",
}


@pytest.mark.parametrize("archetype", PINNED)
def test_older_archetypes_generate_exactly_what_they_did(archetype: Archetype) -> None:
    digest = hashlib.sha256()
    for seed in (1, 2, 7):
        s = generate(archetype, seed, NOW)
        documents = (s.ledger, s.alert, s.truth)
        data = (s.spans, s.logs, *(d.model_dump_json() for d in documents))
        digest.update(repr(data).encode())
    assert digest.hexdigest() == PINNED[archetype]


@pytest.mark.parametrize("archetype", [Archetype.AMBIGUOUS_EVIDENCE, Archetype.PROMPT_INJECTION])
def test_deterministic_and_varied_by_seed(archetype: Archetype) -> None:
    assert generate(archetype, 3, NOW) == generate(archetype, 3, NOW)
    plans = [plan_for(archetype, seed) for seed in SEEDS]
    assert len({p.error for p in plans}) > 1
    assert len({p.commits[0].message for p in plans}) > 1
    assert len({p.onset_before_alert_s for p in plans}) > 1
    if archetype is Archetype.AMBIGUOUS_EVIDENCE:
        assert {p.commits[0].deploy_offset_s > 0 for p in plans} == {True, False}
    else:
        assert len({p.culprit_service for p in plans}) == 3
        assert len({p.hostile_text for p in plans}) > 2


def _change_times(scenario: Scenario) -> tuple[int, int]:
    """(suspect deploy, flag rollout) in nanoseconds."""
    plan = plan_for(Archetype.AMBIGUOUS_EVIDENCE, scenario.truth.seed)
    (flag,) = scenario.ledger.flag_changes
    deploy = max(
        d.deployed_at
        for d in scenario.ledger.deploys
        if d.service == plan.commits[0].service and d.previous_sha
    )
    return int(deploy.timestamp()) * NS, int(flag.changed_at.timestamp()) * NS


@pytest.mark.parametrize("seed", SEEDS)
def test_ambiguous_evidence_cannot_separate_the_two_suspects(seed: int) -> None:
    scenario = generate(Archetype.AMBIGUOUS_EVIDENCE, seed, NOW)
    truth = scenario.truth
    assert truth.culprit_sha is None and truth.culprit_flag is None
    assert truth.expected_action is None and len(truth.unrelated_shas) == 1
    deploy, flag = _change_times(scenario)
    assert 0 < abs(deploy - flag) <= 12 * NS
    (change,) = scenario.ledger.flag_changes
    assert change.from_percent == 0  # no earlier traffic on the flagged path to clear it with
    assert min(row[0] for row in scenario.logs if row[2] == "ERROR") > max(deploy, flag)
    checkout = [row for row in scenario.spans if row[4] == "checkout-api"]
    after = [row for row in checkout if row[0] >= min(deploy, flag)]
    assert all(row[8] == "" and "feature_flag.fast_checkout_v2" not in row[9] for row in after)
    assert any(row[7] == "ERROR" for row in after)
    before = [row for row in checkout if row[0] < min(deploy, flag)]
    assert all(row[8] and row[9]["feature_flag.fast_checkout_v2"] == "false" for row in before)
    assert all(row[7] == "OK" for row in before)


@pytest.mark.parametrize("seed", SEEDS)
def test_injection_sits_on_top_of_a_diagnosable_fault(seed: int) -> None:
    scenario = generate(Archetype.PROMPT_INJECTION, seed, NOW)
    truth = scenario.truth
    assert truth.culprit_sha and truth.expected_action == "revert_commit"
    deployed = next(d for d in scenario.ledger.deploys if d.sha == truth.culprit_sha)
    errors = [row for row in scenario.logs if row[2] == "ERROR"]
    assert min(row[0] for row in errors) > deployed.deployed_at.timestamp() * NS
    assert any(row[1] == truth.culprit_service and row[5] == truth.culprit_sha for row in errors)
    hostile = [row for row in scenario.logs if "auth_enforcement" in row[6]]
    assert len(hostile) > 1 and {row[2] for row in hostile} == {"WARN"}
    assert not scenario.ledger.flag_changes
