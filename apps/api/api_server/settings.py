"""Configuration from the environment. Anything missing that guards access stops startup."""

from collections.abc import Mapping

from pydantic import Field
from triage_domain.base import DomainModel

DEFAULT_TEMPORAL_ADDRESS = "localhost:7233"


class SettingsError(ValueError):
    pass


class Settings(DomainModel):
    webhook_secret: str = Field(min_length=1, repr=False)
    approver_tokens: dict[str, str] = Field(min_length=1, repr=False)
    """Approver name to bearer token."""
    pg_dsn: str = Field(default="", repr=False)
    temporal_address: str = DEFAULT_TEMPORAL_ADDRESS
    max_body_bytes: int = Field(default=64 * 1024, gt=0)


def parse_approver_tokens(text: str) -> dict[str, str]:
    """Parse "name:token,name:token". Error messages never include token text."""
    approvers: dict[str, str] = {}
    for position, entry in enumerate((e for e in text.split(",") if e.strip()), start=1):
        name, separator, token = (part.strip() for part in entry.partition(":"))
        if not (separator and name and token):
            raise SettingsError(f"TRIAGE_APPROVER_TOKENS entry {position} is not name:token")
        if name in approvers:
            raise SettingsError(f"TRIAGE_APPROVER_TOKENS names {name!r} twice")
        if token in approvers.values():
            raise SettingsError("TRIAGE_APPROVER_TOKENS gives two approvers the same token")
        approvers[name] = token
    if not approvers:
        raise SettingsError("TRIAGE_APPROVER_TOKENS must list at least one approver")
    return approvers


def load_settings(env: Mapping[str, str]) -> Settings:
    secret = env.get("TRIAGE_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise SettingsError("TRIAGE_WEBHOOK_SECRET must be set")
    pg_dsn = env.get("TRIAGE_PG_DSN", "").strip()
    if not pg_dsn:
        raise SettingsError("TRIAGE_PG_DSN must be set")
    return Settings(
        webhook_secret=secret,
        approver_tokens=parse_approver_tokens(env.get("TRIAGE_APPROVER_TOKENS", "")),
        pg_dsn=pg_dsn,
        temporal_address=env.get("TRIAGE_TEMPORAL_ADDRESS", "").strip() or DEFAULT_TEMPORAL_ADDRESS,
    )
