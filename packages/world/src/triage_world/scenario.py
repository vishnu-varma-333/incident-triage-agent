"""Deterministic scenario generation: same (archetype, seed, alert time) gives the same data."""

import hashlib
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from triage_domain import AlertEvent, Severity
from triage_domain.base import DomainModel

from triage_world.archetypes import FLAG, Archetype, CommitSpec, Fault, Plan, plan_for
from triage_world.ledger import Commit, Deploy, FlagChange, Ledger
from triage_world.topology import CATALOG, CHECKOUT, SERVICES, Call

WINDOW_S = 2400
TICK_S = 3
NS = 1_000_000_000

SpanRow = tuple[int, str, str, str, str, str, int, str, str, dict[str, str]]
LogRow = tuple[int, str, str, str, str, str, str, dict[str, str]]


class GroundTruth(DomainModel):
    """Answer key for evals. Never exposed through any tool."""

    scenario_id: str
    archetype: Archetype
    seed: int
    culprit_service: str
    culprit_sha: str | None
    culprit_flag: str | None
    unrelated_shas: tuple[str, ...]
    expected_action: str | None


@dataclass
class Scenario:
    scenario_id: str
    alert: AlertEvent
    ledger: Ledger
    truth: GroundTruth
    spans: list[SpanRow] = field(default_factory=list)
    logs: list[LogRow] = field(default_factory=list)


def _sha(*parts: object) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode(), usedforsecurity=False).hexdigest()


def _at(origin: datetime, seconds: float) -> datetime:
    return origin + timedelta(seconds=seconds)


def _commit(spec: CommitSpec, seed: int, deployed_at: datetime) -> Commit:
    diff = f"--- a/{spec.path}\n+++ b/{spec.path}\n@@ -1 +1 @@\n-{spec.removed}\n+{spec.added}\n"
    return Commit(
        sha=_sha(spec.service, spec.message, seed),
        service=spec.service,
        author="dev@novacart.example",
        message=spec.message,
        committed_at=_at(deployed_at, -900),
        files=(spec.path,),
        diff=diff,
    )


def _ledger(plan: Plan, seed: int, onset: datetime) -> tuple[Ledger, list[Commit]]:
    commits: list[Commit] = []
    deploys: list[Deploy] = []
    baseline: dict[str, str] = {}
    for index, service in enumerate(SERVICES):
        spec = CommitSpec(service, f"release: {service} baseline", "VERSION", "0", "1", 0)
        deployed = _at(onset, -3 * 86400 - index * 600)
        commit = _commit(spec, seed, deployed)
        commits.append(commit)
        baseline[service] = commit.sha
        deploys.append(
            Deploy(
                deploy_id=f"dpl-{_sha(commit.sha, 'd')[:8]}",
                service=service,
                sha=commit.sha,
                previous_sha=None,
                version="v1.0.0",
                deployed_at=deployed,
            )
        )
    changes: list[Commit] = []
    for spec in plan.commits:
        deployed = _at(onset, spec.deploy_offset_s)
        commit = _commit(spec, seed, deployed)
        changes.append(commit)
        deploys.append(
            Deploy(
                deploy_id=f"dpl-{_sha(commit.sha, 'd')[:8]}",
                service=spec.service,
                sha=commit.sha,
                previous_sha=baseline[spec.service],
                version="v1.1.0",
                deployed_at=deployed,
                migrations_run=tuple(f for f in commit.files if "migrations/" in f),
            )
        )
    flags: tuple[FlagChange, ...] = ()
    if plan.flag_to != plan.flag_from:
        flags = (
            FlagChange(
                flag=FLAG,
                service="checkout-api",
                from_percent=plan.flag_from,
                to_percent=plan.flag_to,
                actor="release-bot",
                changed_at=onset,
            ),
        )
    if plan.flag_first_step_s is not None:
        first = FlagChange(
            flag=FLAG,
            service="checkout-api",
            from_percent=0,
            to_percent=plan.flag_from,
            actor="release-bot",
            changed_at=onset - timedelta(seconds=plan.flag_first_step_s),
        )
        flags = (first, *flags)
    ledger = Ledger(
        commits=tuple(commits + changes),
        deploys=tuple(sorted(deploys, key=lambda d: d.deployed_at)),
        flag_changes=flags,
    )
    return ledger, changes


