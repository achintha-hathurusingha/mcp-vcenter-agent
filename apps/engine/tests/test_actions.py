import pytest

from app.graph.actions import build_proposal, format_action_answer, normalize_action_args


@pytest.mark.parametrize("tool, raw, expected", [
    ("power_on_vm", {"vm_name": " web-01 "}, {"vm_name": "web-01"}),
    ("power_off_vm", {"vm_name": "web-01"}, {"vm_name": "web-01", "mode": "guest"}),
    ("power_off_vm", {"vm_name": "web-01", "mode": "HARD"}, {"vm_name": "web-01", "mode": "hard"}),
    ("reboot_guest", {"vm_name": "web-01", "extra": "dropped"}, {"vm_name": "web-01"}),
    ("create_snapshot", {"vm_name": "web-01", "snapshot_name": "pre-patch"},
     {"vm_name": "web-01", "snapshot_name": "pre-patch"}),
])
def test_normalizes_tool_args(tool, raw, expected):
    args, reason = normalize_action_args(tool, raw)
    assert reason is None
    assert args == expected


def test_snapshot_gets_a_default_name():
    args, _ = normalize_action_args("create_snapshot", {"vm_name": "web-01"})
    assert args["snapshot_name"].startswith("agent-")


@pytest.mark.parametrize("tool, raw", [
    ("delete_vm", {"vm_name": "web-01"}),
    ("power_on_vm", {}),
    ("power_on_vm", {"vm_name": "   "}),
    ("power_off_vm", {"vm_name": "web-01", "mode": "nuke"}),
    ("create_snapshot", {"vm_name": "web-01", "snapshot_name": "bad name; rm -rf"}),
])
def test_rejects_bad_tool_args(tool, raw):
    args, reason = normalize_action_args(tool, raw)
    assert args is None and reason


def _lookup(**vm):
    base = {"id": "vm-42", "name": "web-01", "power_state": "poweredOff", "host": "esxi-01", "tools_status": "toolsOk"}
    base.update(vm)
    return {"status": "success", "data": {"vms": [base]}}


def test_proposal_pins_exact_vm():
    proposal, reason = build_proposal(
        action={"tool": "power_on_vm", "args": {"vm_name": "WEB-01"}},
        vm_lookup=_lookup(), session_id="s1", now=1000.0,
    )
    assert reason is None
    assert proposal["args"] == {"vm_name": "web-01", "vm_id": "vm-42"}
    assert proposal["expires_at"] == 1600.0
    assert proposal["target"]["power_state"] == "poweredOff"


def test_partial_name_match_is_refused():
    proposal, reason = build_proposal(
        action={"tool": "power_on_vm", "args": {"vm_name": "web"}},
        vm_lookup=_lookup(), session_id="s1",
    )
    assert proposal is None
    assert "exactly" in reason


@pytest.mark.parametrize("tool, args, vm, phrase", [
    ("power_on_vm", {"vm_name": "web-01"}, {"power_state": "poweredOn"}, "already powered on"),
    ("power_off_vm", {"vm_name": "web-01", "mode": "guest"}, {"power_state": "poweredOff"}, "already powered off"),
    ("reboot_guest", {"vm_name": "web-01"}, {"power_state": "poweredOn", "tools_status": "toolsNotRunning"}, "VMware Tools"),
    ("power_off_vm", {"vm_name": "web-01", "mode": "guest"}, {"power_state": "poweredOn", "tools_status": "toolsNotInstalled"}, "forced power off"),
])
def test_preconditions(tool, args, vm, phrase):
    proposal, reason = build_proposal(action={"tool": tool, "args": args}, vm_lookup=_lookup(**vm), session_id="s1")
    assert proposal is None
    assert phrase in reason


def test_hard_power_off_does_not_need_tools():
    proposal, reason = build_proposal(
        action={"tool": "power_off_vm", "args": {"vm_name": "web-01", "mode": "hard"}},
        vm_lookup=_lookup(power_state="poweredOn", tools_status="toolsNotRunning"), session_id="s1",
    )
    assert reason is None
    assert "pulling the plug" in proposal["impact"]


def test_vm_not_found():
    proposal, reason = build_proposal(
        action={"tool": "power_on_vm", "args": {"vm_name": "ghost"}},
        vm_lookup={"status": "error", "summary": "No VM named 'ghost' was found."}, session_id="s1",
    )
    assert proposal is None and "ghost" in reason


def test_failed_execution_is_reported_as_failure():
    answer = format_action_answer(
        "executed", {"label": "Power on VM", "args": {"vm_name": "web-01"}},
        {"status": "error", "summary": "InsufficientResourcesFault"}, None,
    )
    assert "failed" in answer and "Done" not in answer
