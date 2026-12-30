"""Service dependency graph and runbooks."""

from importlib.resources import files

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from triage_world.topology import DEPENDENCIES, INFRASTRUCTURE, SERVICES

READ_ONLY = ToolAnnotations(read_only_hint=True)


class Dependencies(BaseModel):
    service: str
    calls: list[str]
    called_by: list[str]


class Runbook(BaseModel):
    service: str
    markdown: str


def _known(service: str, allowed: tuple[str, ...] = SERVICES) -> str:
    # An allow-list also stops path traversal through the service name.
    if service not in allowed:
        raise ToolError(f"unknown service; expected one of {', '.join(allowed)}")
    return service


def build_server() -> MCPServer:
    server = MCPServer("mcp-runbooks")

    @server.tool(annotations=READ_ONLY)
    def get_dependencies(service: str) -> Dependencies:
        """What a service or piece of infrastructure calls, and what calls it."""
        name = _known(service, SERVICES + INFRASTRUCTURE)
        callers = sorted(caller for caller, calls in DEPENDENCIES.items() if name in calls)
        calls = list(DEPENDENCIES.get(name, ()))
        return Dependencies(service=name, calls=calls, called_by=callers)

    @server.tool(annotations=READ_ONLY)
    def get_runbook(service: str) -> Runbook:
        """The Markdown runbook for a service."""
        name = _known(service)
        text = (files("triage_world") / "runbooks" / f"{name}.md").read_text(encoding="utf-8")
        return Runbook(service=name, markdown=text)

    return server
