import pytest
from fastapi.testclient import TestClient

import server
from app.safety.approval_token import sign_approval
from app.tools.registry import get_tool

ARGS = {"vm_name": "web-01", "vm_id": "vm-42"}


@pytest.fixture
def forwarded(monkeypatch):
    calls = []

    async def fake_dispatch(tool, args, token):
        calls.append((tool, args, token))
        return {"status": "success", "tool": tool, "summary": "web-01 is now powered on."}

    monkeypatch.setattr(server, "_dispatch_action", fake_dispatch)
    return calls


@pytest.fixture
def client():
    return TestClient(server.app)


def _token(**kw):
    base = dict(action_id="a1", tool="power_on_vm", args=ARGS, session_id="s1", approver="ops")
    base.update(kw)
    return sign_approval(**base)


def test_write_tool_without_token_is_refused(client, forwarded):
    resp = client.post("/execute", json={"tool": "power_on_vm", "arguments": ARGS})
    assert resp.status_code == 403 and "Approval required" in resp.json()["detail"]
    assert forwarded == []


def test_write_tool_with_token_for_other_args_is_refused(client, forwarded):
    resp = client.post("/execute", json={
        "tool": "power_on_vm", "arguments": {"vm_name": "db-01", "vm_id": "vm-7"}, "approval_token": _token()})
    assert resp.status_code == 403
    assert forwarded == []


def test_write_tool_with_valid_token_is_forwarded(client, forwarded):
    token = _token()
    resp = client.post("/execute", json={"tool": "power_on_vm", "arguments": ARGS, "approval_token": token})
    assert resp.status_code == 200
    assert forwarded == [("power_on_vm", ARGS, token)]


def test_destructive_tools_stay_disabled(client, forwarded):
    for name in ("delete_vm", "revert_to_snapshot", "migrate_vm", "enter_maintenance_mode"):
        resp = client.post("/execute", json={"tool": name, "arguments": ARGS, "approval_token": _token(tool=name)})
        assert resp.status_code == 403, name
    assert forwarded == []


def test_only_the_four_actions_are_enabled_write_tools():
    from app.tools.registry import TOOLS
    enabled_writes = sorted(t.name for t in TOOLS if t.requires_approval and t.enabled and t.implemented)
    assert enabled_writes == ["create_snapshot", "power_off_vm", "power_on_vm", "reboot_guest"]
    assert get_tool("power_on_vm").phase == "2.0"
