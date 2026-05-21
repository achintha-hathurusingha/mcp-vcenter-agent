from __future__ import annotations

from typing import Any

from app.brain.schemas import BrainPlanStep
from app.brain.tool_catalog import tool_call_from_step
from app.clients.backend_client import BackendClient, BackendClientError
from app.core.config import get_settings
from app.websearch.factory import create_web_search_provider
from app.websearch.schemas import WebSearchRequest


async def execute_brain_steps(steps: list[BrainPlanStep]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tool_calls: list[dict[str, Any]] = []
    tool_responses: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for step in steps:
        if step.tool_name == "web_search":
            call, response = await _execute_web_search(step)
        else:
            call, response = await _execute_backend_tool(step)
        tool_calls.append(call)
        tool_responses.append({**call, "response": response})
        findings.append({"severity": "info", "message": f"{call.get('tool_name')}: {_summary(response)}"})
    return tool_calls, tool_responses, findings


async def _execute_backend_tool(step: BrainPlanStep) -> tuple[dict[str, Any], dict[str, Any]]:
    call = tool_call_from_step(str(step.tool_name), step.arguments)
    tool_name = str(call.get("tool_name") or "")
    endpoint = str(call.get("tool_endpoint") or "")
    tool_input = call.get("tool_input") or {}
    client = BackendClient()
    try:
        if tool_name.startswith("mcp.default."):
            response = await client.post_internal_mcp_tool(tool_name, tool_input)
        else:
            response = await client.get(endpoint, params=tool_input or None)
    except BackendClientError as exc:
        response = {"ok": False, "error_code": exc.error_code, "message": exc.message, "details": {}}
    return call, response


async def _execute_web_search(step: BrainPlanStep) -> tuple[dict[str, Any], dict[str, Any]]:
    settings = get_settings()
    call = {"tool_name": "web_search", "tool_endpoint": "web_search", "tool_input": step.arguments}
    provider = create_web_search_provider(settings)
    if provider is None:
        return call, {"ok": False, "error_code": "TAVILY_API_KEY_MISSING", "message": "Web search provider is not configured.", "details": {}}
    try:
        response = await provider.search(
            WebSearchRequest(
                query=str(step.arguments.get("query") or ""),
                max_results=int(step.arguments.get("max_results") or settings.web_search_max_results),
            )
        )
    except Exception as exc:
        return call, {"ok": False, "error_code": exc.__class__.__name__, "message": "Web search failed.", "details": {}}
    return call, {"ok": True, "data": [item.model_dump() for item in response.results], "metadata": {"source": "web_search"}}


def _summary(response: Any) -> str:
    if isinstance(response, dict) and response.get("ok") is False:
        return f"{response.get('error_code')}: {response.get('message')}"
    data = response.get("data") if isinstance(response, dict) else response
    if isinstance(data, list):
        return f"{len(data)} item(s) returned"
    if isinstance(data, dict):
        return f"{len(data)} field(s) returned"
    return "result returned"

