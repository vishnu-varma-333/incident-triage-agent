"""The only Temporal calls the API makes, behind a protocol so tests can use a fake."""

import asyncio
import logging
from datetime import timedelta
from typing import Protocol

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from triage_control.contracts import (
    SIGNAL_ADD_ALERT,
    TASK_QUEUE,
    WORKFLOW_NAME,
    Decision,
    WorkflowInput,
)
from triage_domain import AlertEvent

logger = logging.getLogger(__name__)


class TemporalUnavailableError(RuntimeError):
    """Temporal could not be reached or did not accept the call. Safe to retry."""


class WorkflowClosedError(RuntimeError):
    """The workflow with this ID has already finished (or, for a signal, does not exist)."""


class TemporalGateway(Protocol):
    async def signal_with_start_alert(
        self, workflow_id: str, workflow_input: WorkflowInput, alert: AlertEvent
    ) -> None:
        """Signal the running workflow, or start it. Never restarts a closed one."""
        ...

    async def signal_decision(self, workflow_id: str, signal: str, decision: Decision) -> None: ...


class TemporalClientGateway:
    """Connects on first use, so the API starts (and answers 503) while Temporal is down."""

    def __init__(self, address: str, *, task_queue: str = TASK_QUEUE, timeout: float = 5.0) -> None:
        self._address = address
        self._task_queue = task_queue
        self._timeout = timeout
        self._client: Client | None = None
        self._lock = asyncio.Lock()

    async def _connected(self) -> Client:
        async with self._lock:
            if self._client is None:
                self._client = await asyncio.wait_for(
                    Client.connect(self._address, data_converter=pydantic_data_converter),
                    self._timeout,
                )
            return self._client

    async def signal_with_start_alert(
        self, workflow_id: str, workflow_input: WorkflowInput, alert: AlertEvent
    ) -> None:
        try:
            client = await self._connected()
            await client.start_workflow(
                WORKFLOW_NAME,
                workflow_input,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                start_signal=SIGNAL_ADD_ALERT,
                start_signal_args=[alert],
                rpc_timeout=timedelta(seconds=self._timeout),
            )
        except WorkflowAlreadyStartedError as error:
            raise WorkflowClosedError(workflow_id) from error
        except Exception as error:
            logger.warning("signal_with_start failed for %s", workflow_id, exc_info=True)
            raise TemporalUnavailableError(workflow_id) from error

    async def signal_decision(self, workflow_id: str, signal: str, decision: Decision) -> None:
        try:
            client = await self._connected()
            await client.get_workflow_handle(workflow_id).signal(
                signal, decision, rpc_timeout=timedelta(seconds=self._timeout)
            )
        except RPCError as error:
            if error.status == RPCStatusCode.NOT_FOUND:
                raise WorkflowClosedError(workflow_id) from error
            logger.warning("%s failed for %s", signal, workflow_id, exc_info=True)
            raise TemporalUnavailableError(workflow_id) from error
        except Exception as error:
            logger.warning("%s failed for %s", signal, workflow_id, exc_info=True)
            raise TemporalUnavailableError(workflow_id) from error
