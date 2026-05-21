import pytest

from app.brain.schemas import BrainPlanStep, ReflectionResult
from app.core.config import get_settings
from app.clients import backend_client
from app.graph import workflow
from app.graph.workflow import build_graph


@pytest.fixture(autouse=True)
def clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_brain_disabled_keeps_deterministic_router(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "false")
    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "what is your LLM model"})
    assert state.get("brain_enabled") is None
    assert state["task_type"] == "model_status"


@pytest.mark.asyncio
async def test_brain_web_search_prompt_selects_web_search(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    state = await build_graph().ainvoke(
        {
            "session_id": "s1",
            "run_id": "r1",
            "user_message": "I need to do web search about vCenter standard switch configuration and DVS",
        }
    )
    assert state["brain_enabled"] is True
    assert state["task_type"] == "web_research"
    assert state["tool_responses"][0]["tool_name"] == "web_search"
    assert state["tool_responses"][0]["response"]["error_code"] == "TAVILY_API_KEY_MISSING"


@pytest.mark.asyncio
async def test_brain_general_knowledge_answers_without_tools(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    state = await build_graph().ainvoke(
        {"session_id": "s1", "run_id": "r1", "user_message": "what is your knowledge about VMware vCenter"}
    )
    assert state["brain_enabled"] is True
    assert state["selected_agent"] == "brain_direct_agent"
    assert not state.get("tool_responses")
    assert "VMware vCenter" in state["final_answer"]


@pytest.mark.asyncio
async def test_brain_blocks_risky_prompt_before_tools(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "delete that VM"})
    assert state["allowed"] is False
    assert state["error_code"] == "TOOL_POLICY_BLOCKED"
    assert "No action was taken" in state["final_answer"]


@pytest.mark.asyncio
async def test_brain_check_vm_selects_vm_details(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    calls = []

    async def fake_get(self, endpoint, params=None):
        calls.append((endpoint, params))
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": {"name": params["name"], "host": "esxi01"}}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "check roshellevm02"})

    assert state["task_type"] == "live_environment_query"
    assert state["tool_responses"][0]["tool_name"] == "get_vm_details"
    assert calls[-1] == ("/api/v1/context/vm-details", {"name": "roshellevm02"})


@pytest.mark.asyncio
async def test_brain_compare_vm_with_govc_uses_named_tools(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")
    calls = []

    async def fake_get(self, endpoint, params=None):
        calls.append((endpoint, params))
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": {"name": (params or {}).get("name", "roshellevm02")}}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
    state = await build_graph().ainvoke(
        {"session_id": "s1", "run_id": "r1", "user_message": "check roshellevm02, then compare it with govc"}
    )

    assert [item["tool_name"] for item in state["tool_responses"]] == ["get_vm_details", "govc_vm_info"]
    assert ("/api/v1/govc/vm-info", {"name": "roshellevm02"}) in calls


@pytest.mark.asyncio
async def test_brain_health_summary_plans_multiple_read_only_tools(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_PLANNER_ENABLED", "true")
    monkeypatch.setenv("LLM_ENABLED", "false")

    async def fake_get(self, endpoint, params=None):
        if endpoint == "/api/v1/tools":
            return {"ok": True, "data": []}
        return {"ok": True, "data": []}

    monkeypatch.setattr(backend_client.BackendClient, "get", fake_get)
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
    state = await build_graph().ainvoke({"session_id": "s1", "run_id": "r1", "user_message": "show datastore summary"})

    assert [item["tool_name"] for item in state["tool_responses"]] == ["get_datastore_health", "get_active_alarms"]
    assert state["brain_iterations"] == 2
