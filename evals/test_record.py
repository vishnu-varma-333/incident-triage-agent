"""The recorder's plan, safety refusals and what it writes."""

from collections import Counter
from pathlib import Path

import pytest
from record import FIRST_SEED, TOTAL, main, plan
from triage_world.archetypes import Archetype


def test_thirty_held_out_fixtures_spread_over_every_archetype() -> None:
    chosen = plan()
    counts = Counter(archetype for archetype, _ in chosen)
    assert len(chosen) == len(set(chosen)) == TOTAL
    assert set(counts) == set(Archetype) and min(counts.values()) >= 4
    assert min(seed for _, seed in chosen) == FIRST_SEED


def test_live_recording_is_refused_without_a_key_or_consent(
    monkeypatch: pytest.MonkeyPatch, block_network: None
) -> None:
    with pytest.raises(SystemExit, match="OPENAI_API_KEY is not set"):
        main(["--overwrite"])
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    with pytest.raises(SystemExit, match="--yes"):
        main(["--overwrite"])
    with pytest.raises(SystemExit, match="unknown --only"):
        main(["--only", "nonsense"])


def test_a_fixture_is_complete_and_names_no_local_path(scripted_fixture: Path) -> None:
    names = {path.name for path in scripted_fixture.iterdir()}
    assert names == {
        "alert.json",
        "blobs",
        "calls.json",
        "expected.json",
        "meta.json",
        "truth.json",
    }
    for name in ("calls.json", "expected.json"):
        text = (scripted_fixture / name).read_text()
        assert "bundle:///blobs/" in text and "file://" not in text
