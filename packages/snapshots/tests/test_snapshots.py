from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import JsonValue
from triage_snapshots import (
    BlobNotFoundError,
    BlobStore,
    FilesystemBlobStore,
    InMemoryBlobStore,
    ReplayMissError,
    ReplaySource,
    SnapshotIntegrityError,
    SnapshotStore,
    canonical_json,
)

text = st.text(st.characters(codec="utf-8"))
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | text,
    lambda children: st.lists(children) | st.dictionaries(text, children),
    max_leaves=10,
)


@pytest.fixture(params=["memory", "filesystem"])
def blobs(request: pytest.FixtureRequest, tmp_path: Path) -> BlobStore:
    return InMemoryBlobStore() if request.param == "memory" else FilesystemBlobStore(tmp_path)


def test_key_order_does_not_change_the_address() -> None:
    assert canonical_json({"a": 1, "b": 2}) == canonical_json({"b": 2, "a": 1})


def test_nan_is_rejected() -> None:
    with pytest.raises(ValueError, match="JSON"):
        canonical_json(float("nan"))


@given(json_values)
def test_round_trip(payload: JsonValue) -> None:
    store = SnapshotStore(InMemoryBlobStore())
    ref = store.write("logs.search", {"service": "checkout-api"}, payload)
    assert store.read(ref.snapshot_id).payload == payload


def test_retried_write_creates_nothing_new(blobs: BlobStore) -> None:
    store = SnapshotStore(blobs)
    first = store.write("git.commits", {"service": "checkout-api"}, [{"sha": "abc"}])
    second = store.write("git.commits", {"service": "checkout-api"}, [{"sha": "abc"}])
    assert first == second


def test_put_if_absent_never_overwrites(blobs: BlobStore) -> None:
    assert blobs.put_if_absent("k", b"one") is True
    assert blobs.put_if_absent("k", b"two") is False
    assert blobs.get("k") == b"one"


def test_missing_blob(blobs: BlobStore) -> None:
    with pytest.raises(BlobNotFoundError):
        blobs.get("nope")


def test_tampered_evidence_is_refused() -> None:
    blobs = InMemoryBlobStore()
    store = SnapshotStore(blobs)
    ref = store.write("logs.search", {}, ["real"])
    key = next(iter(blobs.blobs))
    blobs.blobs[key] = blobs.blobs[key].replace(b"real", b"fake")
    with pytest.raises(SnapshotIntegrityError):
        store.read(ref.snapshot_id)


def test_replay_returns_responses_in_capture_order() -> None:
    store = SnapshotStore(InMemoryBlobStore())
    manifest = [store.write("metrics.p99", {"s": "x"}, value) for value in (100, 900)]
    replay = ReplaySource(store, manifest)
    assert [replay.call("metrics.p99", {"s": "x"}) for _ in range(2)] == [100, 900]
    with pytest.raises(ReplayMissError):
        replay.call("metrics.p99", {"s": "x"})


def test_replay_fails_on_an_unrecorded_call() -> None:
    replay = ReplaySource(SnapshotStore(InMemoryBlobStore()), [])
    with pytest.raises(ReplayMissError):
        replay.call("logs.search", {})
