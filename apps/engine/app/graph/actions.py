"""Approval-gated vCenter actions: argument checks, proposals and answer formatting.

Only these four actions can run, and only after a person approves them:
power_on_vm, power_off_vm, reboot_guest, create_snapshot. Everything else that
changes vCenter (delete, revert, migrate, maintenance mode, reset) stays blocked.
"""

from __future__ import annotations

import os
import re
import time
import uuid

SUPPORTED_ACTIONS: dict[str, dict] = {
    "power_on_vm": {"label": "Power on VM", "risk": "approval_required"},
    "power_off_vm": {"label": "Power off VM", "risk": "approval_required"},
    "reboot_guest": {"label": "Reboot guest OS", "risk": "approval_required"},
    "create_snapshot": {"label": "Create snapshot", "risk": "low_risk"},
}

APPROVAL_TTL_SECONDS = 600

_SNAPSHOT_NAME = re.compile(r"^[\w.-]{1,80}$")


def write_actions_enabled() -> bool:
    return os.getenv("ENABLE_WRITE_ACTIONS", "false").lower() in ("1", "true", "yes")


def normalize_action_args(tool: str, raw: dict | None) -> tuple[dict | None, str | None]:
    """Validate the arguments the model gave a write tool.

    Returns (args, None), or (None, reason) when they can't be used. Only the
    fields the backend understands are kept, so nothing extra gets signed.
    """
    if tool not in SUPPORTED_ACTIONS:
        return None, f"'{tool}' is not an action this agent can run."
    raw = raw or {}
    vm_name = str(raw.get("vm_name") or "").strip()
    if not vm_name:
        return None, "Tell me which VM, by its exact name."
    args: dict = {"vm_name": vm_name}
    if tool == "power_off_vm":
        mode = str(raw.get("mode") or "guest").strip().lower()
        if mode not in ("guest", "hard"):
            return None, "Power off mode must be 'guest' (clean shutdown) or 'hard' (immediate power off)."
        args["mode"] = mode
    if tool == "create_snapshot":
        name = str(raw.get("snapshot_name") or "").strip()
        if not name:
            name = f"agent-{time.strftime('%Y%m%d-%H%M%S')}"
        if not _SNAPSHOT_NAME.match(name):
            return None, "Snapshot names may only use letters, numbers, dots, dashes and underscores (up to 80)."
        args["snapshot_name"] = name
    return args, None


def _desired_state_conflict(tool: str, args: dict, vm: dict) -> str | None:
    # pyVmomi values: poweredOn | poweredOff | suspended, and
    # toolsOk | toolsOld | toolsNotRunning | toolsNotInstalled.
    state = str(vm.get("power_state", "")).lower()
    tools_status = str(vm.get("tools_status", "")).lower()
    name = vm.get("name", args["vm_name"])
    if tool == "power_on_vm" and state == "poweredon":
        return f"{name} is already powered on. Nothing to do."
    if tool in ("power_off_vm", "reboot_guest") and state == "poweredoff":
        return f"{name} is already powered off. Nothing to do."
    needs_tools = tool == "reboot_guest" or (tool == "power_off_vm" and args.get("mode") == "guest")
    if needs_tools and tools_status in ("toolsnotrunning", "toolsnotinstalled", "unknown", ""):
        return (
            f"{name} does not have VMware Tools running ({vm.get('tools_status')}), so a graceful "
            "guest shutdown or reboot is not possible. Ask for a forced power off instead if that is acceptable."
        )
    return None


def build_proposal(
    *, action: dict, vm_lookup: dict, session_id: str, now: float | None = None
) -> tuple[dict | None, str | None]:
    """Turn a parsed action plus a VM lookup result into an approval proposal.

    Returns (proposal, None) when the action can be proposed, or (None, reason)
    when a precondition fails (VM not found, ambiguous, already in that state).
    """
    tool, args = action["tool"], dict(action["args"])

    if vm_lookup.get("status") != "success":
        return None, vm_lookup.get("summary") or f"Could not find a VM named '{args['vm_name']}'."

    vms = (vm_lookup.get("data") or {}).get("vms") or []
    if not vms:
        return None, f"No VM named '{args['vm_name']}' was found."
    vm = vms[0]
    if str(vm.get("name", "")).lower() != args["vm_name"].lower():
        return None, (
            f"There is no VM named exactly '{args['vm_name']}'. The closest match is "
            f"'{vm.get('name')}'. Repeat the request with the exact name to avoid acting on the wrong VM."
        )
    args["vm_name"] = vm["name"]
    # Pin the exact object the approver sees, so a same-named VM elsewhere is never touched.
    if vm.get("id"):
        args["vm_id"] = vm["id"]

    conflict = _desired_state_conflict(tool, args, vm)
    if conflict:
        return None, conflict

    issued = time.time() if now is None else now
    meta = SUPPORTED_ACTIONS[tool]
    proposal = {
        "action_id": str(uuid.uuid4()),
        "session_id": session_id,
        "tool": tool,
        "label": meta["label"],
        "risk": meta["risk"],
        "args": args,
        "target": {
            "name": vm["name"],
            "power_state": vm.get("power_state"),
            "host": vm.get("host"),
            "tools_status": vm.get("tools_status"),
        },
        "impact": describe_impact(tool, args),
        "expires_at": issued + APPROVAL_TTL_SECONDS,
    }
    return proposal, None


def describe_impact(tool: str, args: dict) -> str:
    vm = args["vm_name"]
    if tool == "power_on_vm":
        return f"{vm} will be powered on."
    if tool == "power_off_vm":
        if args.get("mode") == "hard":
            return f"{vm} will be powered off immediately, like pulling the plug. Unsaved data in the guest may be lost."
        return f"The guest OS on {vm} will be asked to shut down cleanly through VMware Tools."
    if tool == "reboot_guest":
        return f"The guest OS on {vm} will be restarted cleanly through VMware Tools. Services on it will be briefly unavailable."
    if tool == "create_snapshot":
        return f"A snapshot named '{args.get('snapshot_name')}' will be taken of {vm} (disk only, no memory)."
    return f"{tool} will run on {vm}."


def format_action_answer(outcome: str, proposal: dict | None, result: dict | None, reason: str | None) -> str:
    if outcome == "precondition_failed":
        return reason or "The action could not be prepared."
    if outcome == "not_supported":
        return reason or "That action is not supported."
    vm = (proposal or {}).get("args", {}).get("vm_name", "the VM")
    label = (proposal or {}).get("label", "The action")
    if outcome == "rejected":
        return f"Cancelled. {label} on **{vm}** was not run, and nothing was changed."
    if outcome == "expired":
        return f"The approval window closed before a decision was made. {label} on **{vm}** was not run."
    if outcome == "executed":
        result = result or {}
        if result.get("status") == "success":
            summary = result.get("summary") or f"{label} on {vm} completed."
            return f"Done. {summary}"
        return f"{label} on **{vm}** failed: {result.get('summary', 'unknown error')}. Nothing else was attempted."
    return "The action finished in an unknown state. Check vCenter before retrying."
