"""Approved vCenter write actions.

This is the only place that changes vCenter. A request runs only if:
  1. ENABLE_WRITE_ACTIONS is on,
  2. its approval token verifies for exactly this tool and these arguments,
  3. the token has not been used before (single use, recorded in Redis).
If any check cannot be made (for example Redis is down), the request is refused.
"""

import os
import time

import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.safety.approval_token import ApprovalError, verify_approval
from app.services.inventory_cache_service import _redis, clear_cache
from app.services.vcenter_actions_service import ActionError, run_action

router = APIRouter(prefix="/api/v1/actions")
audit = structlog.get_logger("audit")

APPROVED_TOOLS = {"power_on_vm", "power_off_vm", "reboot_guest", "create_snapshot"}


class ActionRequest(BaseModel):
    tool: str
    arguments: dict
    approval_token: str | None = None


def _refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error_code": code, "message": message}, status_code=status)


def write_actions_enabled() -> bool:
    return os.getenv("ENABLE_WRITE_ACTIONS", "false").lower() in ("1", "true", "yes")


async def claim_action(action_id: str, ttl_seconds: int) -> bool:
    """Record the action id once. Returns False if it was already used."""
    return bool(await _redis().set(f"approval:used:{action_id}", "1", nx=True, ex=max(ttl_seconds, 60)))


@router.post("/execute")
async def execute_action(request: ActionRequest):
    if not write_actions_enabled():
        return _refuse(403, "WRITE_ACTIONS_DISABLED", "Write actions are switched off on this deployment.")
    if request.tool not in APPROVED_TOOLS:
        return _refuse(403, "UNSUPPORTED_ACTION", f"'{request.tool}' cannot be run, even with approval.")

    try:
        approval = verify_approval(request.approval_token, tool=request.tool, args=request.arguments)
    except ApprovalError as exc:
        audit.warning("audit_action_refused", tool=request.tool, args=request.arguments, reason=str(exc))
        return _refuse(403, "APPROVAL_INVALID", f"Approval required: {exc}")

    action_id = approval["action_id"]
    try:
        first_use = await claim_action(action_id, int(approval["exp"] - time.time()) + 60)
    except Exception as exc:  # noqa: BLE001
        audit.error("audit_action_refused", action_id=action_id, reason=f"replay check unavailable: {exc}")
        return _refuse(503, "REPLAY_CHECK_UNAVAILABLE", "Could not confirm this approval is unused, so nothing was run.")
    if not first_use:
        audit.warning("audit_action_replay", action_id=action_id, tool=request.tool)
        return _refuse(409, "APPROVAL_ALREADY_USED", "This approval has already been used. Nothing was run.")

    audit.info(
        "audit_action_started",
        action_id=action_id, tool=request.tool, args=request.arguments,
        approver=approval.get("approver"), session_id=approval.get("session_id"),
    )
    try:
        # pyVmomi is blocking; run it off the event loop.
        import anyio
        result = await anyio.to_thread.run_sync(run_action, request.tool, request.arguments, action_id)
    except ActionError as exc:
        audit.warning("audit_action_failed", action_id=action_id, tool=request.tool, code=exc.code, message=exc.message)
        return _refuse(409, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001
        audit.error("audit_action_failed", action_id=action_id, tool=request.tool, error=str(exc)[:200])
        return _refuse(500, "ACTION_ERROR", f"Unexpected error: {str(exc)[:120]}. Check vCenter before retrying.")

    audit.info("audit_action_succeeded", action_id=action_id, tool=request.tool, summary=result["summary"])
    # Cached inventory now shows the old power state; drop it.
    for pattern in ("inventory:*", "context:*"):
        await clear_cache(pattern)
    return JSONResponse({**result, "action_id": action_id, "approved_by": approval.get("approver")})
