"""A recorded investigation that replays offline: no database, MCP server, network or API key.

A bundle is a directory: alert.json, calls.json (every tool call in order, with failures) and
blobs/ (content-addressed snapshots and model responses). Replay rebuilds each prompt byte for
byte, so a changed prompt or tool plan shows up as a miss instead of passing silently.
"""

from pathlib import Path

from pydantic import JsonValue
from triage_domain import AlertEvent, SnapshotRef
from triage_domain.base import DomainModel
from triage_snapshots import FilesystemBlobStore, ReplaySource, SnapshotStore
from triage_tools.gateway import ToolCallError, ToolGateway, ToolResult

from triage_reasoning.graph import InvestigationResult, Investigator, Settings
from triage_reasoning.llm import CachingClient, ModelClient
from triage_reasoning.multi import MultiAgentInvestigator


class RecordedCall(DomainModel):
    tool: str
    args: dict[str, JsonValue]
    ref: SnapshotRef | None
    error: str | None = None


class Calls(DomainModel):
    settings: Settings
    mode: str
    calls: tuple[RecordedCall, ...]


class _Recorder:
    def __init__(self, inner: ToolGateway) -> None:
        self.inner = inner
        self.calls: list[RecordedCall] = []

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        try:
            result = await self.inner.call(tool_name, args)
        except ToolCallError as error:
            self.calls.append(RecordedCall(tool=tool_name, args=args, ref=None, error=str(error)))
            raise
        self.calls.append(RecordedCall(tool=tool_name, args=args, ref=result.ref))
        return result


class _Replayer:
    def __init__(self, store: SnapshotStore, calls: tuple[RecordedCall, ...]) -> None:
        self.source = ReplaySource(store, [c.ref for c in calls if c.ref])
        self.failures = [c for c in calls if c.error is not None]

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        for failure in self.failures:
            if (failure.tool, failure.args) == (tool_name, args):
                self.failures.remove(failure)
                raise ToolCallError(failure.error)
        ref, payload = self.source.take(tool_name, args)
        return ToolResult(payload, ref)


def _design(mode: str) -> type[Investigator]:
    return MultiAgentInvestigator if mode == "multi" else Investigator


def blob_root(directory: Path) -> FilesystemBlobStore:
    return FilesystemBlobStore(directory / "blobs")


async def record(
    directory: Path,
    alert: AlertEvent,
    gateway: ToolGateway,
    model: ModelClient,
    settings: Settings,
    mode: str = "multi",
) -> InvestigationResult:
    """gateway must write its snapshots to blob_root(directory)."""
    directory.mkdir(parents=True, exist_ok=True)
    recorder = _Recorder(gateway)
    cached = CachingClient(blob_root(directory), model)
    result = await _design(mode)(recorder, cached, settings).investigate(alert)
    calls = Calls(settings=settings, mode=mode, calls=tuple(recorder.calls))
    (directory / "alert.json").write_text(alert.model_dump_json(indent=2) + "\n")
    (directory / "calls.json").write_text(calls.model_dump_json(indent=2) + "\n")
    return result


async def replay(directory: Path) -> InvestigationResult:
    """Raises CacheMissError or ReplayMissError if the code no longer asks the same things."""
    alert = AlertEvent.model_validate_json((directory / "alert.json").read_text())
    calls = Calls.model_validate_json((directory / "calls.json").read_text())
    blobs = blob_root(directory)
    gateway = _Replayer(SnapshotStore(blobs), calls.calls)
    model = CachingClient(blobs, None)
    return await _design(calls.mode)(gateway, model, calls.settings).investigate(alert)
