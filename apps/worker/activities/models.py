"""Which model the reasoning activity talks to.

live    (default) the real provider, behind the response cache
replay  cached responses only: free, offline, fails on anything never asked before
stub    a scripted non-model that always answers "inconclusive", for wiring checks
"""

import json

from triage_reasoning.llm import (
    CachingClient,
    LiteLLMClient,
    ModelClient,
    ModelRequest,
    ModelResponse,
)
from triage_snapshots import BlobStore

STUB_MODEL_NAME = "scripted/inconclusive-stub"
STUB_NOTICE = "SCRIPTED OFFLINE STUB: no model was consulted and nothing was diagnosed."

_EMPTY_ANSWERS: dict[str, dict[str, object]] = {
    "SpecialistReport": {
        "findings": [],
        "hypotheses": [],
        "queries": [],
        "ready_to_conclude": True,
    },
    "Assessment": {
        "hypotheses": [],
        "contradiction_check": STUB_NOTICE,
        "queries": [],
        "ready_to_conclude": True,
    },
    "Conclusion": {
        "outcome": "inconclusive",
        "root_cause_service": None,
        "culprit_sha": None,
        "culprit_flag": None,
        "summary": STUB_NOTICE,
        "observed_facts": [],
        "ruled_out": [],
        "gaps": [STUB_NOTICE],
        "proposed_action": "none",
        "rollback_plan": None,
        "confidence": 0.0,
    },
}


class InconclusiveStubModel:
    """Not a model. It can only send an incident to a human."""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            content=json.dumps(_EMPTY_ANSWERS[request.schema_name]),
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
        )


def build_model(mode: str, blobs: BlobStore) -> ModelClient:
    if mode == "live":
        return CachingClient(blobs, LiteLLMClient())
    if mode == "replay":
        return CachingClient(blobs, None)
    if mode == "stub":
        return InconclusiveStubModel()  # never cached: the cache holds real answers only
    raise ValueError(f"TRIAGE_MODEL_MODE must be live, replay or stub, not {mode!r}")
