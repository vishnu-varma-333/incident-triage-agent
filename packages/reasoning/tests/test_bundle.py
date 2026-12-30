"""Record once, replay offline with the same result."""

from pathlib import Path

import pytest
from pydantic import JsonValue
from test_graph import ALERT, FakeGateway, assessment, query
from test_multi import ByRole, report
from triage_reasoning.bundle import blob_root, record, replay
from triage_reasoning.llm import CacheMissError
from triage_reasoning.multi import multi_agent_settings
from triage_snapshots import SnapshotStore
from triage_tools.gateway import ToolResult

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class OnDisk(FakeGateway):
    def __init__(self, directory: Path) -> None:
        self.store = SnapshotStore(blob_root(directory))

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        return await super().call(tool_name, args)


async def test_replay_reproduces_the_recorded_run_including_failed_calls(tmp_path: Path) -> None:
    bad = query("git.get_commit_diff", sha="bad")
    model = ByRole(report(bad, query(trace_id="1")), assessment(ready=True))
    settings = multi_agent_settings("openai/gpt-6-luna")
    first = await record(tmp_path, ALERT, OnDisk(tmp_path), model, settings)
    again = await replay(tmp_path)
    assert first.tool_errors and again.tool_errors == first.tool_errors
    assert again.model_dump(exclude={"manifest"}) == first.model_dump(exclude={"manifest"})


async def test_a_missing_model_response_fails_the_replay(tmp_path: Path) -> None:
    model = ByRole(report(), assessment(ready=True))
    settings = multi_agent_settings("openai/gpt-6-luna")
    await record(tmp_path, ALERT, OnDisk(tmp_path), model, settings)
    next(iter((tmp_path / "blobs" / "llm").iterdir())).unlink()
    with pytest.raises(CacheMissError):
        await replay(tmp_path)
