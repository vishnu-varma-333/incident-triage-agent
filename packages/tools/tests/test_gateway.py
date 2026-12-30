import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters
from triage_snapshots import InMemoryBlobStore, ReplayMissError, SnapshotStore
from triage_tools.gateway import RecordingGateway, ReplayGateway, ToolCallError

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def runbooks() -> Client:
    """A real subprocess speaking MCP over stdio."""
    return Client(StdioServerParameters(command=sys.executable, args=["-m", "runbook_server"]))


async def test_records_over_stdio_then_replays_without_the_server() -> None:
    store = SnapshotStore(InMemoryBlobStore())
    async with runbooks() as client:
        recorder = RecordingGateway({"runbooks": client}, store)
        live = await recorder.call("runbooks.get_runbook", {"service": "payments-svc"})
    assert store.read(live.ref.snapshot_id).payload == live.payload

    replay = ReplayGateway(store, recorder.manifest)
    replayed = await replay.call("runbooks.get_runbook", {"service": "payments-svc"})
    assert (replayed.payload, replayed.ref) == (live.payload, live.ref)
    with pytest.raises(ReplayMissError):
        await replay.call("runbooks.get_runbook", {"service": "catalog-api"})


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("runbooks.get_runbook", {"service": "nope"}),
        ("runbooks.delete_everything", {}),
        ("kubectl.apply", {}),
        ("runbooks", {}),
    ],
)
async def test_failed_or_unknown_calls_record_nothing(tool: str, args: dict[str, str]) -> None:
    blobs = InMemoryBlobStore()
    async with runbooks() as client:
        gateway = RecordingGateway({"runbooks": client}, SnapshotStore(blobs))
        with pytest.raises(ToolCallError):
            await gateway.call(tool, dict(args))
    assert blobs.blobs == {} and gateway.manifest == []


async def test_git_server_runs_over_stdio(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"commits": [], "deploys": [], "flag_changes": []}')
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "git_server"],
        env={"TRIAGE_LEDGER_PATH": str(ledger)},
    )
    now = datetime.now(UTC)
    window = {"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat()}
    async with Client(server) as client:
        result = await client.call_tool("list_deploys", window)
    assert result.structured_content == {"deploys": []}
