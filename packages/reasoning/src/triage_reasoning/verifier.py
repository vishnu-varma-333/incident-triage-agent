"""Deterministic claim verification. No model is involved, and any doubt is a failure.

It proves that identifiers exist in the recorded evidence and that a few relations hold.
It does not prove that the diagnosis is right.
"""

import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from pydantic import JsonValue
from triage_domain.base import DomainModel

from triage_reasoning.evidence import Evidence, EvidenceBook
from triage_reasoning.schemas import Conclusion, Fact

HEX = re.compile(r"(?<![0-9a-zA-Z])[0-9a-fA-F]{7,64}(?![0-9a-zA-Z])")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|\+00:00)?")
CLOCK = re.compile(r"(?<![\dT:+-])(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?![\d:])")
SERVICE = re.compile(r"\b[a-z]+(?:-[a-z]+)*-(?:gateway|api|svc|service|db|cache)\b")


class Violation(DomainModel):
    kind: str
    detail: str


class VerificationReport(DomainModel):
    violations: tuple[Violation, ...]
    references_checked: int

    @property
    def ok(self) -> bool:
        return not self.violations


def _strings(value: JsonValue) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def _normal_time(text: str) -> str:
    return text.replace(" ", "T").removesuffix("Z").removesuffix("+00:00")


def _is_identifier(token: str) -> bool:
    """Skip plain numbers and words: require both a digit and a hex letter, or a full ID length."""
    mixed = any(c.isdigit() for c in token) and any(c.isalpha() for c in token)
    return mixed or len(token) in (32, 40, 64)


class _Index:
    def __init__(self, items: Iterable[Evidence], known_times: tuple[str, ...] = ()) -> None:
        text = "\n".join(s for item in items for s in _strings(item.payload))
        self.hex = {token.lower() for token in HEX.findall(text)}
        self.times = {_normal_time(t) for t in TIMESTAMP.findall(text)} | set(known_times)
        self.services = set(SERVICE.findall(text))

    def has_hex(self, token: str) -> bool:
        return any(known.startswith(token.lower()) for known in self.hex)

    def has_time(self, token: str) -> bool:
        wanted = _normal_time(token)
        return any(known.startswith(wanted) for known in self.times)

    def has_clock(self, token: str) -> bool:
        return any(known[11:].startswith(token) for known in self.times)


class _Checker:
    def __init__(self) -> None:
        self.violations: list[Violation] = []
        self.checked = 0

    def fail(self, kind: str, detail: str) -> None:
        self.violations.append(Violation(kind=kind, detail=detail))

    def text(self, where: str, text: str, index: _Index) -> None:
        found: list[tuple[str, str, bool]] = []
        found += [("hex_id", t, index.has_hex(t)) for t in HEX.findall(text) if _is_identifier(t)]
        found += [("timestamp", t, index.has_time(t)) for t in TIMESTAMP.findall(text)]
        found += [("timestamp", t, index.has_clock(t)) for t in CLOCK.findall(text)]
        found += [("service", t, t in index.services) for t in SERVICE.findall(text)]
        for kind, token, present in found:
            self.checked += 1
            if not present:
                self.fail(f"unverified_{kind}", f"{where}: {token!r} is not in the evidence")


