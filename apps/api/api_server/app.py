"""HTTP surface: signed alert webhook, incident and evidence reads, human approval signals.

The API never records a decision. It authenticates, checks the request against the ledger for a
useful error, and signals the workflow, which is the authority."""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, ValidationError
from starlette.concurrency import run_in_threadpool
from triage_control.contracts import (
    SIGNAL_APPROVE,
    SIGNAL_REJECT,
    Decision,
    StatusRecord,
    WorkflowInput,
)
from triage_control.repository import (
    Claim,
    IncidentDetail,
    IncidentRepository,
    IncidentSummary,
    UnknownIncidentError,
)
from triage_domain import (
    TERMINAL_STATUSES,
    AlertEvent,
    ApprovalStatus,
    IllegalTransitionError,
    IncidentStatus,
)
from triage_domain.base import DomainModel
from triage_snapshots import BlobNotFoundError, SnapshotIntegrityError, SnapshotStore, sha256_hex

from api_server import security
from api_server.gateway import TemporalGateway, TemporalUnavailableError, WorkflowClosedError
from api_server.settings import Settings

logger = logging.getLogger(__name__)


class AlertAccepted(DomainModel):
    incident_id: str
    workflow_id: str
    created: bool


class DecisionRequest(DomainModel):
    """No approver field: identity comes from the token, and unknown fields are rejected."""

    proposal_id: str = Field(min_length=1, max_length=128)
    rationale: str = Field(default="", max_length=2000)


class DecisionSubmitted(DomainModel):
    incident_id: str
    proposal_id: str
    approver_id: str
    status: str = "submitted"


class SnapshotView(DomainModel):
    """One recorded tool response. content is the stored bytes, unchanged, so that the reader
    can hash it again. It is attacker-influenced text."""

    snapshot_id: str
    tool_name: str
    sha256: str
    content: str


def _unavailable() -> HTTPException:
    return HTTPException(503, "workflow engine unavailable; retry", headers={"Retry-After": "5"})


async def _read_limited(request: Request, limit: int) -> bytes:
    """The raw body, refusing to buffer more than limit bytes whatever Content-Length says."""
    too_large = HTTPException(413, "request body too large")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_large
    return bytes(body)


