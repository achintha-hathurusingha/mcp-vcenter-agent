from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from app.graph.nodes.workflow_nodes import (
    agent_node,
    approval_gate_node,
    execute_action_node,
    finish_action_node,
    plan_action_node,
    route_after_agent,
    save_session_node,
)
from app.graph.state import AgentState
from app.tools.registry import get_langchain_tools


def _after_plan(state: AgentState) -> str:
    return "approval_gate" if state.get("proposal") else "finish_action"


def _after_gate(state: AgentState) -> str:
    return "execute_action" if state.get("action_outcome") is None else "finish_action"


def build_graph(checkpointer: Any) -> Any:
    graph = StateGraph(AgentState)

    tools = get_langchain_tools()
    tool_node = ToolNode(tools) if tools else None

    graph.add_node("agent", agent_node)
    graph.add_node("save_session", save_session_node)
    if tool_node:
        graph.add_node("tools", tool_node)

    # Approval workflow for write tools (see workflow_nodes.py).
    graph.add_node("plan_action", plan_action_node)
    graph.add_node("approval_gate", approval_gate_node)
    graph.add_node("execute_action", execute_action_node)
    graph.add_node("finish_action", finish_action_node)

    graph.add_edge(START, "agent")

    routes = {"plan_action": "plan_action", "save_session": "save_session"}
    if tool_node:
        routes["tools"] = "tools"
        graph.add_edge("tools", "agent")
    else:
        # No read tools registered: a stray tool call ends the turn instead of failing.
        routes["tools"] = "save_session"
    graph.add_conditional_edges("agent", route_after_agent, routes)

    graph.add_conditional_edges(
        "plan_action", _after_plan, {"approval_gate": "approval_gate", "finish_action": "finish_action"}
    )
    graph.add_conditional_edges(
        "approval_gate", _after_gate, {"execute_action": "execute_action", "finish_action": "finish_action"}
    )
    graph.add_edge("execute_action", "finish_action")
    graph.add_edge("finish_action", "save_session")
    graph.add_edge("save_session", END)

    return graph.compile(checkpointer=checkpointer)
