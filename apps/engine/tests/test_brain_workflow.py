import json

import pytest

from app.brain.schemas import BrainPlan, BrainPlanStep, ReflectionResult
from app.brain.tool_validator import validate_brain_plan
from app.clients import backend_client
from app.core.config import get_settings
from app.graph import workflow
from app.graph.workflow import build_graph


class SequenceProvider:
    provider_name = "test"

    def __init__(self, *responses: str) -> None:
        self._responses = list(responses)

    async def complete(self, messages):
        if self._responses:
            return self._responses.pop(0)
        return '{"verdict":"complete","reason":"Enough evidence.","next_tool_suggestions":[],"missing_clarification":null}'


@pytest.fixture(autouse=True)
def clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _plan(task_type: str, steps: list[dict], reasoning: str = "planned") -> str:
    return json.dumps({"task_type": task_type, "reasoning_summary": reasoning, "steps": steps})


def _direct_plan(task_type: str = "general_knowledge") -> str:
    return _plan(task_type, [{"id": 1, "action": "answer_direct", "risk_level": "read_only", "purpose": "Answer without tools."}])


def _tool_step(tool_name: str, arguments: dict | None = None, step_id: int = 1) -> dict:
    return {
        "id": step_id,
        "action": "tool",
        "tool_name": tool_name,
        "arguments": arguments or {},
        "risk_level": "read_only",
        "purpose": "Collect read-only evidence.",
    }


def _enable_brain(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("BRAIN_REFLECTION_ENABLED", "false")
    monkeypatch.setenv("LLM_ENABLED", "false")


def _fake_provider(monkeypatch, *responses: str) -> SequenceProvider:
    provider = SequenceProvider(*responses)
    monkeypatch.setattr(workflow, "create_llm_provider", lambda *args, **kwargs: provider)
    return provider


def _fake_catalog_metadata(monkeypatch) -> None:
    async def fake_get(self, endpoint, params=None):
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": []}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)


@pytest.mark.asyncio
async def test_brain_disabled_keeps_deterministic_router(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "false")
    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "what is your LLM model"})
    assert state.get("brain_enabled") is None
    assert state["task_type"] == "model_status"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "task_type"),
    [
        ("what is VMware vCenter?", "general_knowledge"),
        ("what is your knowledge about VMware vCenter", "general_knowledge"),
        ("explain vMotion", "general_knowledge"),
        ("what is HA and DRS?", "general_knowledge"),
        ("what is standard switch vs DVS?", "general_knowledge"),
        ("what are you?", "self_description"),
        ("what model are you using?", "model_status"),
    ],
)
async def test_brain_direct_answer_prompts_do_not_call_tools(monkeypatch, prompt: str, task_type: str) -> None:
    _enable_brain(monkeypatch)
    _fake_catalog_metadata(monkeypatch)
    _fake_provider(monkeypatch, _direct_plan(task_type), "Direct answer from LLM.")

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": prompt})

    assert state["brain_enabled"] is True
    assert state["selected_agent"] == "brain_direct_agent"
    assert state["task_type"] == task_type
    assert not state.get("tool_responses")
    assert "No action was taken." in state["final_answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt",
    [
        "I need to do web search about vCenter standard switch configuration and DVS",
        "search VMware KB for HA failover failed",
        "look up Broadcom KB for datastore full",
        "find release notes for vCenter",
    ],
)
async def test_brain_web_documentation_prompts_select_web_search(monkeypatch, prompt: str) -> None:
    _enable_brain(monkeypatch)
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    _fake_catalog_metadata(monkeypatch)
    _fake_provider(monkeypatch, _plan("web_research", [_tool_step("web_search", {"query": prompt, "max_results": 5})]))

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": prompt})

    assert state["brain_enabled"] is True
    assert state["task_type"] == "web_research"
    assert state["tool_responses"][0]["tool_name"] == "web_search"
    assert state["tool_responses"][0]["response"]["error_code"] == "TAVILY_API_KEY_MISSING"


@pytest.mark.asyncio
async def test_brain_llm_unavailable_falls_back_deterministic(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "what is your LLM model"})

    assert state["brain_enabled"] is False
    assert state["brain_fallback_reason"] == "LLM_UNAVAILABLE"
    assert state["task_type"] == "model_status"
    assert "No action was taken." in state["final_answer"]


@pytest.mark.asyncio
async def test_brain_invalid_planner_json_falls_back_deterministic(monkeypatch) -> None:
    _enable_brain(monkeypatch)
    _fake_catalog_metadata(monkeypatch)
    _fake_provider(monkeypatch, "not json")

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "what is your LLM model"})

    assert state["brain_enabled"] is False
    assert state["brain_fallback_reason"] == "PLANNER_PROVIDER_FAILED"
    assert state["task_type"] == "model_status"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "tool_name", "arguments", "endpoint"),
    [
        ("check roshellevm02", "get_vm_details", {"name": "roshellevm02"}, "/api/v1/context/vm-details"),
        ("critical datastores?", "get_datastore_health", {}, "/api/v1/context/datastore-health"),
        ("show vSphere tags", "vsphere_rest_list_tags", {}, "/api/v1/vsphere-rest/tags"),
    ],
)
async def test_brain_live_prompts_select_validated_read_only_tools(monkeypatch, prompt: str, tool_name: str, arguments: dict, endpoint: str) -> None:
    _enable_brain(monkeypatch)
    calls = []

    async def fake_get(self, endpoint_arg, params=None):
        calls.append((endpoint_arg, params))
        if endpoint_arg == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": {"name": params.get("name") if params else tool_name}}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    _fake_provider(monkeypatch, _plan("live_environment_query", [_tool_step(tool_name, arguments)]))

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": prompt})

    assert state["tool_responses"][0]["tool_name"] == tool_name
    assert (endpoint, arguments or None) in calls