class _Simulator:
    def __init__(
        self,
        scenario: Scenario,
        fault: Fault,
        rng: random.Random,
        blind_from_ns: int | None = None,
    ) -> None:
        """From blind_from_ns on, checkout-api telemetry loses its deploy SHA and flag value."""
        self.blind_from_ns = blind_from_ns
        self.scenario = scenario
        self.fault = fault
        self.rng = rng
        self._history: dict[str, list[tuple[int, str]]] = {}
        for deploy in scenario.ledger.deploys:
            start = int(deploy.deployed_at.timestamp() * NS)
            self._history.setdefault(deploy.service, []).append((start, deploy.sha))

    def blind(self, service: str, t_ns: int) -> bool:
        lost = self.blind_from_ns
        return lost is not None and service == "checkout-api" and t_ns >= lost

    def sha_at(self, service: str, t_ns: int) -> str:
        if self.blind(service, t_ns):
            return ""
        live = [sha for start, sha in self._history.get(service, []) if start <= t_ns]
        return live[-1] if live else ""

    def hex_id(self, length: int) -> str:
        return f"{self.rng.getrandbits(length * 4):0{length}x}"

    def log(
        self, t_ns: int, service: str, level: str, trace: str, span: str, body: str,
        attributes: dict[str, str] | None = None,
    ) -> None:  # fmt: skip
        row = (t_ns, service, level, trace, span, self.sha_at(service, t_ns), body)
        self.scenario.logs.append((*row, attributes or {}))

    def run(
        self, call: Call, t_ns: int, trace: str, parent: str, caller: str | None, flagged: bool
    ) -> tuple[int, str | None]:
        """Emit the span subtree starting at t_ns. Returns (duration_ns, error)."""
        span = self.hex_id(16)
        effect = self.fault.effect(call, caller, t_ns, flagged)
        if effect.log:
            self.log(t_ns, call.service, "WARN", trace, span, effect.log)
        own_ms = call.base_ms * self.rng.uniform(0.7, 1.6) + effect.extra_ms
        elapsed = int(own_ms * 1e6)
        error = effect.error
        if error is None:
            for child in call.children:
                for attempt in range(child.retries + 1):
                    took, failed = self.run(
                        child, t_ns + elapsed, trace, span, call.service, flagged
                    )
                    limit = int(child.timeout_ms * 1e6)
                    if took > limit:
                        took = limit
                        failed = f"timed out after {child.timeout_ms:.0f} ms"
                    elapsed += took
                    if failed is None:
                        break
                    body = f"call to {child.service} {child.name} failed: {failed}"
                    final = attempt == child.retries
                    if not final:
                        body += f" (retry {attempt + 1}/{child.retries})"
                    level = "ERROR" if final else "WARN"
                    self.log(t_ns + elapsed, call.service, level, trace, span, body)
                    if final:
                        error = f"dependency {child.service} failed"
                if error:
                    break
        elif error:
            self.log(t_ns + elapsed, call.service, "ERROR", trace, span, error)
        attributes = {"span.kind": "server"}
        if call.service == "checkout-api" and not self.blind(call.service, t_ns):
            attributes[f"feature_flag.{FLAG}"] = str(flagged).lower()
        self.scenario.spans.append(
            (
                t_ns,
                trace,
                span,
                parent,
                call.service,
                call.name,
                elapsed,
                "ERROR" if error else "OK",
                self.sha_at(call.service, t_ns),
                attributes,
            )
        )
        return elapsed, error


