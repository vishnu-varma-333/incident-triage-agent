"""In-memory stand-in for Temporal with the same ID rules, used by tests that need no server."""

from triage_control.contracts import Decision, WorkflowInput
from triage_domain import AlertEvent

from api_server.gateway import TemporalUnavailableError, WorkflowClosedError


class InMemoryTemporalGateway:
    def __init__(self) -> None:
        self.available = True
        self.started: dict[str, WorkflowInput] = {}
        self.closed: set[str] = set()
        self.alerts: dict[str, list[AlertEvent]] = {}
        self.decisions: list[tuple[str, str, Decision]] = []

    async def signal_with_start_alert(
        self, workflow_id: str, workflow_input: WorkflowInput, alert: AlertEvent
    ) -> None:
        if not self.available:
            raise TemporalUnavailableError(workflow_id)
        if workflow_id in self.closed:
            raise WorkflowClosedError(workflow_id)
        self.started.setdefault(workflow_id, workflow_input)
        self.alerts.setdefault(workflow_id, []).append(alert)

    async def signal_decision(self, workflow_id: str, signal: str, decision: Decision) -> None:
        if not self.available:
            raise TemporalUnavailableError(workflow_id)
        if workflow_id not in self.started or workflow_id in self.closed:
            raise WorkflowClosedError(workflow_id)
        self.decisions.append((workflow_id, signal, decision))