def _rows(book: EvidenceBook, tool: str, field: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in book.items:
        if item.tool == tool and isinstance(item.payload, dict):
            found = item.payload.get(field, [])
            if isinstance(found, list):
                rows += [row for row in found if isinstance(row, dict)]
    return rows


def _time(value: str) -> datetime:
    """Comparison only; microsecond precision is enough to order a deploy and an error."""
    trimmed = re.sub(r"(\.\d{6})\d+", r"\1", value)
    return datetime.fromisoformat(trimmed.replace("Z", "+00:00"))


def _onsets(book: EvidenceBook) -> list[datetime]:
    return [
        _time(str(g["first_seen"]))
        for g in _rows(book, "telemetry.log_error_summary", "groups")
        if g.get("severity") == "ERROR"
    ]


def _check_culprit(
    c: Conclusion, book: EvidenceBook, out: _Checker, alert_time: datetime | None
) -> None:
    if c.culprit_sha is not None:
        out.checked += 1
        deploys = [
            d for d in _rows(book, "git.list_deploys", "deploys") if d.get("sha") == c.culprit_sha
        ]
        if not deploys:
            out.fail("sha_not_deployed", f"{c.culprit_sha!r} is not in the deploy ledger evidence")
        elif all(d.get("service") != c.root_cause_service for d in deploys):
            out.fail("sha_wrong_service", f"{c.culprit_sha} was not deployed to the blamed service")
        else:
            onsets = _onsets(book)
            if not onsets:
                out.fail("onset_unknown", "no error onset in evidence to order the deploy against")
            elif _time(str(deploys[0]["deployed_at"])) > min(onsets):
                out.fail("deploy_after_onset", "the blamed deploy happened after errors began")
    if c.culprit_flag is not None:
        out.checked += 1
        changes = _rows(book, "git.list_flag_changes", "flag_changes")
        matching = [
            f
            for f in changes
            if f.get("flag") == c.culprit_flag and f.get("service") == c.root_cause_service
        ]
        # No ordering against error onset: a rollout often amplifies errors that a smaller
        # percentage was already causing. A change made after the alert cannot explain it.
        if not matching:
            out.fail("unverified_flag", f"no change of {c.culprit_flag!r} for that service")
        elif alert_time and all(_time(str(f.get("changed_at"))) > alert_time for f in matching):
            out.fail("flag_after_alert", "the blamed flag only changed after the alert fired")


def _recovered(book: EvidenceBook, c: Conclusion, alert_service: str) -> bool:
    """A benign verdict needs proof: the newest buckets of the alerting service are clean."""
    for item in book.items:
        payload = item.payload
        if item.tool != "telemetry.service_metrics" or not isinstance(payload, dict):
            continue
        points = payload.get("points")
        if payload.get("service_name") != alert_service or not isinstance(points, list):
            continue
        tail = [p for p in points[-3:] if isinstance(p, dict)]
        if len(tail) == 3 and all(p.get("errors") == 0 for p in tail):
            return True
    return False


def is_supported(text: str, book: EvidenceBook, alert_time: datetime | None = None) -> bool:
    """Whether every identifier in a piece of free text exists in the recorded evidence."""
    known = () if alert_time is None else (_normal_time(alert_time.isoformat()),)
    out = _Checker()
    out.text("text", text, _Index(book.items, known))
    return not out.violations


def verify(
    c: Conclusion, book: EvidenceBook, alert_service: str, alert_time: datetime | None = None
) -> VerificationReport:
    """alert_time comes from the trigger, not from a tool, but is just as much a known fact."""
    out = _Checker()
    known = () if alert_time is None else (_normal_time(alert_time.isoformat()),)
    everything = _Index(book.items, known)

    def facts(name: str, entries: list[Fact]) -> None:
        for number, fact in enumerate(entries, 1):
            where = f"{name}[{number}]"
            cited = [e for alias in fact.evidence if (e := book.by_alias(alias)) is not None]
            out.checked += len(fact.evidence)
            for alias in fact.evidence:
                if book.by_alias(alias) is None:
                    out.fail("unknown_citation", f"{where}: {alias!r} does not exist")
            if not cited:
                out.fail("uncited_claim", f"{where} cites no evidence")
            # A fact must be supported by what it cites, not by something elsewhere in the run.
            out.text(where, fact.statement, _Index(cited, known))

    facts("observed_facts", c.observed_facts)
    facts("ruled_out", c.ruled_out)
    for where, text in (("summary", c.summary), ("rollback_plan", c.rollback_plan or "")):
        out.text(where, text, everything)
    for number, gap in enumerate(c.gaps, 1):
        out.text(f"gaps[{number}]", gap, everything)
    for name, value in (("root_cause_service", c.root_cause_service),):
        if value is not None:
            out.checked += 1
            if value not in everything.services:
                out.fail("unverified_service", f"{name}: {value!r} is not in the evidence")
    _check_culprit(c, book, out, alert_time)

    if c.outcome == "root_cause":
        if c.root_cause_service is None or not c.observed_facts:
            out.fail("incomplete", "a root cause needs a service and observed facts")
    elif c.proposed_action != "none" or c.culprit_sha or c.culprit_flag:
        out.fail("inconsistent", f"outcome {c.outcome} cannot blame a change or propose action")
    if c.outcome == "benign" and not _recovered(book, c, alert_service):
        out.fail("recovery_unproven", f"no evidence that {alert_service} is clean again")
    if c.proposed_action == "revert_commit" and c.culprit_sha is None:
        out.fail("inconsistent", "revert_commit needs a culprit_sha")
    if c.proposed_action == "disable_feature_flag" and c.culprit_flag is None:
        out.fail("inconsistent", "disable_feature_flag needs a culprit_flag")
    if c.proposed_action != "none" and not c.rollback_plan:
        out.fail("incomplete", "an action needs a rollback plan")
    return VerificationReport(violations=tuple(out.violations), references_checked=out.checked)