def create_app(
    settings: Settings,
    repository: IncidentRepository,
    temporal_gateway: TemporalGateway,
    *,
    snapshots: SnapshotStore | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    app = FastAPI(title="Incident triage API")
    bearer = HTTPBearer(auto_error=False)

    def approver(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        name = (
            security.approver_for(credentials.credentials, settings.approver_tokens)
            if credentials
            else None
        )
        if name is None:
            raise HTTPException(
                401, "valid bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )
        return name

    Approver = Annotated[str, Depends(approver)]

    async def detail_of(incident_id: str) -> IncidentDetail:
        try:
            return await run_in_threadpool(repository.get_incident, incident_id)
        except UnknownIncidentError:
            raise HTTPException(404, "unknown incident") from None

    async def authenticated_alert(request: Request) -> AlertEvent:
        timestamp = request.headers.get(security.TIMESTAMP_HEADER, "")
        signature = request.headers.get(security.SIGNATURE_HEADER, "")
        rejected = HTTPException(401, "missing, invalid or stale signature")
        if not signature or not security.fresh(timestamp, clock()):
            raise rejected
        body = await _read_limited(request, settings.max_body_bytes)
        if not security.signature_matches(settings.webhook_secret, timestamp, body, signature):
            raise rejected
        try:
            return AlertEvent.model_validate_json(body)
        except ValidationError as error:
            problems = error.errors(include_url=False, include_input=False, include_context=False)
            raise HTTPException(422, problems) from None

    async def fail_orphan(claim: Claim) -> None:
        """The workflow is closed. It normally records a terminal status first, so anything else
        means it died (terminated, failed). Escalate, so later alerts are not absorbed by an
        incident that nothing is investigating."""
        detail = await run_in_threadpool(repository.get_incident, claim.incident_id)
        if detail.incident.status in TERMINAL_STATUSES:
            return
        logger.error("workflow %s closed without a terminal status", claim.workflow_id)
        record = StatusRecord(
            incident_id=claim.incident_id,
            status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
            detail={"reason": "workflow closed without recording an outcome"},
        )
        try:
            await run_in_threadpool(repository.record_status, record)
        except IllegalTransitionError:
            logger.info("incident %s reached a terminal status meanwhile", claim.incident_id)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/alerts", status_code=202)
    async def receive_alert(
        alert: Annotated[AlertEvent, Depends(authenticated_alert)],
    ) -> AlertAccepted:
        claim = await run_in_threadpool(repository.claim_incident, alert)
        accepted = AlertAccepted(
            incident_id=claim.incident_id, workflow_id=claim.workflow_id, created=claim.created
        )
        if not claim.created:
            # Only a redelivered alert_id can land on a closed incident: nothing to signal.
            detail = await run_in_threadpool(repository.get_incident, claim.incident_id)
            if detail.incident.status in TERMINAL_STATUSES:
                return accepted
        try:
            await temporal_gateway.signal_with_start_alert(
                claim.workflow_id,
                WorkflowInput(incident_id=claim.incident_id, first_alert=alert),
                alert,
            )
        except TemporalUnavailableError:
            # The claim stands. A retry, or the next alert with this fingerprint, starts it.
            raise _unavailable() from None
        except WorkflowClosedError:
            # Never investigate one incident twice: acknowledge, so the sender stops retrying.
            await fail_orphan(claim)
        return accepted

    @app.get("/incidents")
    def list_incidents(
        _: Approver, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> tuple[IncidentSummary, ...]:
        return repository.list_incidents(limit)

    @app.get("/incidents/{incident_id}")
    async def get_incident(incident_id: str, _: Approver) -> IncidentDetail:
        return await detail_of(incident_id)

    @app.get("/incidents/{incident_id}/snapshots/{snapshot_id}")
    async def get_snapshot(
        incident_id: str, snapshot_id: str, _: Approver, response: Response
    ) -> SnapshotView:
        investigation = (await detail_of(incident_id)).investigation
        manifest = investigation.result.manifest if investigation else ()
        # Only an ID listed on this incident reaches the store: the path never becomes a key.
        ref = next((r for r in manifest if r.snapshot_id == snapshot_id), None)
        if ref is None:
            raise HTTPException(404, "snapshot is not part of this incident")
        if snapshots is None:
            raise HTTPException(503, "snapshot store is not configured")
        try:
            body = await run_in_threadpool(snapshots.read_bytes, ref.snapshot_id)
        except BlobNotFoundError:
            raise HTTPException(404, "snapshot is missing from the store") from None
        except SnapshotIntegrityError:
            logger.error("snapshot %s does not match its address", ref.snapshot_id)
            raise HTTPException(500, "stored snapshot does not match its SHA-256") from None
        except (BotoCoreError, ClientError, OSError):
            logger.warning("snapshot store failed", exc_info=True)
            raise HTTPException(503, "snapshot store unavailable; retry") from None
        response.headers["Cache-Control"] = "no-store"
        return SnapshotView(
            snapshot_id=ref.snapshot_id,
            tool_name=ref.tool_name,
            sha256=sha256_hex(body),
            content=body.decode("utf-8", errors="replace"),
        )

    async def submit(
        incident_id: str, request: DecisionRequest, approver_id: str, signal: str
    ) -> DecisionSubmitted:
        detail = await detail_of(incident_id)
        proposal = detail.proposal
        if proposal is None:
            raise HTTPException(409, "incident is not awaiting approval")
        if proposal.proposal_id != request.proposal_id:
            raise HTTPException(409, "proposal_id does not match the incident's proposal")
        if proposal.approval_status == ApprovalStatus.EXPIRED:
            raise HTTPException(409, "proposal has expired")
        if proposal.approval_status != ApprovalStatus.PENDING:
            raise HTTPException(409, "proposal has already been decided")
        if detail.incident.status != IncidentStatus.AWAITING_APPROVAL:
            raise HTTPException(409, "incident is not awaiting approval")
        if proposal.expires_at <= datetime.fromtimestamp(clock(), UTC):
            raise HTTPException(409, "proposal has expired")
        decision = Decision(
            proposal_id=request.proposal_id,
            approver_id=approver_id,
            rationale=request.rationale,
        )
        try:
            await temporal_gateway.signal_decision(
                detail.incident.temporal_workflow_id, signal, decision
            )
        except TemporalUnavailableError:
            raise _unavailable() from None
        except WorkflowClosedError:
            raise HTTPException(409, "the workflow is no longer waiting") from None
        return DecisionSubmitted(
            incident_id=incident_id, proposal_id=request.proposal_id, approver_id=approver_id
        )

    @app.post("/incidents/{incident_id}/approve", status_code=202)
    async def approve(
        incident_id: str, request: DecisionRequest, approver_id: Approver
    ) -> DecisionSubmitted:
        return await submit(incident_id, request, approver_id, SIGNAL_APPROVE)

    @app.post("/incidents/{incident_id}/reject", status_code=202)
    async def reject(
        incident_id: str, request: DecisionRequest, approver_id: Approver
    ) -> DecisionSubmitted:
        return await submit(incident_id, request, approver_id, SIGNAL_REJECT)

    return app
