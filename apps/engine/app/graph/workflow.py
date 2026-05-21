from __future__ import annotations

from typing import Literal

from langgraph.graph import END, START, StateGraph

from app.brain.direct_answer import create_direct_answer
from app.brain.entity_memory import update_known_entities
from app.brain.planner import create_brain_plan
from app.brain.reflection import reflect_on_results
from app.brain.schemas import BrainPlan
from app.brain.tool_executor import execute_brain_steps
from app.brain.tool_validator import validate_brain_plan
from app.clients.backend_client import BackendClient, BackendClientError
from app.core.config import get_settings
from app.graph.context_resolver import context_resolver_node
from app.graph.intent_router import intent_router_node
from app.graph.reporting import format_final_answer, summarize_tool_output, validate_state
from app.graph.safety import safety_agent_node
from app.graph.state import AgentState
from app.llm.reporting import review_llm_report, select_final_answer, write_llm_report
from app.llm.factory import create_llm_provider
from app.websearch.research import web_research_agent_node


def route_by_intent(state: AgentState) -> Literal["blocked_agent", "tools_agent", "vcenter_readonly_agent", "general_agent"]:
    if not state.get("allowed", True):
        return "blocked_agent"
    if state.get("task_type") in {
        "greeting",
        "self_description",
        "model_status",
        "general_knowledge",
        "unsupported",
        "missing_input",
        "planned_v2",
    }:
        return "general_agent"
    if state.get("task_type") == "list_tools":
        return "tools_agent"
    if str(state.get("task_type") or "").startswith("mcp_"):
        return "vcenter_readonly_agent"
    return "vcenter_readonly_agent"


def route_after_context(state: AgentState) -> Literal["brain_planner", "intent_router"]:
    return "brain_planner" if get_settings().brain_planner_enabled else "intent_router"


def route_after_brain_planner(state: AgentState) -> Literal["brain_policy_gate", "intent_router"]:
    if not state.get("brain_enabled"):
        return "intent_router"
    plan = state.get("brain_plan") or {}
    if not isinstance(plan, dict) or not plan.get("steps"):
        return "intent_router"
    return "brain_policy_gate"


def route_after_brain_policy(state: AgentState) -> Literal["blocked_agent", "brain_direct_agent", "brain_tool_executor"]:
    plan = state.get("brain_plan") or {}
    validation = state.get("brain_validation") or {}
    steps = plan.get("steps") if isinstance(plan, dict) else []
    if validation.get("requires_approval_steps") or validation.get("blocked_steps"):
        return "blocked_agent"
    if not validation.get("allowed_steps"):
        return "brain_direct_agent"
    if any(isinstance(step, dict) and step.get("action") == "tool" for step in steps or []):
        return "brain_tool_executor"
    return "brain_direct_agent"


def route_after_brain_reflection(state: AgentState) -> Literal["brain_policy_gate", "blocked_agent", "validation_agent"]:
    reflection = state.get("brain_reflection") or {}
    verdict = reflection.get("verdict")
    if verdict == "blocked":
        return "blocked_agent"
    if verdict == "needs_more_tools" and reflection.get("next_tool_suggestions"):
        if int(state.get("brain_iterations") or 0) < get_settings().brain_max_tool_iterations:
            return "brain_policy_gate"
    return "validation_agent"


async def blocked_agent_node(state: AgentState) -> dict:
    return {
        "selected_agent": "blocked_agent",
        "findings": [{"severity": "warning", "message": state.get("block_reason") or "Request blocked."}],
    }


async def general_agent_node(state: AgentState) -> dict:
    return {"selected_agent": "general_agent", "findings": []}


async def brain_planner_node(state: AgentState) -> dict:
    settings = get_settings()
    if not settings.brain_planner_enabled:
        return {"brain_enabled": False, "brain_fallback_reason": "BRAIN_PLANNER_DISABLED"}
    provider = create_llm_provider(settings)
    plan, fallback_reason = await create_brain_plan(provider, str(state.get("user_message") or ""), state.get("conversation_context") or {})
    if fallback_reason and settings.brain_deterministic_fallback_enabled:
        return {
            "brain_enabled": False,
            "brain_fallback_reason": fallback_reason,
        }
    return {
        "brain_enabled": True,
        "brain_plan": plan.model_dump(),
        "brain_fallback_reason": fallback_reason,
        "task_type": plan.task_type,
        "domain": "brain",
        "risk_level": _plan_risk(plan),
    }


