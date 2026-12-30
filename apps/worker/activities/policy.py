"""The OPA gate. Only an explicit, well-formed verdict counts; everything else is an error."""

import httpx
from temporalio import activity
from triage_control.contracts import EVALUATE_POLICY, PolicyInput
from triage_domain import PolicyDecision

DECISION_PATH = "/v1/data/triage/remediation/decision"


class PolicyReplyError(RuntimeError):
    """OPA answered, but not with a verdict. Never read as an allow."""


class PolicyActivities:
    def __init__(self, opa_url: str, http: httpx.AsyncClient) -> None:
        self.url = opa_url.rstrip("/") + DECISION_PATH
        self.http = http

    @activity.defn(name=EVALUATE_POLICY)
    async def evaluate_opa_policy(self, request: PolicyInput) -> PolicyDecision:
        response = await self.http.post(
            self.url, json={"input": request.draft.model_dump(mode="json")}, timeout=5.0
        )
        response.raise_for_status()
        try:
            result = response.json()["result"]
            # Checked by hand: lax parsing would read "yes" as True and default the violations.
            if not isinstance(result["allowed"], bool) or not isinstance(
                result["violations"], list
            ):
                raise PolicyReplyError(f"malformed OPA decision: {result!r}")
            return PolicyDecision.model_validate(result)
        except (KeyError, TypeError, ValueError) as error:
            # A missing result means the policy is not loaded.
            raise PolicyReplyError(f"unusable OPA reply: {response.text[:300]}") from error
