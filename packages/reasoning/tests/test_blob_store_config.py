from typing import Any
from unittest.mock import MagicMock

import pytest
from triage_reasoning import run


def _build(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], MagicMock]:
    client = MagicMock()
    factory = MagicMock(return_value=client)
    monkeypatch.setattr("triage_reasoning.run.boto3.client", factory)
    run.blob_store()
    return dict(factory.call_args.kwargs), client


def test_defaults_to_local_seaweedfs(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TRIAGE_S3_ENDPOINT", "TRIAGE_S3_ACCESS_KEY", "TRIAGE_S3_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    kwargs, client = _build(monkeypatch)
    assert kwargs["endpoint_url"] == "http://localhost:8333"
    assert kwargs["region_name"] == "us-east-1"
    client.create_bucket.assert_called_once()


def test_empty_values_use_the_runtime_role_and_never_create_a_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("TRIAGE_S3_ENDPOINT", "TRIAGE_S3_ACCESS_KEY", "TRIAGE_S3_SECRET_KEY"):
        monkeypatch.setenv(name, "")
    kwargs, client = _build(monkeypatch)
    assert kwargs["endpoint_url"] is None
    assert kwargs["aws_access_key_id"] is None
    assert kwargs["aws_secret_access_key"] is None
    assert kwargs["region_name"] is None
    client.create_bucket.assert_not_called()
