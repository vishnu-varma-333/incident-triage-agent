"""Alert ingestion contract and the coalescing keys derived from it."""

import hashlib
from datetime import datetime
from enum import StrEnum

from pydantic import AwareDatetime, Field, field_validator

from triage_domain.base import DomainModel

DEFAULT_BUCKET_SECONDS = 900


class Severity(StrEnum):
    WARNING = "warning"
    CRITICAL = "critical"


class AlertEvent(DomainModel):
    alert_id: str = Field(min_length=1, max_length=128)
    service_name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    alert_type: str = Field(pattern=r"^[a-z][a-z0-9_]{1,62}$")
    environment: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")
    severity: Severity
    fired_at: AwareDatetime
    summary: str = Field(default="", max_length=2000)

    @field_validator("alert_id", "summary")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        if "\x00" in value:  # Postgres cannot store it
            raise ValueError("NUL characters are not allowed")
        return value


def fingerprint(alert: AlertEvent) -> str:
    """Identity of the underlying problem. Excludes alert_id, time and free text."""
    key = "\x1f".join((alert.environment, alert.service_name, alert.alert_type))
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def time_bucket(fired_at: datetime, bucket_seconds: int = DEFAULT_BUCKET_SECONDS) -> int:
    if fired_at.tzinfo is None:
        raise ValueError("fired_at must be timezone-aware")
    if bucket_seconds <= 0:
        raise ValueError("bucket_seconds must be positive")
    return int(fired_at.timestamp()) // bucket_seconds


def workflow_id(
    alert: AlertEvent, bucket_seconds: int = DEFAULT_BUCKET_SECONDS, recurrence: int = 0
) -> str:
    """ID for a *new* incident. An already-active incident for the fingerprint wins over this,
    otherwise two alerts either side of a bucket boundary would start two investigations.

    recurrence counts earlier, already closed incidents in this bucket, so a problem that comes
    back within minutes does not collide with the closed one."""
    if recurrence < 0:
        raise ValueError("recurrence cannot be negative")
    base = f"incident-{fingerprint(alert)}-{time_bucket(alert.fired_at, bucket_seconds)}"
    return f"{base}-r{recurrence}" if recurrence else base
