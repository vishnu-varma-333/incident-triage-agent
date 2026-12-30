"""Ledger writes. The repository is synchronous, so it runs off the event loop."""

import asyncio
from collections.abc import Callable

import psycopg
from temporalio import activity
from temporalio.exceptions import ApplicationError
from triage_control.contracts import (
    RECORD_INVESTIGATION,
    RECORD_PROPOSAL,
    RECORD_STATUS,
    InvestigationRecord,
    ProposalRecord,
    StatusRecord,
)
from triage_control.repository import IncidentRepository


async def _write[Record](method: Callable[[Record], None], record: Record) -> None:
    try:
        await asyncio.to_thread(method, record)
    except (psycopg.IntegrityError, psycopg.DataError) as error:
        # The same row will be refused every time: fail now so the workflow can escalate.
        raise ApplicationError(
            str(error), type="LedgerRejectedWrite", non_retryable=True
        ) from error


class RecordActivities:
    def __init__(self, repository: IncidentRepository) -> None:
        self.repository = repository

    @activity.defn(name=RECORD_STATUS)
    async def record_status(self, record: StatusRecord) -> None:
        await _write(self.repository.record_status, record)

    @activity.defn(name=RECORD_INVESTIGATION)
    async def record_investigation(self, record: InvestigationRecord) -> None:
        await _write(self.repository.record_investigation, record)

    @activity.defn(name=RECORD_PROPOSAL)
    async def record_proposal(self, record: ProposalRecord) -> None:
        await _write(self.repository.record_proposal, record)