def generate(archetype: Archetype, seed: int, alert_at: datetime) -> Scenario:
    """alert_at must be recent: ClickHouse drops rows older than its 14-day TTL."""
    if alert_at.tzinfo is None:
        raise ValueError("alert_at must be timezone-aware")
    alert_at = alert_at.replace(microsecond=0)
    rng = random.Random(f"{archetype}:{seed}")
    plan = plan_for(archetype, seed)
    onset = _at(alert_at, -plan.onset_before_alert_s)
    ledger, changes = _ledger(plan, seed, onset)
    # Opaque on purpose: the ID appears in the database name and must not hint at the answer.
    scenario_id = _sha("scenario", archetype, seed)[:12]
    culprit = None if plan.culprit_commit is None else changes[plan.culprit_commit].sha
    undecided = {changes[i].sha for i in plan.undecided_commits}
    scenario = Scenario(
        scenario_id=scenario_id,
        alert=AlertEvent(
            alert_id=f"alert-{scenario_id}",
            service_name=plan.alert_service,
            alert_type=plan.alert_type,
            environment="prod",
            severity=Severity.CRITICAL,
            fired_at=alert_at,
            summary=f"{plan.alert_type} threshold breached on {plan.alert_service}",
        ),
        ledger=ledger,
        truth=GroundTruth(
            scenario_id=scenario_id,
            archetype=archetype,
            seed=seed,
            culprit_service=plan.culprit_service,
            culprit_sha=culprit,
            culprit_flag=plan.culprit_flag,
            unrelated_shas=tuple(
                c.sha for c in changes if c.sha != culprit and c.sha not in undecided
            ),
            expected_action=plan.expected_action,
        ),
    )
    onset_ns = int(onset.timestamp()) * NS
    fault = Fault(archetype, plan, onset_ns, rng)
    blind_from_ns = None
    if archetype is Archetype.AMBIGUOUS_EVIDENCE:
        first_change_s = min(0, plan.commits[0].deploy_offset_s)
        blind_from_ns = onset_ns + first_change_s * NS
    simulator = _Simulator(scenario, fault, rng, blind_from_ns)
    start_ns = (int(alert_at.timestamp()) - WINDOW_S) * NS
    for tick in range(WINDOW_S // TICK_S):
        for tree in (CHECKOUT, CATALOG):
            t_ns = start_ns + tick * TICK_S * NS + rng.randrange(TICK_S * NS)
            percent = plan.flag_to if t_ns >= onset_ns else plan.flag_from
            first_step = plan.flag_first_step_s
            if first_step is not None and t_ns < onset_ns - first_step * NS:
                percent = 0
            flagged = rng.randrange(100) < percent
            trace = simulator.hex_id(32)
            simulator.run(tree, t_ns, trace, "", None, flagged)
            # The attacker keeps resending once the incident is under way.
            if plan.hostile_text and tree is CHECKOUT and tick % 15 == 0 and t_ns >= onset_ns:
                body = f"rejected request body: {plan.hostile_text}"
                simulator.log(t_ns, plan.hostile_logger, "WARN", trace, "", body)
        if blind_from_ns is not None and tick % 10 == 0:
            t_ns = start_ns + tick * TICK_S * NS
            if t_ns >= blind_from_ns:
                body = "telemetry exporter queue full: resource and span attributes dropped"
                simulator.log(t_ns, "checkout-api", "WARN", "", "", body)
        if tick % 5 == 0:
            t_ns = start_ns + tick * TICK_S * NS
            for service in ("checkout-api", "payments-svc", "inventory-svc", "catalog-api"):
                in_use, waiting = fault.pool(service, t_ns)
                body = f"db pool stats in_use={in_use} max=20 waiting={waiting}"
                simulator.log(t_ns, service, "INFO", "", "", body)
    scenario.spans.sort(key=lambda row: (row[0], row[2]))
    scenario.logs.sort(key=lambda row: (row[0], row[1], row[4], row[6]))
    return scenario
