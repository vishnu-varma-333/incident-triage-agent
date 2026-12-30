"""What actually goes over the wire, checked against a local stand-in for the API."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from triage_reasoning.llm import LiteLLMClient, ModelRequest
from triage_reasoning.schemas import Assessment, Conclusion

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def api() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "gpt-6-luna",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "{}"},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 50,
                        "completion_tokens": 7,
                        "total_tokens": 57,
                        "prompt_tokens_details": {"cached_tokens": 20},
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1", seen
    server.shutdown()


async def test_request_shape_and_usage(api: tuple[str, list[dict[str, Any]]]) -> None:
    base, seen = api
    request = ModelRequest(
        model="openai/gpt-6-luna",
        system="s",
        user="u",
        schema_name="Assessment",
        json_schema=Assessment.model_json_schema(),
        reasoning_effort="medium",
        max_output_tokens=100,
    )
    response = await LiteLLMClient(api_base=base, api_key="test-key").complete(request)
    (sent,) = seen
    assert sent["model"] == "gpt-6-luna"
    assert sent["reasoning_effort"] == "medium" and sent["max_completion_tokens"] == 100
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert "temperature" not in sent
    assert (response.input_tokens, response.cached_input_tokens, response.output_tokens) == (
        50,
        20,
        7,
    )


def objects(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from objects(value)


@pytest.mark.parametrize("schema", [Assessment, Conclusion])
def test_schemas_satisfy_strict_mode_rules(schema: type[Assessment] | type[Conclusion]) -> None:
    """Strict structured output: closed objects, every property required, no defaults."""
    found = list(objects(schema.model_json_schema()))
    assert found
    for node in found:
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])
    assert '"default"' not in json.dumps(schema.model_json_schema())
