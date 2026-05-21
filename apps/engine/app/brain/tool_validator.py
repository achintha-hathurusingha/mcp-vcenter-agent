from __future__ import annotations

from app.brain.schemas import BrainPlan, BrainPlanStep, ValidationResult
from app.brain.tool_catalog import brain_tool_catalog, tool_call_from_step
from app.graph.entity_extraction import is_generic_entity


BLOCKED_RISKS = {"low_risk", "approval_required", "destructive"}
RAW_GOVC_TOOLS = {"govc_command", "govc.run_command", "run_govc", "raw_govc"}
SHELL_TOOLS = {"shell", "shell_exec", "run_shell", "command", "exec", "bash", "powershell"}
KUBECTL_TOOLS = {"kubectl", "kubectl_command", "run_kubectl"}
ALLOWLISTED_MCP_TOOLS = {"mcp.default.server_info", "mcp.default.server_time", "mcp.default.echo_text"}
REQUIRED_ARGS = {
    "get_vm_details": ("name",),
    "get_host_details": ("name",),
    "govc_vm_info": ("name",),
    "govc_host_info": ("name",),
    "vsphere_rest_list_attached_tags": ("object_id",),
    "vsphere_rest_list_library_items": ("library_id",),
    "mcp.default.echo_text": ("text",),
    "web_search": ("query",),
}


def validate_brain_plan(plan: BrainPlan) -> tuple[ValidationResult, list[dict]]:
    catalog = brain_tool_catalog()
    result = ValidationResult()
    tool_calls: list[dict] = []
    for step in plan.steps:
        if step.action in {"answer_direct", "clarify"}:
            continue
        if step.action == "blocked":
            result.blocked_steps.append(step)
            continue
        raw_block_reason = _raw_block_reason(step)
        if raw_block_reason:
            result.blocked_steps.append(step)
            result.fallback_reason = raw_block_reason
            continue
        if not step.tool_name or step.tool_name not in catalog:
            result.blocked_steps.append(step)
            result.fallback_reason = "UNKNOWN_TOOL"
            continue
        tool = catalog[step.tool_name]
        if not tool.get("enabled") or not tool.get("implemented"):
            result.blocked_steps.append(step)
            result.fallback_reason = "TOOL_DISABLED_OR_UNIMPLEMENTED"
            continue
        risk = str(step.risk_level or tool.get("risk_level") or "read_only")
        if risk in BLOCKED_RISKS or tool.get("requires_approval"):
            result.requires_approval_steps.append(step)
            continue
        missing = [name for name in REQUIRED_ARGS.get(step.tool_name, ()) if not step.arguments.get(name)]
        if missing:
            result.blocked_steps.append(step)
            result.fallback_reason = f"MISSING_ARGUMENT:{','.join(missing)}"
            continue
        if _has_generic_entity(step):
            result.blocked_steps.append(step)
            result.fallback_reason = "GENERIC_ENTITY"
            continue
        result.allowed_steps.append(step)
        if step.tool_name != "web_search":
            tool_calls.append(tool_call_from_step(step.tool_name, step.arguments))
    return result, tool_calls


def _has_generic_entity(step: BrainPlanStep) -> bool:
    if step.tool_name in {"get_vm_details", "get_host_details", "govc_vm_info", "govc_host_info"}:
        return is_generic_entity(str(step.arguments.get("name") or ""))
    return False


def _raw_block_reason(step: BrainPlanStep) -> str | None:
    tool_name = str(step.tool_name or "").strip()
    normalized = tool_name.lower()
    if normalized in RAW_GOVC_TOOLS:
        return "RAW_GOVC_BLOCKED"
    if normalized in SHELL_TOOLS:
        return "SHELL_BLOCKED"
    if normalized in KUBECTL_TOOLS:
        return "KUBECTL_BLOCKED"
    if normalized.startswith("mcp.") and tool_name not in ALLOWLISTED_MCP_TOOLS:
        return "MCP_NOT_ALLOWLISTED"
    return None
