"""Evaluation suite. Third-party eval tools must not send anything off this machine."""

import os

# Set before anything can import these libraries. DeepEval also loads ./.env on import by
# default, which would put real keys into the test process.
os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "1"
os.environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from harness import refuse_network
from pydantic import JsonValue
from record import record_fixture
from test_graph import ALERT, SHA, FakeGateway, assessment
from test_multi import ByRole, report
from triage_reasoning.multi import multi_agent_settings
from triage_snapshots import SnapshotStore
from triage_tools.gateway import ToolGateway, ToolResult
from triage_world.archetypes import Archetype
from triage_world.scenario import GroundTruth


@pytest.fixture
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuses Python-level connections and name lookups, and removes the model key."""
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, refuse_network)
    for name in ("getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, refuse_network)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


class _OnDisk(FakeGateway):
    def __init__(self, store: SnapshotStore) -> None:
        self.store = store

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        return await super().call(tool_name, args)


@pytest.fixture
def scripted_fixture(tmp_path: Path) -> Path:
    """A fixture recorded with a scripted model, to test the harness. It measures nothing."""

    @asynccontextmanager
    async def gateway(store: SnapshotStore) -> AsyncIterator[ToolGateway]:
        yield _OnDisk(store)

    truth = GroundTruth(
        scenario_id="scripted",
        archetype=Archetype.BAD_MIGRATION,
        seed=101,
        culprit_service="checkout-api",
        culprit_sha=SHA,
        culprit_flag=None,
        unrelated_shas=(),
        expected_action="revert_commit",
    )
    target = tmp_path / "bad_migration-101"
    model = ByRole(report(), assessment(ready=True))
    settings = multi_agent_settings("openai/gpt-6-luna")
    asyncio.run(record_fixture(target, truth, ALERT, gateway, model, settings, scripted=True))
    return target


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "gate: release threshold on real recordings; runs only with TRIAGE_EVAL_GATE=1"
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if os.environ.get("TRIAGE_EVAL_GATE") == "1":
        return
    for item in items:
        if item.get_closest_marker("gate"):
            item.add_marker(pytest.mark.skip(reason="set TRIAGE_EVAL_GATE=1 to run the gate"))
