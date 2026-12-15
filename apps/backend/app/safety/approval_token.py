"""Signed approval tokens for human-approved vCenter actions.

The agent engine mints a token only after a person approves a proposed action.
The MCP server and the backend verify it before anything touches vCenter, so a
write action cannot run without an approval, and an approval cannot be reused
for a different VM, a different action, or after it expires.

This file is copied verbatim into apps/engine, apps/mcp and apps/backend
(each is built as its own image). tests/test_approval_token.py checks that the
copies stay identical.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

DEFAULT_TTL_SECONDS = 600


class ApprovalError(Exception):
    """Raised when an approval token is missing, invalid, expired or mismatched."""


def _key() -> bytes:
    key = os.getenv("APPROVAL_SIGNING_KEY", "")
    if len(key) < 32:
        raise ApprovalError("APPROVAL_SIGNING_KEY is not set (need at least 32 characters)")
    return key.encode()


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_approval(
    *,
    action_id: str,
    tool: str,
    args: dict,
    session_id: str,
    approver: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: float | None = None,
) -> str:
    issued = int(now if now is not None else time.time())
    payload = {
        "action_id": action_id,
        "tool": tool,
        "args": args,
        "session_id": session_id,
        "approver": approver,
        "iat": issued,
        "exp": issued + ttl_seconds,
    }
    body = _canonical(payload)
    sig = hmac.new(_key(), body, hashlib.sha256).digest()
    return f"{_b64(body)}.{_b64(sig)}"


def verify_approval(token: str | None, *, tool: str, args: dict, now: float | None = None) -> dict:
    """Return the token payload if it is valid for exactly this tool and these args."""
    if not token or "." not in token:
        raise ApprovalError("approval token is missing")
    body_b64, sig_b64 = token.split(".", 1)
    try:
        body = _unb64(body_b64)
        sig = _unb64(sig_b64)
    except Exception as exc:  # noqa: BLE001
        raise ApprovalError("approval token is malformed") from exc

    expected = hmac.new(_key(), body, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise ApprovalError("approval token signature is invalid")

    payload = json.loads(body)
    current = now if now is not None else time.time()
    if current > payload.get("exp", 0):
        raise ApprovalError("approval has expired")
    if payload.get("tool") != tool:
        raise ApprovalError("approval was granted for a different action")
    if _canonical(payload.get("args", {})) != _canonical(args):
        raise ApprovalError("approval was granted for different arguments")
    return payload