async def brain_policy_gate_node(state: AgentState) -> dict:
    plan = BrainPlan.model_validate(state.get("brain_plan") or {})
    validation, tool_calls = validate_brain_plan(plan)
    first = tool_calls[0] if tool_calls else {}
    return {
        "brain_validation": validation.model_dump(),
        "tool_calls": tool_calls,
        "tool_name": first.get("tool_name"),
        "tool_endpoint": first.get("tool_endpoint"),
        "tool_input": first.get("tool_input") or {},
        "allowed": not bool(validation.blocked_steps or validation.requires_approval_steps),
        "error_code": "TOOL_POLICY_BLOCKED" if validation.blocked_steps else "TOOL_REQUIRES_APPROVAL" if validation.requires_approval_steps else None,
        "block_reason": _validation_block_reason(validation),
    }


async def brain_direct_agent_node(state: AgentState) -> dict:
    plan = BrainPlan.model_validate(state.get("brain_plan") or {})
    provider = create_llm_provider()
    answer, llm_used = await create_direct_answer(provider, plan, str(state.get("user_message") or ""))
    return {
        "selected_agent": "brain_direct_agent",
        "findings": [{"severity": "info", "message": plan.reasoning_summary}],
        "deterministic_answer": answer,
        "final_answer": answer,
        "llm_used": llm_used,
        "final_answer_source": "llm" if llm_used else "deterministic",
    }


async def brain_tool_executor_node(state: AgentState) -> dict:
    validation = state.get("brain_validation") or {}
    plan = BrainPlan.model_validate({"task_type": state.get("task_type") or "brain", "steps": validation.get("allowed_steps") or []})
    tool_calls, responses, findings = await execute_brain_steps(plan.steps[: get_settings().brain_max_tools_per_batch])
    previous_responses = list(state.get("tool_responses") or [])
    previous_findings = list(state.get("findings") or [])
    previous_calls = list(state.get("tool_calls") or [])
    return {
        "selected_agent": "brain_tool_executor",
        "tool_calls": previous_calls + tool_calls,
        "tool_responses": previous_responses + responses,
        "tool_response": responses[0]["response"] if responses else None,
        "findings": previous_findings + findings,
        "known_entities": update_known_entities(state.get("known_entities") or {}, responses),
        "brain_iterations": int(state.get("brain_iterations") or 0) + 1,
    }


async def brain_reflection_node(state: AgentState) -> dict:
    if not get_settings().brain_reflection_enabled:
        return {"brain_reflection": {"verdict": "complete", "reason": "Reflection disabled."}}
    provider = create_llm_provider()
    plan = BrainPlan.model_validate(state.get("brain_plan") or {"task_type": state.get("task_type") or "brain", "steps": []})
    reflection = await reflect_on_results(provider, str(state.get("user_message") or ""), plan, state.get("tool_responses") or [])
    update: dict = {"brain_reflection": reflection.model_dump()}
    if reflection.verdict == "needs_more_tools" and reflection.next_tool_suggestions:
        update["brain_plan"] = BrainPlan(
            task_type=str(state.get("task_type") or "troubleshooting"),
            reasoning_summary=reflection.reason,
            steps=reflection.next_tool_suggestions,
        ).model_dump()
    if reflection.verdict == "needs_clarification" and reflection.missing_clarification:
        update["final_answer"] = f"{reflection.missing_clarification}\n\nNo action was taken."
        update["deterministic_answer"] = update["final_answer"]
    return update


async def tools_agent_node(state: AgentState) -> dict:
    return await _call_backend(state, "tools_agent")


async def vcenter_readonly_agent_node(state: AgentState) -> dict:
    return await _call_backend(state, "vcenter_readonly_agent")


async def validation_agent_node(state: AgentState) -> dict:
    return {"validation": validate_state(state)}


async def deterministic_report_agent_node(state: AgentState) -> dict:
    if state.get("selected_agent") == "brain_direct_agent" and state.get("final_answer"):
        return {
            "deterministic_answer": state.get("final_answer"),
            "final_answer": state.get("final_answer"),
            "final_answer_source": state.get("final_answer_source", "deterministic"),
        }
    answer = format_final_answer(state)
    return {"deterministic_answer": answer, "final_answer": answer, "final_answer_source": "deterministic"}


async def llm_report_writer_agent_node(state: AgentState) -> dict:
    return await write_llm_report(state)


async def web_research_node(state: AgentState) -> dict:
    return await web_research_agent_node(state)


async def llm_reviewer_agent_node(state: AgentState) -> dict:
    return await review_llm_report(state)


async def final_response_selector_node(state: AgentState) -> dict:
    return await select_final_answer(state)


