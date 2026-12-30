"""Canonical JSON: equal values must give equal bytes, or content addressing is meaningless."""

import hashlib
import json

from pydantic import JsonValue


def canonical_json(value: JsonValue) -> bytes:
    """Sorted keys, no whitespace, UTF-8. NaN/Infinity and non-JSON types are rejected."""
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return text.encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
