import filecmp
from pathlib import Path

import pytest

from app.safety.approval_token import ApprovalError, sign_approval, verify_approval

ARGS = {"vm_name": "web-01", "vm_id": "vm-42"}


def _token(**overrides):
    kwargs = dict(action_id="a1", tool="power_on_vm", args=ARGS, session_id="s1", approver="ops", now=1000.0)
    kwargs.update(overrides)
    return sign_approval(**kwargs)


def test_valid_token_round_trips():
    payload = verify_approval(_token(), tool="power_on_vm", args=dict(ARGS), now=1001.0)
    assert payload["action_id"] == "a1" and payload["approver"] == "ops"


def test_arg_order_does_not_matter():
    verify_approval(_token(), tool="power_on_vm", args={"vm_id": "vm-42", "vm_name": "web-01"}, now=1001.0)


@pytest.mark.parametrize("tool, args, now, message", [
    ("power_off_vm", ARGS, 1001.0, "different action"),
    ("power_on_vm", {"vm_name": "db-01", "vm_id": "vm-7"}, 1001.0, "different arguments"),
    ("power_on_vm", ARGS, 1000.0 + 601, "expired"),
])
def test_token_is_bound_to_action_args_and_time(tool, args, now, message):
    with pytest.raises(ApprovalError, match=message):
        verify_approval(_token(), tool=tool, args=args, now=now)


def test_tampered_payload_is_rejected():
    body, sig = _token().split(".")
    other_body, _ = _token(tool="power_off_vm").split(".")
    with pytest.raises(ApprovalError, match="signature"):
        verify_approval(f"{other_body}.{sig}", tool="power_off_vm", args=ARGS, now=1001.0)


@pytest.mark.parametrize("token", [None, "", "not-a-token"])
def test_missing_token_is_rejected(token):
    with pytest.raises(ApprovalError):
        verify_approval(token, tool="power_on_vm", args=ARGS)


def test_short_key_is_refused(monkeypatch):
    monkeypatch.setenv("APPROVAL_SIGNING_KEY", "short")
    with pytest.raises(ApprovalError, match="APPROVAL_SIGNING_KEY"):
        _token()


def test_copies_in_mcp_and_backend_are_identical():
    apps = Path(__file__).resolve().parents[2]
    source = apps / "engine/app/safety/approval_token.py"
    for copy in (apps / "mcp/app/safety/approval_token.py", apps / "backend/app/safety/approval_token.py"):
        assert filecmp.cmp(source, copy, shallow=False), f"{copy} has drifted from {source}"