@pytest.mark.asyncio
async def test_brain_safe_mcp_status_path_still_works(monkeypatch) -> None:
    _enable_brain(monkeypatch)
    _fake_catalog_metadata(monkeypatch)
    calls = []

    async def fake_post_internal_mcp_tool(self, tool_name, payload):
        calls.append((tool_name, payload))
        return {"ok": True, "data": {"server": "default", "safe_execution": True}}

    monkeypatch.setattr(backend_client.BackendClient, "post_internal_mcp_tool", fake_post_internal_mcp_tool)
    _fake_provider(monkeypatch, _plan("live_environment_query", [_tool_step("mcp.default.server_info")]))

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "test MCP"})

    assert state["tool_responses"][0]["tool_name"] == "mcp.default.server_info"
    assert calls == [("mcp.default.server_info", {})]


@pytest.mark.asyncio
async def test_brain_compare_vm_with_govc_uses_named_tools(monkeypatch) -> None:
    _enable_brain(monkeypatch)
    calls = []

    async def fake_get(self, endpoint, params=None):
        calls.append((endpoint, params))
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": {"name": (params or {}).get("name", "roshellevm02")}}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    _fake_provider(
        monkeypatch,
        _plan(
            "live_environment_query",
            [
                _tool_step("get_vm_details", {"name": "roshellevm02"}, 1),
                _tool_step("govc_vm_info", {"name": "roshellevm02"}, 2),
            ],
        ),
    )

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "compare roshellevm02 with govc"})

    assert [item["tool_name"] for item in state["tool_responses"]] == ["get_vm_details", "govc_vm_info"]
    assert ("/api/v1/govc/vm-info", {"name": "roshellevm02"}) in calls


@pytest.mark.asyncio
async def test_brain_blocks_risky_prompt_before_tools(monkeypatch) -> None:
    _enable_brain(monkeypatch)
    _fake_catalog_metadata(monkeypatch)
    _fake_provider(monkeypatch, _plan("blocked", [{"id": 1, "action": "blocked", "risk_level": "destructive", "purpose": "Blocked."}]))

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "delete that VM"})

    assert state["allowed"] is False
    assert state["error_code"] == "TOOL_POLICY_BLOCKED"
    assert "No action was taken." in state["final_answer"]


@pytest.mark.asyncio
async def test_brain_health_summary_plans_multiple_read_only_tools(monkeypatch) -> None:
    _enable_brain(monkeypatch)

    async def fake_get(self, endpoint, params=None):
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": []}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    _fake_provider(
        monkeypatch,
        _plan(
            "troubleshooting",
            [
                _tool_step("get_environment_overview", step_id=1),
                _tool_step("get_datastore_health", step_id=2),
                _tool_step("get_active_alarms", step_id=3),
                _tool_step("get_recent_events", {"limit": 50}, 4),
            ],
        ),
    )

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "anything wrong in vCenter?"})

    assert [item["tool_name"] for item in state["tool_responses"]] == [
        "get_environment_overview",
        "get_datastore_health",
        "get_active_alarms",
        "get_recent_events",
    ]


@pytest.mark.asyncio
async def test_brain_reflection_can_request_more_validated_tools(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    calls = []

    async def fake_get(self, endpoint, params=None):
        calls.append(endpoint)
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": []}

    async def fake_reflect(provider, user_message, plan, tool_responses):
        if len(tool_responses) == 1:
            return ReflectionResult(
                verdict="needs_more_tools",
                reason="Need alarms too.",
                next_tool_suggestions=[
                    BrainPlanStep(id=2, action="tool", tool_name="get_active_alarms", purpose="Check alarms.")
                ],
            )
        return ReflectionResult(verdict="complete", reason="Enough evidence.")

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    monkeypatch.setattr(workflow, "reflect_on_results", fake_reflect)
    _fake_provider(monkeypatch, _plan("inventory", [_tool_step("get_datastore_health")]))

    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "show datastore summary"})

    assert [item["tool_name"] for item in state["tool_responses"]] == ["get_datastore_health", "get_active_alarms"]
    assert state["brain_iterations"] == 2


@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_reason"),
    [
        ("unknown_tool", {}, "UNKNOWN_TOOL"),
        ("govc_command", {}, "RAW_GOVC_BLOCKED"),
        ("shell", {}, "SHELL_BLOCKED"),
        ("kubectl", {}, "KUBECTL_BLOCKED"),
        ("mcp.default.run_anything", {}, "MCP_NOT_ALLOWLISTED"),
        ("get_vm_details", {"name": "VMware"}, "GENERIC_ENTITY"),
        ("get_vm_details", {}, "MISSING_ARGUMENT:name"),
    ],
)
def test_brain_validator_blocks_invalid_or_unsafe_tools(tool_name: str, arguments: dict, expected_reason: str) -> None:
    plan = BrainPlan(
        task_type="live_environment_query",
        steps=[BrainPlanStep(id=1, action="tool", tool_name=tool_name, arguments=arguments)],
    )

    validation, tool_calls = validate_brain_plan(plan)

    assert validation.blocked_steps
    assert validation.fallback_reason == expected_reason
    assert tool_calls == []


def test_brain_validator_marks_write_risk_approval_required() -> None:
    plan = BrainPlan(
        task_type="blocked",
        steps=[BrainPlanStep(id=1, action="tool", tool_name="get_vm_details", arguments={"name": "roshellevm02"}, risk_level="destructive")],
    )

    validation, tool_calls = validate_brain_plan(plan)

    assert validation.requires_approval_steps
    assert validation.allowed_steps == []
    assert tool_calls == []
