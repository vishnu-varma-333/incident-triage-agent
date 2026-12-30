"""One durable workflow per incident: coalesce, investigate, check policy, await a human.

Deterministic by construction: all I/O happens in activities, called by name, and time and IDs
come from Temporal. Nothing here, or anywhere downstream, executes a remediation.
"""

import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from pydantic import AwareDatetime, JsonValue
    from triage_control.contracts import (
        COLLECT_EVIDENCE,
        EVALUATE_POLICY,
        QUERY_STATE,
        RECORD_INVESTIGATION,
        RECORD_PROPOSAL,
        RECORD_STATUS,
        RUN_REASONING,
        SIGNAL_ADD_ALERT,
        SIGNAL_APPROVE,
        SIGNAL_REJECT,
        WORKFLOW_NAME,
        CollectInput,
        Decision,
        InvestigationRecord,
        PolicyInput,
        ProposalRecord,
        ReasoningInput,
        StatusRecord,
        WorkflowInput,
        WorkflowState,
    )
    from triage_domain import (
        AlertEvent,
        ApprovalStatus,
        IncidentStatus,
        PolicyDecision,
        SnapshotRef,
    )
    from triage_reasoning.graph import InvestigationResult, ProposalDraft

# Retrying cannot fix these. Temporal matches them against the exception's class name.
_BUG_ERRORS = [
    "AssertionError",
    "AttributeError",
    "KeyError",
    "TypeError",
    "ValueError",
    "ValidationError",
]
_RECORD_RETRY = RetryPolicy(
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=0,  # unlimited: the ledger must catch up once the database is back
    non_retryable_error_types=[*_BUG_ERRORS, "IllegalTransitionError", "UnknownIncidentError"],
)
_COLLECT_RETRY = RetryPolicy(maximum_attempts=3, non_retryable_error_types=_BUG_ERRORS)
_REASONING_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_attempts=3,
    non_retryable_error_types=[
        *_BUG_ERRORS,
        "AuthenticationError",
        "BadRequestError",
        "BlobNotFoundError",
        "CacheMissError",
        "NotFoundError",
        "PermissionDeniedError",
        "SnapshotIntegrityError",
    ],
)
_POLICY_RETRY = RetryPolicy(
    maximum_attempts=5, non_retryable_error_types=[*_BUG_ERRORS, "PolicyReplyError"]
)

_RECORD_TIMEOUT = timedelta(seconds=30)
_COLLECT_TIMEOUT = timedelta(minutes=2)
_REASONING_TIMEOUT = timedelta(minutes=20)
_HEARTBEAT = timedelta(seconds=30)
_POLICY_TIMEOUT = timedelta(seconds=15)


