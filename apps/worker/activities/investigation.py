"""Evidence collection and the single activity in which LangGraph runs."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from typing import Any

from mcp import Client
from temporalio import activity
from triage_control.contracts import (
    COLLECT_EVIDENCE,
    RUN_REASONING,
    CollectInput,
    ReasoningInput,
)
from triage_domain import SnapshotRef
from triage_reasoning import tracing
from triage_reasoning.collect import collect_initial_evidence, load_evidence_book
from triage_reasoning.graph import InvestigationResult, Investigator
from triage_reasoning.publish import for_humans
from triage_snapshots import SnapshotStore
from triage_tools.gateway import RecordingGateway, ToolGateway

GatewayFactory = Callable[[], AbstractAsyncContextManager[ToolGateway]]
InvestigatorFactory = Callable[[ToolGateway], Investigator]

HEARTBEAT_SECONDS = 5.0


def _leaf(error: BaseException) -> BaseException:
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


def mcp_gateways(servers: Callable[[], Mapping[str, Any]], store: SnapshotStore) -> GatewayFactory:
    """A fresh recording gateway, and fresh MCP sessions, for each activity attempt."""

    @asynccontextmanager
    async def open_gateway() -> AsyncIterator[ToolGateway]:
        built = servers()
        try:
            async with (
                Client(built["telemetry"]) as telemetry,
                Client(built["git"]) as git,
                Client(built["runbooks"]) as runbooks,
            ):
                clients = {"telemetry": telemetry, "git": git, "runbooks": runbooks}
                yield RecordingGateway(clients, store)
        except BaseExceptionGroup as group:
            # MCP task groups wrap errors, which would hide the type the retry policy matches.
            raise _leaf(group) from group

    return open_gateway


@asynccontextmanager
async def _heartbeating(interval: float) -> AsyncIterator[None]:
    async def beat() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(interval)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class InvestigationActivities:
    def __init__(
        self,
        gateways: GatewayFactory,
        investigator: InvestigatorFactory,
        snapshots: SnapshotStore,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
    ) -> None:
        self.gateways = gateways
        self.investigator = investigator
        self.snapshots = snapshots
        self.heartbeat_seconds = heartbeat_seconds

    @activity.defn(name=COLLECT_EVIDENCE)
    async def collect_initial_evidence(self, request: CollectInput) -> tuple[SnapshotRef, ...]:
        async with _heartbeating(self.heartbeat_seconds), self.gateways() as gateway:
            book = await collect_initial_evidence(gateway, request.alert)
        return tuple(item.ref for item in book.items)

    @activity.defn(name=RUN_REASONING)
    async def run_reasoning_graph(self, request: ReasoningInput) -> InvestigationResult:
        if not request.manifest:
            raise ValueError("cannot reason over an empty evidence manifest")
        async with _heartbeating(self.heartbeat_seconds):
            book = await asyncio.to_thread(load_evidence_book, self.snapshots, request.manifest)
            async with self.gateways() as gateway:
                result = await self.investigator(gateway).investigate(request.alert, book)
                # The book now holds everything the run fetched, which the claims are checked on.
                result = for_humans(result, book, request.alert)
            await asyncio.to_thread(tracing.flush)
        return result
