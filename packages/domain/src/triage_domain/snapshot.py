from pydantic import Field

from triage_domain.base import DomainModel

SHA256_PATTERN = r"^[0-9a-f]{64}$"


class SnapshotRef(DomainModel):
    """Pointer to an immutable tool response. snapshot_id is the SHA-256 of its bytes."""

    snapshot_id: str = Field(pattern=SHA256_PATTERN)
    tool_name: str = Field(min_length=1)
    args_hash: str = Field(pattern=SHA256_PATTERN)
    uri: str