@workflow.defn(name=WORKFLOW_NAME)
class IncidentTriageWorkflow:
    @workflow.init
    def __init__(self, request: WorkflowInput) -> None:
        # Initialised here, not in run(): signal_with_start delivers the signal before run().
        self._alert_ids = {request.first_alert.alert_id}
        self._status = IncidentStatus.COALESCING
        self._proposal_id: str | None = None
        self._expires_at: AwareDatetime | None = None
        self._accepting = False
        self._decision: tuple[ApprovalStatus, Decision] | None = None

    @workflow.signal(name=SIGNAL_ADD_ALERT)
    def add_alert(self, alert: AlertEvent) -> None:
        self._alert_ids.add(alert.alert_id)

    @workflow.signal(name=SIGNAL_APPROVE)
    def approve(self, decision: Decision) -> None:
        self._decide(ApprovalStatus.APPROVED, decision)

    @workflow.signal(name=SIGNAL_REJECT)
    def reject(self, decision: Decision) -> None:
        self._decide(ApprovalStatus.REJECTED, decision)

    def _decide(self, verdict: ApprovalStatus, decision: Decision) -> None:
        """Anything early, late, stale or second is dropped. It is never held for later."""
        if (
            not self._accepting
            or self._decision is not None
            or decision.proposal_id != self._proposal_id
            or self._expires_at is None
            or workflow.now() >= self._expires_at
        ):
            workflow.logger.warning(
                "ignored %s signal from %s", verdict.value, decision.approver_id
            )
            return
        self._decision = (verdict, decision)

    @workflow.query(name=QUERY_STATE)
    def get_state(self) -> WorkflowState:
        return WorkflowState(
            status=self._status,
            alert_count=len(self._alert_ids),
            proposal_id=self._proposal_id,
            expires_at=self._expires_at,
        )

    @workflow.run
    async def run(self, request: WorkflowInput) -> WorkflowState:
        try:
            await self._triage(request)
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            # Fail closed: whatever broke, a human takes over and nothing stays approvable.
            self._accepting = False
            await self._record(
                request,
                IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
                {
                    "reason": "activity_failed",
                    "activity": error.activity_type,
                    "error": str(error.cause)[:500],
                },
            )
        return self.get_state()

    async def _record(
        self,
        request: WorkflowInput,
        status: IncidentStatus,
        detail: dict[str, JsonValue] | None = None,
    ) -> None:
        await workflow.execute_activity(
            RECORD_STATUS,
            StatusRecord(incident_id=request.incident_id, status=status, detail=detail or {}),
            start_to_close_timeout=_RECORD_TIMEOUT,
            retry_policy=_RECORD_RETRY,
        )
        self._status = status

    async def _record_proposal(self, record: ProposalRecord) -> None:
        await workflow.execute_activity(
            RECORD_PROPOSAL,
            record,
            start_to_close_timeout=_RECORD_TIMEOUT,
            retry_policy=_RECORD_RETRY,
        )

    async def _triage(self, request: WorkflowInput) -> None:
        if request.coalesce_seconds:
            await workflow.sleep(timedelta(seconds=request.coalesce_seconds))
        result = await self._investigate(request)
        if result.status is IncidentStatus.POLICY_CHECK and result.proposal is not None:
            await self._propose(request, result.proposal)
        elif result.status is IncidentStatus.CLOSED_NO_ACTION:
            await self._record(request, result.status, {"reason": result.reason})
        else:
            # Includes any verdict this workflow does not understand.
            await self._record(
                request, IncidentStatus.NEEDS_HUMAN_INVESTIGATION, {"reason": result.reason}
            )

    async def _investigate(self, request: WorkflowInput) -> InvestigationResult:
        await self._record(request, IncidentStatus.COLLECTING_EVIDENCE)
        manifest: tuple[SnapshotRef, ...] = await workflow.execute_activity(
            COLLECT_EVIDENCE,
            CollectInput(incident_id=request.incident_id, alert=request.first_alert),
            result_type=tuple[SnapshotRef, ...],
            start_to_close_timeout=_COLLECT_TIMEOUT,
            heartbeat_timeout=_HEARTBEAT,
            retry_policy=_COLLECT_RETRY,
        )
        await self._record(request, IncidentStatus.INVESTIGATING)
        result: InvestigationResult = await workflow.execute_activity(
            RUN_REASONING,
            ReasoningInput(
                incident_id=request.incident_id, alert=request.first_alert, manifest=manifest
            ),
            result_type=InvestigationResult,
            start_to_close_timeout=_REASONING_TIMEOUT,
            heartbeat_timeout=_HEARTBEAT,
            retry_policy=_REASONING_RETRY,
        )
        await workflow.execute_activity(
            RECORD_INVESTIGATION,
            InvestigationRecord(incident_id=request.incident_id, result=result),
            start_to_close_timeout=_RECORD_TIMEOUT,
            retry_policy=_RECORD_RETRY,
        )
        return result

    async def _propose(self, request: WorkflowInput, draft: ProposalDraft) -> None:
        await self._record(request, IncidentStatus.POLICY_CHECK)
        policy: PolicyDecision = await workflow.execute_activity(
            EVALUATE_POLICY,
            PolicyInput(draft=draft),
            result_type=PolicyDecision,
            start_to_close_timeout=_POLICY_TIMEOUT,
            retry_policy=_POLICY_RETRY,
        )
        self._proposal_id = str(workflow.uuid4())
        expires_at = workflow.now() + timedelta(seconds=request.approval_ttl_seconds)
        record = ProposalRecord(
            incident_id=request.incident_id,
            proposal_id=self._proposal_id,
            draft=draft,
            opa_decision=policy,
            # A blocked proposal stays PENDING: no human ever decided on it.
            approval_status=ApprovalStatus.PENDING.value,
            expires_at=expires_at,
        )
        await self._record_proposal(record)
        if not policy.allowed:
            await self._record(
                request,
                IncidentStatus.POLICY_BLOCKED,
                {"violations": list(policy.violations)},
            )
            return

        # Open before publishing the status, so a quick decision is not lost.
        self._expires_at = expires_at
        self._status = IncidentStatus.AWAITING_APPROVAL
        self._accepting = True
        await self._record(request, IncidentStatus.AWAITING_APPROVAL)
        remaining = expires_at - workflow.now()
        if self._decision is None and remaining > timedelta(0):
            with contextlib.suppress(TimeoutError):  # silence: handled as EXPIRED below
                await workflow.wait_condition(lambda: self._decision is not None, timeout=remaining)
        self._accepting = False

        if self._decision is None:
            verdict, approver, rationale = ApprovalStatus.EXPIRED, None, ""
        else:
            verdict, decision = self._decision
            approver, rationale = decision.approver_id, decision.rationale
        await self._record_proposal(
            record.model_copy(
                update={
                    "approval_status": verdict.value,
                    "approver_id": approver,
                    "rationale": rationale,
                }
            )
        )
        await self._record(
            request,
            IncidentStatus(verdict.value),
            {"proposal_id": record.proposal_id, "approver_id": approver},
        )
