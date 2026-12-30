"""Loading and replaying recorded fixtures, and what of a replay a person would be shown."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from pydantic import JsonValue
from triage_domain import AlertEvent
from triage_reasoning import bundle
from triage_reasoning.collect import load_evidence_book
from triage_reasoning.evidence import EvidenceBook
from triage_reasoning.graph import InvestigationResult
from triage_reasoning.publish import for_humans
from triage_reasoning.verifier import is_supported, verify
from triage_snapshots import SnapshotStore
from triage_world.scenario import GroundTruth

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HISTORIES = FIXTURES / "histories"
NONE_RECORDED = (
    "no recorded fixtures in evals/fixtures; record them with "
    "`uv run --env-file .env python evals/record.py --yes` (spends money)"
)


class NetworkBlocked(RuntimeError):
    pass


def refuse_network(*args: Any, **kwargs: Any) -> NoReturn:
    raise NetworkBlocked("network access during an offline eval")


def discover(root: Path = FIXTURES) -> list[Path]:
    """Every fixture directory. An incomplete one is returned too, so that it fails loudly."""
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.iterdir()
        if path.is_dir() and path != root / "histories" and not path.name.startswith((".", "_"))
    )


def write_json(path: Path, value: JsonValue) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def is_scripted(directory: Path) -> bool:
    return bool(json.loads((directory / "meta.json").read_text())["scripted"])


@dataclass(frozen=True)
class Replayed:
    truth: GroundTruth
    alert: AlertEvent
    expected: InvestigationResult
    result: InvestigationResult
    book: EvidenceBook


async def replay_fixture(directory: Path) -> Replayed:
    result = await bundle.replay(directory)
    return Replayed(
        truth=GroundTruth.model_validate_json((directory / "truth.json").read_text()),
        alert=AlertEvent.model_validate_json((directory / "alert.json").read_text()),
        expected=InvestigationResult.model_validate_json((directory / "expected.json").read_text()),
        result=result,
        # Reads every snapshot back and checks its bytes against its address.
        book=load_evidence_book(SnapshotStore(bundle.blob_root(directory)), result.manifest),
    )


def surfaced(replayed: Replayed) -> InvestigationResult:
    """The report as the worker would hand it to a person."""
    return for_humans(replayed.result, replayed.book, replayed.alert)


def unverified(report: InvestigationResult, book: EvidenceBook, alert: AlertEvent) -> list[str]:
    """Everything in a surfaced report that the recorded snapshots do not support.

    The conclusion is verified again rather than trusting the report's own verdict. Hypothesis
    labels and evidence lists are checked too. Violations listed in the report as blocked are
    not claims, so they are skipped."""
    problems: list[str] = []
    conclusion = report.conclusion
    if conclusion is not None:
        found = verify(conclusion, book, alert.service_name, alert.fired_at)
        problems += [violation.detail for violation in found.violations]
    texts: list[str] = []
    for h in report.hypotheses:
        texts += [h.label, h.claim, *h.supporting, *h.refuting]
    if proposal := report.proposal:
        texts += [proposal.target_service, proposal.rollback_plan]
        if conclusion is None:
            problems.append("a proposal without a verified conclusion")
        elif (
            proposal.target_service != conclusion.root_cause_service
            or proposal.diff_payload.get("sha") != conclusion.culprit_sha
            or proposal.diff_payload.get("flag") != conclusion.culprit_flag
        ):
            problems.append("the proposal does not match the verified conclusion")
    problems += [
        f"unsupported text: {text!r}"
        for text in texts
        if not is_supported(text, book, alert.fired_at)
    ]
    return problems
