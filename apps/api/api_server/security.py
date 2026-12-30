"""Webhook signatures and approver tokens. Pure functions, shared with scripts/send_alert.py."""

import hashlib
import hmac
from collections.abc import Mapping

TIMESTAMP_HEADER = "X-Triage-Timestamp"
SIGNATURE_HEADER = "X-Triage-Signature"
REPLAY_WINDOW_SECONDS = 300


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """Hex HMAC-SHA256 over "<timestamp>.<raw body>"."""
    message = timestamp.encode() + b"." + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def fresh(timestamp: str, now: float, window: int = REPLAY_WINDOW_SECONDS) -> bool:
    """True for plain unix seconds within the window on either side of now."""
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12):
        return False
    return abs(now - int(timestamp)) <= window


def signature_matches(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    # Compared as bytes: compare_digest raises on non-ASCII text.
    return hmac.compare_digest(sign(secret, timestamp, body).encode(), signature.encode())


def approver_for(token: str, approvers: Mapping[str, str]) -> str | None:
    """Name owning the token. approvers maps name to token. Every entry is compared."""
    found = None
    for name, expected in approvers.items():
        if hmac.compare_digest(expected.encode(), token.encode()):
            found = name
    return found
