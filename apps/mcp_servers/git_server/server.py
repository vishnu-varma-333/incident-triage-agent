"""Commits, diffs, the deploy ledger and feature-flag history."""

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel
from triage_world.ledger import Commit, Deploy, FlagChange, Ledger

READ_ONLY = ToolAnnotations(read_only_hint=True)


class CommitSummary(BaseModel):
    sha: str
    service: str
    author: str
    message: str
    committed_at: AwareDatetime
    files: list[str]


class Deploys(BaseModel):
    deploys: list[Deploy]


class Commits(BaseModel):
    commits: list[CommitSummary]


class FlagChanges(BaseModel):
    flag_changes: list[FlagChange]


def build_server(ledger_path: Path) -> MCPServer:
    ledger = Ledger.model_validate_json(ledger_path.read_text(encoding="utf-8"))
    server = MCPServer("mcp-git")

    @server.tool(annotations=READ_ONLY)
    def list_deploys(
        start: AwareDatetime, end: AwareDatetime, service: str | None = None
    ) -> Deploys:
        """Deploys in [start, end], oldest first."""
        return Deploys(
            deploys=[
                d
                for d in ledger.deploys
                if start <= d.deployed_at <= end and service in (None, d.service)
            ]
        )

    @server.tool(annotations=READ_ONLY)
    def list_commits(service: str, start: AwareDatetime, end: AwareDatetime) -> Commits:
        """Commits to a service in [start, end], without diffs."""
        found: list[Commit] = sorted(
            (c for c in ledger.commits if c.service == service and start <= c.committed_at <= end),
            key=lambda c: (c.committed_at, c.sha),
        )
        return Commits(
            commits=[CommitSummary.model_validate(c.model_dump(exclude={"diff"})) for c in found]
        )

    @server.tool(annotations=READ_ONLY)
    def get_commit_diff(sha: str) -> Commit:
        """One commit with its unified diff. Requires the full SHA."""
        for commit in ledger.commits:
            if commit.sha == sha:
                return commit
        raise ToolError("no commit with that SHA")

    @server.tool(annotations=READ_ONLY)
    def list_flag_changes(start: AwareDatetime, end: AwareDatetime) -> FlagChanges:
        """Feature-flag rollout changes in [start, end]. These are not Git deploys."""
        return FlagChanges(
            flag_changes=[f for f in ledger.flag_changes if start <= f.changed_at <= end]
        )

    return server
