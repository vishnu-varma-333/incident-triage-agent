"""First evidence sweep: fixed queries derived only from the alert, so it is reproducible."""

from collections.abc import Iterable
from datetime import timedelta

from pydantic import JsonValue
from triage_domain import AlertEvent, SnapshotRef
from triage_snapshots import SnapshotIntegrityError, SnapshotStore, args_hash
from triage_tools.gateway import ToolGateway, ToolResult

from triage_reasoning.evidence import EvidenceBook

LOOKBACK = timedelta(minutes=30)


def initial_queries(alert: AlertEvent) -> list[tuple[str, dict[str, JsonValue]]]:
    end = alert.fired_at + timedelta(minutes=1)
    window: dict[str, JsonValue] = {
        "start": (alert.fired_at - LOOKBACK).isoformat(),
        "end": end.isoformat(),
    }
    history: dict[str, JsonValue] = {
        "start": (alert.fired_at - timedelta(days=7)).isoformat(),
        "end": end.isoformat(),
    }
    service: dict[str, JsonValue] = {"service": alert.service_name}
    return [
        ("telemetry.log_error_summary", window),
        ("telemetry.service_metrics", service | window),
        ("git.list_deploys", history),
        ("git.list_flag_changes", history),
        ("runbooks.get_dependencies", service),
        ("runbooks.get_runbook", service),
    ]


async def collect_initial_evidence(gateway: ToolGateway, alert: AlertEvent) -> EvidenceBook:
    book = EvidenceBook()
    for tool, args in initial_queries(alert):
        book.add(tool, args, await gateway.call(tool, args))
    return book


def load_evidence_book(store: SnapshotStore, manifest: Iterable[SnapshotRef]) -> EvidenceBook:
    """Rebuild a recorded sweep without calling any tool. Fails on any mismatch."""
    book = EvidenceBook()
    for ref in manifest:
        snapshot = store.read(ref.snapshot_id)  # checks the bytes against their address
        if snapshot.tool_name != ref.tool_name or args_hash(snapshot.args) != ref.args_hash:
            raise SnapshotIntegrityError(f"manifest does not describe {ref.snapshot_id}")
        book.add(ref.tool_name, snapshot.args, ToolResult(snapshot.payload, ref))
    return book
