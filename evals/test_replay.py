"""Offline replay: recorded investigations and checked-in workflow histories."""

import asyncio
import base64
import json
import socket
from pathlib import Path

import pytest
from harness import (
    HISTORIES,
    NONE_RECORDED,
    NetworkBlocked,
    discover,
    is_scripted,
    replay_fixture,
)
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer
from triage_reasoning.llm import CacheMissError
from triage_snapshots import SnapshotIntegrityError
from workflows.incident import IncidentTriageWorkflow

pytestmark = pytest.mark.usefixtures("block_network")

FINAL_STATUS = {
    "approval": "APPROVED",
    "rejection": "REJECTED",
    "expiry": "EXPIRED",
    "escalation": "NEEDS_HUMAN_INVESTIGATION",
    "policy_blocked": "POLICY_BLOCKED",
    "activity_failure": "NEEDS_HUMAN_INVESTIGATION",
}

_RECORDED = [pytest.param(path, id=path.name) for path in discover()] or [
    pytest.param(None, id="none", marks=pytest.mark.skip(reason=NONE_RECORDED))
]


def _assert_replays_identically(directory: Path) -> None:
    replayed = asyncio.run(replay_fixture(directory))
    assert replayed.result.model_dump(mode="json") == replayed.expected.model_dump(mode="json")


@pytest.mark.parametrize("directory", _RECORDED)
def test_recorded_fixture_replays_identically(directory: Path) -> None:
    assert not is_scripted(directory), "a scripted run is not a recording"
    _assert_replays_identically(directory)


def test_the_network_really_is_blocked() -> None:
    with pytest.raises(NetworkBlocked):
        socket.create_connection(("localhost", 8123))
    with socket.socket() as raw, pytest.raises(NetworkBlocked):
        raw.connect(("127.0.0.1", 8123))


def test_scripted_fixture_replays_identically_with_no_network(scripted_fixture: Path) -> None:
    _assert_replays_identically(scripted_fixture)


def test_a_changed_model_request_fails_the_replay(scripted_fixture: Path) -> None:
    for path in (scripted_fixture / "blobs" / "llm").iterdir():
        path.unlink()
    with pytest.raises(CacheMissError):
        asyncio.run(replay_fixture(scripted_fixture))


def test_a_tampered_snapshot_fails_the_replay(scripted_fixture: Path) -> None:
    path = next((scripted_fixture / "blobs" / "snapshots").rglob("*.json"))
    path.write_text(path.read_text() + " ")
    with pytest.raises(SnapshotIntegrityError):
        asyncio.run(replay_fixture(scripted_fixture))


def _replay_history(name: str, text: str) -> None:
    replayer = Replayer(workflows=[IncidentTriageWorkflow], data_converter=pydantic_data_converter)
    asyncio.run(replayer.replay_workflow(WorkflowHistory.from_json(name, text)))


@pytest.mark.parametrize("name", FINAL_STATUS)
def test_workflow_history_replays_deterministically(name: str) -> None:
    text = (HISTORIES / f"{name}.json").read_text()
    completed = json.loads(text)["events"][-1]["workflowExecutionCompletedEventAttributes"]
    state = json.loads(base64.b64decode(completed["result"]["payloads"][0]["data"]))
    assert state["status"] == FINAL_STATUS[name]
    _replay_history(name, text)


def test_replayer_notices_a_history_the_code_would_not_produce() -> None:
    text = (HISTORIES / "approval.json").read_text()
    assert '"evaluate_opa_policy"' in text
    with pytest.raises(Exception, match=r"(?i)nondeterminism"):
        _replay_history("approval", text.replace('"evaluate_opa_policy"', '"skip_the_policy"'))
