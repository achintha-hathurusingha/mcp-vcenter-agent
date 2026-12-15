import fakeredis.aioredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import actions
from app.safety.approval_token import sign_approval
from app.services.vcenter_actions_service import ActionError

ARGS = {"vm_name": "web-01", "vm_id": "vm-42"}


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def fake_run(tool, args, action_id=""):
        calls.append((tool, args, action_id))
        return {"ok": True, "tool": tool, "vm_name": args["vm_name"], "summary": "web-01 is now powered on."}

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(actions, "_redis", lambda: redis)
    monkeypatch.setattr(actions, "run_action", fake_run)
    monkeypatch.setattr(actions, "clear_cache", lambda pattern: _noop())
    monkeypatch.setenv("ENABLE_WRITE_ACTIONS", "true")
    return calls


async def _noop():
    return None


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(actions.router)
    with TestClient(app) as c:  # one event loop for all requests, so the fake Redis keeps state
        yield c


def _token(**kw):
    base = dict(action_id="a1", tool="power_on_vm", args=ARGS, session_id="s1", approver="ops")
    base.update(kw)
    return sign_approval(**base)


def _post(client, tool="power_on_vm", args=ARGS, token=None):
    return client.post("/api/v1/actions/execute", json={"tool": tool, "arguments": args, "approval_token": token})


def test_approved_action_runs_once(client, ran):
    token = _token()
    first = _post(client, token=token)
    assert first.status_code == 200 and first.json()["approved_by"] == "ops"
    second = _post(client, token=token)
    assert second.status_code == 409 and second.json()["error_code"] == "APPROVAL_ALREADY_USED"
    assert len(ran) == 1


def test_missing_token_is_refused(client, ran):
    resp = _post(client, token=None)
    assert resp.status_code == 403 and resp.json()["error_code"] == "APPROVAL_INVALID"
    assert ran == []


def test_token_for_another_vm_is_refused(client, ran):
    resp = _post(client, args={"vm_name": "db-01", "vm_id": "vm-7"}, token=_token())
    assert resp.status_code == 403
    assert ran == []


def test_token_for_another_action_is_refused(client, ran):
    resp = _post(client, tool="power_off_vm", args={**ARGS, "mode": "hard"}, token=_token())
    assert resp.status_code == 403
    assert ran == []


def test_unsupported_tool_is_refused_even_with_token(client, ran):
    resp = _post(client, tool="delete_vm", token=_token(tool="delete_vm"))
    assert resp.status_code == 403 and resp.json()["error_code"] == "UNSUPPORTED_ACTION"
    assert ran == []


def test_flag_off_refuses(client, ran, monkeypatch):
    monkeypatch.setenv("ENABLE_WRITE_ACTIONS", "false")
    resp = _post(client, token=_token())
    assert resp.status_code == 403 and resp.json()["error_code"] == "WRITE_ACTIONS_DISABLED"
    assert ran == []


def test_redis_down_fails_closed(client, ran, monkeypatch):
    def broken():
        raise ConnectionError("redis down")
    monkeypatch.setattr(actions, "_redis", broken)
    resp = _post(client, token=_token())
    assert resp.status_code == 503
    assert ran == []


def test_vcenter_refusal_is_reported(client, ran, monkeypatch):
    def failing(tool, args, action_id=""):
        raise ActionError("TOOLS_NOT_RUNNING", "VMware Tools is not running on web-01.")
    monkeypatch.setattr(actions, "run_action", failing)
    resp = _post(client, token=_token())
    assert resp.status_code == 409 and resp.json()["error_code"] == "TOOLS_NOT_RUNNING"
