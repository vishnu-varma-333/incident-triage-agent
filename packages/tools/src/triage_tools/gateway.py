"""The only path from reasoning to a tool: every response is snapshotted before it is returned."""

import asyncio
from collections.abc import Mapping
from typing import Protocol

from mcp import Client
from mcp.types import TextContent
from pydantic import JsonValue
from triage_domain import SnapshotRef
from triage_snapshots import ReplaySource, SnapshotStore


class ToolCallError(RuntimeError):
    pass


class ToolResult:
    def __init__(self, payload: JsonValue, ref: SnapshotRef) -> None:
        self.payload = payload
        self.ref = ref


class ToolGateway(Protocol):
    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        """tool_name is "<server>.<tool>", for example "git.list_deploys"."""
        ...


class RecordingGateway:
    def __init__(self, clients: Mapping[str, Client], store: SnapshotStore) -> None:
        self.clients = clients
        self.store = store
        self.manifest: list[SnapshotRef] = []

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        server, _, tool = tool_name.partition(".")
        client = self.clients.get(server)
        if client is None or not tool:
            raise ToolCallError(f"unknown tool {tool_name!r}")
        result = await client.call_tool(tool, args)
        if result.is_error or result.structured_content is None:
            detail = " ".join(c.text for c in result.content if isinstance(c, TextContent))
            raise ToolCallError(f"{tool_name} failed: {detail}")
        payload: JsonValue = result.structured_content
        ref = await asyncio.to_thread(self.store.write, tool_name, args, payload)
        self.manifest.append(ref)
        return ToolResult(payload, ref)


class ReplayGateway:
    """Same interface, answered from recorded snapshots. Needs no MCP server or network."""

    def __init__(self, store: SnapshotStore, manifest: list[SnapshotRef]) -> None:
        self.source = ReplaySource(store, manifest)

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        """Read-only: replay never writes to the store."""
        ref, payload = await asyncio.to_thread(self.source.take, tool_name, args)
        return ToolResult(payload, ref)
