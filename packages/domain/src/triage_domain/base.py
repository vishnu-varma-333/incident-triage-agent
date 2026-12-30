from pydantic import BaseModel, ConfigDict


class DomainModel(BaseModel):
    """Immutable and closed: unknown fields are rejected, not silently dropped."""

    model_config = ConfigDict(frozen=True, extra="forbid")