async def _call_backend(state: AgentState, selected_agent: str) -> dict:
    tool_calls = state.get("tool_calls") or []
    if len(tool_calls) > 1:
        responses = []
        findings = []
        for call in tool_calls:
            endpoint = call.get("tool_endpoint")
            if not endpoint:
                continue
            try:
                response = await _execute_tool_call(call)
            except BackendClientError as exc:
                response = {"ok": False, "error_code": exc.error_code, "message": exc.message, "details": {}}
            responses.append({**call, "response": response})
            findings.append({"severity": "info", "message": f"{call.get('tool_name')}: {summarize_tool_output(response)}"})
        return {
            "selected_agent": selected_agent,
            "tool_responses": responses,
            "tool_response": responses[0]["response"] if responses else None,
            "findings": findings,
        }

    endpoint = state.get("tool_endpoint")
    if not endpoint:
        return {"selected_agent": selected_agent, "tool_response": None, "findings": []}
    try:
        response = await _execute_tool_call(
            {
                "tool_name": state.get("tool_name"),
                "tool_endpoint": endpoint,
                "tool_input": state.get("tool_input") or {},
            }
        )
    except BackendClientError as exc:
        response = {"ok": False, "error_code": exc.error_code, "message": exc.message, "details": {}}
    return {
        "selected_agent": selected_agent,
        "tool_response": response,
        "findings": [{"severity": "info", "message": summarize_tool_output(response)}],
    }


async def _execute_tool_call(call: dict) -> dict:
    tool_name = str(call.get("tool_name") or "")
    endpoint = str(call.get("tool_endpoint") or "")
    tool_input = call.get("tool_input") or {}
    client = BackendClient()
    if tool_name.startswith("mcp.default."):
        return await client.post_internal_mcp_tool(tool_name, tool_input)
    return await client.get(endpoint, params=tool_input or None)


def build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("context_resolver", context_resolver_node)
    graph.add_node("brain_planner", brain_planner_node)
    graph.add_node("brain_policy_gate", brain_policy_gate_node)
    graph.add_node("brain_direct_agent", brain_direct_agent_node)
    graph.add_node("brain_tool_executor", brain_tool_executor_node)
    graph.add_node("brain_reflection", brain_reflection_node)
    graph.add_node("intent_router", intent_router_node)
    graph.add_node("safety_agent", safety_agent_node)
    graph.add_node("blocked_agent", blocked_agent_node)
    graph.add_node("tools_agent", tools_agent_node)
    graph.add_node("vcenter_readonly_agent", vcenter_readonly_agent_node)
    graph.add_node("general_agent", general_agent_node)
    graph.add_node("validation_agent", validation_agent_node)
    graph.add_node("deterministic_report_agent", deterministic_report_agent_node)
    graph.add_node("web_research_agent", web_research_node)
    graph.add_node("llm_report_writer_agent", llm_report_writer_agent_node)
    graph.add_node("llm_reviewer_agent", llm_reviewer_agent_node)
    graph.add_node("final_response_selector", final_response_selector_node)

    graph.add_edge(START, "context_resolver")
    graph.add_conditional_edges("context_resolver", route_after_context)
    graph.add_conditional_edges("brain_planner", route_after_brain_planner)
    graph.add_conditional_edges("brain_policy_gate", route_after_brain_policy)
    graph.add_edge("brain_tool_executor", "brain_reflection")
    graph.add_conditional_edges("brain_reflection", route_after_brain_reflection)
    graph.add_edge("brain_direct_agent", "validation_agent")
    graph.add_edge("intent_router", "safety_agent")
    graph.add_conditional_edges("safety_agent", route_by_intent)
    graph.add_edge("blocked_agent", "validation_agent")
    graph.add_edge("tools_agent", "validation_agent")
    graph.add_edge("vcenter_readonly_agent", "validation_agent")
    graph.add_edge("general_agent", "validation_agent")
    graph.add_edge("validation_agent", "deterministic_report_agent")
    graph.add_edge("deterministic_report_agent", "web_research_agent")
    graph.add_edge("web_research_agent", "llm_report_writer_agent")
    graph.add_edge("llm_report_writer_agent", "llm_reviewer_agent")
    graph.add_edge("llm_reviewer_agent", "final_response_selector")
    graph.add_edge("final_response_selector", END)
    return graph.compile()


def _plan_risk(plan: BrainPlan) -> str:
    for step in plan.steps:
        if step.risk_level in {"destructive", "approval_required", "low_risk"}:
            return step.risk_level
    return "read_only"


def _validation_block_reason(validation) -> str | None:
    if validation.requires_approval_steps:
        return "One or more LLM-proposed tools require approval and were blocked."
    if validation.blocked_steps:
        return validation.fallback_reason or "One or more LLM-proposed tools failed validation."
    return None


_GRAPH = None


def get_graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH
