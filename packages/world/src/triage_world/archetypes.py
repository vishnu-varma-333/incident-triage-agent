"""Failure modes. Each one only perturbs leaf behaviour; cascades emerge from timeouts."""

import random
from dataclasses import dataclass, field
from enum import StrEnum

from triage_world.topology import Call

FLAG = "fast_checkout_v2"


class Archetype(StrEnum):
    BAD_MIGRATION = "bad_migration"
    POOL_EXHAUSTION = "pool_exhaustion"
    DEPENDENCY_TIMEOUT = "dependency_timeout"
    BAD_FEATURE_FLAG = "bad_feature_flag"
    BENIGN_SPIKE = "benign_spike"


@dataclass(frozen=True)
class CommitSpec:
    service: str
    message: str
    path: str
    removed: str
    added: str
    deploy_offset_s: int
    """Deploy time relative to fault onset (negative = before)."""


@dataclass(frozen=True)
class Effect:
    extra_ms: float = 0.0
    error: str | None = None
    log: str | None = None


@dataclass(frozen=True)
class Plan:
    onset_before_alert_s: int
    alert_service: str
    alert_type: str
    commits: tuple[CommitSpec, ...]
    culprit_service: str
    expected_action: str | None
    culprit_commit: int | None = None
    culprit_flag: str | None = None
    duration_s: int | None = None
    flag_from: int = 10
    flag_to: int = 10
    extra: dict[str, str] = field(default_factory=dict)


COPY_CHANGE = (
    "copy: update order confirmation wording",
    "templates/confirm.txt",
    "Thanks for your order!",
    "Thank you, your order is confirmed.",
)
LOG_CHANGE = (
    "chore: add request id to access logs",
    "middleware/logging.py",
    'log.info("request", path=path)',
    'log.info("request", path=path, request_id=request_id)',
)


def _noise(service: str, change: tuple[str, str, str, str], offset_s: int) -> CommitSpec:
    """A harmless change, there to be ruled out."""
    return CommitSpec(service, *change, deploy_offset_s=offset_s)


PLANS: dict[Archetype, Plan] = {
    Archetype.BAD_MIGRATION: Plan(
        onset_before_alert_s=420,
        alert_service="checkout-api",
        alert_type="p99_latency",
        commits=(
            CommitSpec(
                "checkout-api",
                "perf(orders): drop unused index to speed up writes",
                "migrations/0042_orders_index.sql",
                "-- no migration",
                "DROP INDEX CONCURRENTLY idx_orders_customer_id;",
                -60,
            ),
            _noise("catalog-api", LOG_CHANGE, -1200),
        ),
        culprit_service="checkout-api",
        culprit_commit=0,
        expected_action="revert_commit",
    ),
    Archetype.POOL_EXHAUSTION: Plan(
        onset_before_alert_s=600,
        alert_service="inventory-svc",
        alert_type="error_rate",
        commits=(_noise("checkout-api", COPY_CHANGE, 180),),
        culprit_service="inventory-svc",
        expected_action="adjust_pool_limit",
    ),
    Archetype.DEPENDENCY_TIMEOUT: Plan(
        onset_before_alert_s=480,
        alert_service="edge-gateway",
        alert_type="error_rate",
        commits=(_noise("edge-gateway", LOG_CHANGE, -1500),),
        culprit_service="psp-gateway",
        expected_action=None,
    ),
    Archetype.BAD_FEATURE_FLAG: Plan(
        onset_before_alert_s=360,
        alert_service="checkout-api",
        alert_type="error_rate",
        commits=(_noise("payments-svc", LOG_CHANGE, -1100),),
        culprit_service="checkout-api",
        culprit_flag=FLAG,
        flag_to=100,
        expected_action="disable_feature_flag",
    ),
    Archetype.BENIGN_SPIKE: Plan(
        onset_before_alert_s=300,
        alert_service="catalog-api",
        alert_type="error_rate",
        commits=(_noise("flag-service", LOG_CHANGE, -1300),),
        culprit_service="catalog-api",
        duration_s=45,
        expected_action=None,
    ),
}


class Fault:
    def __init__(self, archetype: Archetype, onset_ns: int, rng: random.Random) -> None:
        self.archetype = archetype
        self.plan = PLANS[archetype]
        self.onset_ns = onset_ns
        self.rng = rng

    def seconds_in(self, t_ns: int) -> float | None:
        """Seconds since onset while the fault is active, else None."""
        elapsed = (t_ns - self.onset_ns) / 1e9
        if elapsed < 0 or (self.plan.duration_s is not None and elapsed > self.plan.duration_s):
            return None
        return elapsed

    def pool(self, service: str, t_ns: int) -> tuple[int, int]:
        """(connections in use, requests waiting) out of a pool of 20."""
        elapsed = self.seconds_in(t_ns)
        leaking = self.archetype is Archetype.POOL_EXHAUSTION and service == "inventory-svc"
        if leaking and elapsed is not None:
            return min(20, 7 + int(elapsed / 12)), max(0, int((elapsed - 160) / 9))
        return self.rng.randint(3, 8), 0

    def effect(self, call: Call, caller: str | None, t_ns: int, flagged: bool) -> Effect:
        elapsed = self.seconds_in(t_ns)
        # The flag bug exists whenever the path is taken; the rollout changes how often.
        if self.archetype is Archetype.BAD_FEATURE_FLAG:
            if call.service == "checkout-api" and flagged and self.rng.random() < 0.35:
                return Effect(error="TypeError: 'NoneType' object has no attribute 'amount'")
            return Effect()
        if elapsed is None:
            return Effect()
        match self.archetype:
            case Archetype.BAD_MIGRATION if call.name == "select_orders_by_customer":
                extra = self.rng.uniform(1500, 4200)
                log = f"slow statement {extra:.0f} ms: SELECT * FROM orders WHERE customer_id = $1"  # noqa: S608
                return Effect(extra_ms=extra, log=log + " (Seq Scan)")
            case Archetype.POOL_EXHAUSTION if call.service == "inventory-svc":
                in_use, waiting = self.pool(call.service, t_ns)
                if in_use >= 20 and self.rng.random() < min(0.9, 0.2 + waiting / 40):
                    return Effect(
                        extra_ms=1000,
                        error="timeout acquiring database connection from pool "
                        f"(max=20, waiting={waiting})",
                    )
                return Effect(extra_ms=max(0, in_use - 12) * 25)
            case Archetype.DEPENDENCY_TIMEOUT if call.service == "psp-gateway":
                return Effect(extra_ms=self.rng.uniform(1500, 5500))
            case Archetype.BENIGN_SPIKE if call.service == "catalog-api":
                if self.rng.random() < 0.6:
                    return Effect(error="connection reset: instance is restarting")
            case _:
                pass
        return Effect()
