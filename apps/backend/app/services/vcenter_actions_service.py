"""Approved vCenter write actions (pyVmomi).

Each function acts on one VM, identified by its managed object id and checked
against the name the approver saw. They are only called from
app/api/routes/actions.py after the approval token has been verified.
"""

from __future__ import annotations

import time

from pyVmomi import vim, vmodl

from app.services.vcenter_client_factory import with_vcenter

TASK_TIMEOUT_SECONDS = 150


class ActionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _find_vm(content, vm_id: str | None, vm_name: str):
    view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    try:
        if vm_id:
            for vm in view.view:
                if vm._moId == vm_id:
                    if vm.name != vm_name:
                        raise ActionError(
                            "VM_CHANGED",
                            f"The VM with id {vm_id} is now called '{vm.name}', not '{vm_name}'. Nothing was changed.",
                        )
                    return vm
            raise ActionError("VM_NOT_FOUND", f"VM '{vm_name}' ({vm_id}) no longer exists. Nothing was changed.")

        matches = [vm for vm in view.view if vm.name == vm_name]
        if not matches:
            raise ActionError("VM_NOT_FOUND", f"No VM named '{vm_name}' was found. Nothing was changed.")
        if len(matches) > 1:
            raise ActionError("VM_AMBIGUOUS", f"{len(matches)} VMs are named '{vm_name}'. Nothing was changed.")
        return matches[0]
    finally:
        view.Destroy()


def _start(tool: str, args: dict, action_id: str):
    """Start the action inside one vCenter session call. Returns (task_or_None, summary).

    VCenterSession.run() turns any exception into a generic inventory error, so
    action errors and vSphere faults are returned as values and re-raised here.
    """

    def _run(si, content):
        try:
            return _do(si, content)
        except ActionError as exc:
            return {"__action_error__": exc.code, "message": exc.message}
        except vim.fault.NotAuthenticated:
            raise  # let the session layer reconnect and retry
        except vmodl.MethodFault as exc:
            msg = getattr(exc, "msg", None) or type(exc).__name__
            return {"__action_error__": type(exc).__name__, "message": f"vCenter refused the action: {msg}"}

    def _do(si, content):
        vm = _find_vm(content, args.get("vm_id"), args["vm_name"])
        state = vm.runtime.powerState
        tools_running = vm.guest.toolsRunningStatus == "guestToolsRunning" if vm.guest else False

        if tool == "power_on_vm":
            if state == vim.VirtualMachinePowerState.poweredOn:
                raise ActionError("ALREADY_IN_STATE", f"{vm.name} is already powered on. Nothing was changed.")
            return vm.PowerOnVM_Task(), f"{vm.name} is now powered on."

        if tool == "power_off_vm":
            if state == vim.VirtualMachinePowerState.poweredOff:
                raise ActionError("ALREADY_IN_STATE", f"{vm.name} is already powered off. Nothing was changed.")
            if args.get("mode") == "hard":
                return vm.PowerOffVM_Task(), f"{vm.name} was powered off (hard power off)."
            if not tools_running:
                raise ActionError("TOOLS_NOT_RUNNING", f"VMware Tools is not running on {vm.name}, so it cannot shut down cleanly.")
            vm.ShutdownGuest()
            return None, f"A clean shutdown was sent to the guest OS on {vm.name}. It may take a minute to power off."

        if tool == "reboot_guest":
            if state != vim.VirtualMachinePowerState.poweredOn:
                raise ActionError("NOT_POWERED_ON", f"{vm.name} is not powered on. Nothing was changed.")
            if not tools_running:
                raise ActionError("TOOLS_NOT_RUNNING", f"VMware Tools is not running on {vm.name}, so it cannot reboot cleanly.")
            vm.RebootGuest()
            return None, f"A clean reboot was sent to the guest OS on {vm.name}."

        if tool == "create_snapshot":
            name = args.get("snapshot_name") or "agent-snapshot"
            task = vm.CreateSnapshot_Task(
                name=name,
                description=f"Created by the vCenter agent after approval (action {action_id}).",
                memory=False,
                quiesce=False,
            )
            return task, f"Snapshot '{name}' of {vm.name} was created."

        raise ActionError("UNSUPPORTED_ACTION", f"'{tool}' is not an approved action.")

    result = with_vcenter(_run)
    if isinstance(result, dict) and "__action_error__" in result:
        raise ActionError(result["__action_error__"], result["message"])
    return result


def _wait(task) -> None:
    deadline = time.monotonic() + TASK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        state = with_vcenter(lambda si, content: task.info.state)
        if isinstance(state, dict):
            raise ActionError("TASK_STATUS_UNKNOWN", "Lost contact with vCenter while waiting. Check the task in vCenter before retrying.")
        if state == vim.TaskInfo.State.success:
            return
        if state == vim.TaskInfo.State.error:
            err = with_vcenter(lambda si, content: task.info.error)
            msg = getattr(err, "localizedMessage", None) or getattr(err, "msg", None) or type(err).__name__
            raise ActionError("TASK_FAILED", f"vCenter reported an error: {msg}")
        time.sleep(1.0)
    raise ActionError("TASK_TIMEOUT", "vCenter did not finish the task in time. Check the task in vCenter before retrying.")


def run_action(tool: str, args: dict, action_id: str = "") -> dict:
    started = _start(tool, args, action_id)
    # with_vcenter returns an error dict instead of raising when the session fails.
    if isinstance(started, dict):
        raise ActionError(started.get("error_code", "VCENTER_ERROR"), started.get("message", "vCenter call failed."))
    task, summary = started
    if task is not None:
        _wait(task)
    return {"ok": True, "tool": tool, "vm_name": args["vm_name"], "summary": summary}
