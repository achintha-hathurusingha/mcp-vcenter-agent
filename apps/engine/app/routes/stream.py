import json
import time
import traceback
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command
from pydantic import BaseModel, Field

from app.graph.actions import SUPPORTED_ACTIONS
from app.graph.turn_state import fresh_turn_state
from app.runtime import runtime

router = APIRouter()

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class StreamRequest(BaseModel):
    session_id: str | None = None
    message: str = Field(min_length=1)
    provider: str = "gemini"
    model: str = "gemini-2.5-flash"
    allow_high_risk: bool = False
    page_context: dict | None = None


class ApprovalRequest(BaseModel):
    session_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    decision: Literal["approve", "reject"]
    approver: str | None = Field(default=None, max_length=120)


@router.post("/stream")
async def stream_agent(request: StreamRequest) -> StreamingResponse:
    session_id = request.session_id or str(uuid.uuid4())
    run_id = str(uuid.uuid4())

    async def event_stream() -> AsyncIterator[str]:
        try:
            graph = await runtime.graph()
            config = {"configurable": {"thread_id": session_id}}
            initial_state = fresh_turn_state(
                session_id=session_id,
                message=request.message,
                provider=request.provider,
                model=request.model,
                allow_high_risk=request.allow_high_risk,
                page_context=request.page_context,
            )
            yield _sse("start", {"session_id": session_id, "run_id": run_id})
            async for chunk in _run_and_translate(graph, initial_state, config, request.provider, request.model):
                yield chunk
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            yield _sse("error", {"message": str(exc)})

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/approve")
async def approve_action(request: ApprovalRequest) -> StreamingResponse:
    """Resume a run that is paused at the approval gate, with the person's decision."""
    graph = await runtime.graph()
    config = {"configurable": {"thread_id": request.session_id}}

    pending = await pending_proposal(graph, config)
    if pending is None:
        raise HTTPException(status_code=409, detail="No action is waiting for approval in this session.")
    if pending.get("action_id") != request.action_id:
        raise HTTPException(status_code=409, detail="This approval is for an older request that is no longer pending.")

    snapshot = await graph.aget_state(config)
    values = snapshot.values or {}
    provider = values.get("provider", "gemini")
    model = values.get("model", "gemini-2.5-flash")

    resume = Command(resume={
        "action_id": request.action_id,
        "decision": request.decision,
        "approver": request.approver or "console-user",
        "decided_at": time.time(),
    })

    async def event_stream() -> AsyncIterator[str]:
        try:
            yield _sse("start", {"session_id": request.session_id, "run_id": str(uuid.uuid4()), "resumed": True})
            yield _sse("approval_decision", {"action_id": request.action_id, "decision": request.decision})
            async for chunk in _run_and_translate(graph, resume, config, provider, model):
                yield chunk
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            yield _sse("error", {"message": str(exc)})

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


async def pending_proposal(graph: Any, config: dict) -> dict | None:
    """Return the proposal the run is paused on, if any."""
    snapshot = await graph.aget_state(config)
    for task in getattr(snapshot, "tasks", ()) or ():
        for intr in getattr(task, "interrupts", ()) or ():
            value = getattr(intr, "value", None)
            if isinstance(value, dict) and value.get("action_id"):
                return value
    return None


async def _run_and_translate(
    graph: Any, graph_input: Any, config: dict, provider: str, model: str
) -> AsyncIterator[str]:
    """Run the graph and turn node updates into the console's SSE events."""
    async for event in graph.astream(graph_input, config=config):
        for node_name, node_output in event.items():
            if not isinstance(node_output, dict):
                continue  # "__interrupt__" is handled after the stream ends

            messages = node_output.get("messages") or []
            if not isinstance(messages, list):
                messages = [messages]

            for msg in messages:
                if isinstance(msg, AIMessage):
                    if msg.tool_calls:
                        yield _sse("intent", {"intent": "using_tools"})
                        for tc in msg.tool_calls:
                            if tc["name"] in SUPPORTED_ACTIONS:
                                continue  # shown as an approval card, not a running tool
                            yield _sse("tool_call", {"tool": tc["name"], "status": "running", "args": tc["args"]})
                    elif msg.content:
                        if node_name == "agent":
                            yield _sse("llm_start", {"provider": provider, "model": model})
                        yield _sse("final", {"content": _text(msg.content)})
                elif isinstance(msg, ToolMessage):
                    if msg.name in SUPPORTED_ACTIONS:
                        continue  # the verbatim final answer reports it
                    yield _sse("tool_result", _tool_result_event(msg))

    proposal = await pending_proposal(graph, config)
    if proposal is not None:
        yield _sse("approval_required", {"proposal": proposal})
    yield _sse("done", {})


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # some providers return content blocks
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return str(content)


def _tool_result_event(msg: ToolMessage) -> dict:
    content = _text(msg.content)
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        ok = payload.get("ok") is not False and payload.get("status") != "error"
        return {
            "tool": msg.name,
            "status": "success" if ok else "error",
            "summary": payload.get("message") or payload.get("summary") or ("Tool finished" if ok else "Tool failed"),
            "data_count": _get_data_count(payload),
        }
    return {"tool": msg.name, "status": "success", "summary": "Tool finished execution"}


def _sse(event_type: str, payload: dict) -> str:
    return f"data: {json.dumps({'type': event_type, **payload}, default=str)}\n\n"


def _get_data_count(data: dict) -> int | None:
    if not data:
        return None
    if "items" in data:
        return data.get("count", len(data["items"]))
    if "vms" in data and isinstance(data["vms"], list):
        return len(data["vms"])
    if "count" in data:
        return data["count"]
    if "total" in data:
        return data["total"]
    return None
