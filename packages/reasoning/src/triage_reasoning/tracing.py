"""Model-call spans for Phoenix, using OpenInference attribute names. Off unless configured."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache

from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Tracer

from triage_reasoning.llm import ModelRequest, ModelResponse


@lru_cache(maxsize=1)
def _provider() -> TracerProvider:
    provider = TracerProvider()
    if endpoint := os.environ.get("TRIAGE_PHOENIX_ENDPOINT"):
        key = os.environ.get("TRIAGE_PHOENIX_API_KEY")
        headers = (("authorization", f"Bearer {key}"),) if key else None
        exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True, headers=headers)
        provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def _tracer() -> Tracer:
    return _provider().get_tracer("triage.reasoning")


def flush() -> None:
    _provider().force_flush()


@contextmanager
def llm_span(request: ModelRequest, agent: str) -> Iterator[Callable[[ModelResponse], None]]:
    with _tracer().start_as_current_span(f"{agent}:{request.schema_name}") as span:
        span.set_attributes(
            {
                "openinference.span.kind": "LLM",
                "agent.name": agent,
                "llm.model_name": request.model,
                "input.value": request.user,
            }
        )

        def record(response: ModelResponse) -> None:
            span.set_attributes(
                {
                    "output.value": response.content,
                    "llm.token_count.prompt": response.input_tokens,
                    "llm.token_count.completion": response.output_tokens,
                    "llm.token_count.total": response.input_tokens + response.output_tokens,
                }
            )

        yield record
