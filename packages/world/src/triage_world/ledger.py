"""The mock Git and deploy history. Only this data is visible to the git tools."""

from pydantic import AwareDatetime
from triage_domain.base import DomainModel


class Commit(DomainModel):
    sha: str
    service: str
    author: str
    message: str
    committed_at: AwareDatetime
    files: tuple[str, ...]
    diff: str


class Deploy(DomainModel):
    deploy_id: str
    service: str
    sha: str
    previous_sha: str | None
    version: str
    deployed_at: AwareDatetime
    migrations_run: tuple[str, ...] = ()
    """Schema migrations the deploy applied, as a deployment log records them."""


class FlagChange(DomainModel):
    flag: str
    service: str
    from_percent: int
    to_percent: int
    actor: str
    changed_at: AwareDatetime


class Ledger(DomainModel):
    commits: tuple[Commit, ...]
    deploys: tuple[Deploy, ...]
    flag_changes: tuple[FlagChange, ...]
