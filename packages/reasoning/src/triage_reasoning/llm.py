"""Model access: one narrow interface, a LiteLLM implementation and a response cache."""

import logging
import os
from typing import Any, Protocol

from pydantic import JsonValue
from triage_domain.base import DomainModel
from triage_snapshots import BlobNotFoundError, BlobStore, canonical_json, sha256_hex

# USD per million tokens: (input, cached input, output). Source: OpenAI pricing page, 2026-12-30.
PRICES: dict[str, tuple[float, float, float]] = {
    "openai/gpt-6-luna": (0.10, 0.01, 0.50),
    "openai/gpt-6.1-terra": (1.00, 0.05, 5.00),
    "openai/gpt-6.2-sol": (2.00, 0.10, 10.00),
}


class ModelRequest(DomainModel):
    model: str
    system: str
    user: str
    schema_name: str
    json_schema: dict[str, JsonValue]
    reasoning_effort: str
    max_output_tokens: int

    def key(self) -> str:
        return sha256_hex(canonical_json(self.model_dump(mode="json")))


class ModelResponse(DomainModel):
    content: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int

    def cost_usd(self, model: str) -> float | None:
        """None when the price is unknown: never report a made-up cost."""
        if model not in PRICES:
            return None
        fresh, cached, out = PRICES[model]
        uncached = self.input_tokens - self.cached_input_tokens
        total = uncached * fresh + self.cached_input_tokens * cached + self.output_tokens * out
        return total / 1_000_000


class ModelClient(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResponse: ...


class CacheMissError(LookupError):
    """Replay mode was asked something the original run never asked."""


class LiteLLMClient:
    """Provider-agnostic call with a strict JSON schema. No sampling parameters are sent."""

    def __init__(
        self, api_base: str | None = None, api_key: str | None = None, retries: int = 0
    ) -> None:
        """retries stays 0 under Temporal, which owns them; scripts run without it."""
        self.retries = retries
        self.api_base = api_base
        self.api_key = api_key

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.model not in PRICES:
            # Without a price the cost ceiling cannot be enforced, so do not spend anything.
            raise ValueError(f"no price for {request.model!r}: add it to PRICES before using it")
        # Use the bundled price map: importing must not make a network request.
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        import litellm  # slow to import, and most tests never need it

        logging.getLogger("LiteLLM").setLevel(logging.WARNING)

        response: Any = await litellm.acompletion(
            model=request.model,
            messages=[
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema_name,
                    "strict": True,
                    "schema": request.json_schema,
                },
            },
            reasoning_effort=request.reasoning_effort,
            max_completion_tokens=request.max_output_tokens,
            allowed_openai_params=["reasoning_effort"],
            api_base=self.api_base,
            api_key=self.api_key,
            timeout=90,
            num_retries=self.retries,
        )
        usage = response.usage
        details = getattr(usage, "prompt_tokens_details", None)
        return ModelResponse(
            content=response.choices[0].message.content or "",
            input_tokens=usage.prompt_tokens,
            cached_input_tokens=getattr(details, "cached_tokens", 0) or 0,
            output_tokens=usage.completion_tokens,
        )


class CachingClient:
    """Stores each response under the hash of its request.

    A retried activity re-uses answers it already paid for, and a past run replays offline
    (inner=None) with no API key.
    """

    def __init__(self, blobs: BlobStore, inner: ModelClient | None) -> None:
        self.blobs = blobs
        self.inner = inner
        self.hits = 0
        self.misses = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        key = f"llm/{request.key()}.json"
        try:
            stored = self.blobs.get(key)
        except BlobNotFoundError:
            if self.inner is None:
                raise CacheMissError(request.key()) from None
        else:
            self.hits += 1
            return ModelResponse.model_validate_json(stored)
        self.misses += 1
        response = await self.inner.complete(request)
        self.blobs.put_if_absent(key, response.model_dump_json().encode())
        return response
