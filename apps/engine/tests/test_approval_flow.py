"""End-to-end tests of the approval workflow on an in-memory checkpointer.

The LLM is replaced by a scripted agent node and the MCP server and backend
are faked; everything else (graph routing, interrupt, resume, token minting,
SSE routes) is the real code.
"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.graph import workflow
from app.graph.nodes import workflow_nodes
from app.graph.turn_state import fresh_turn_state
from app.routes import stream as stream_routes
from app.safety.approval_token import verify_approval
from app.tools import registry
from app.tools.vcenter_tools import get_all_tool_specs, WRITE_ACTIONS_ENABLED
from app.graph.actions import SUPPORTED_ACTIONS


class FakeMCP:
    def __init__(self, vm=None):
        self.vm = vm or {"id": "vm-42", "name": "web-01", "power_state": "poweredOff",
                         "host": "esxi-01", "tools_status": "toolsOk"}
        self.calls = []

    async def __call__(self, tool, args=None, approval_token=None):
        self.calls.append((tool, args, approval_token))
        if tool == "get_vm_details":
            if args["name"].lower() != self.vm["name"]:
                return {"status": "error", "tool": tool, "summary": f"No VM named '{args['name']}' was found."}
            return {"status": "success", "tool": tool, "data": {"vms": [self.vm]}, "summary": "found"}
        if approval_token:
            payload = verify_approval(approval_token, tool=tool, args=args)
            return {"status": "success", "tool": tool, "summary": f"{args['vm_name']} is now powered on.",
                    "approved_by": payload["approver"]}
        return {"status": "error", "tool": tool, "summary": "write without a token"}

    def write_calls(self):
        return [c for c in self.calls if c[0] in SUPPORTED_ACTIONS]


class ScriptedAgent:
    """Stands in for the LLM: maps a user message to the tool calls it would make."""

    def __init__(self):
        self.script: dict[str, list[tuple[str, dict]]] = {
            "power on web-01": [("power_on_vm", {"vm_name": "web-01"})],
            "reboot web-01": [("reboot_guest", {"vm_name": "web-01"})],
            "list vms": [("list_vms", {})],
            "list vms and power on web-01": [("list_vms", {}), ("power_on_vm", {"vm_name": "web-01"})],
            "power on web-01 and web-02": [("power_on_vm", {"vm_name": "web-01"}),
                                           ("power_on_vm", {"vm_name": "web-02"})],
        }

    async def __call__(self, state):
        last = state["messages"][-1]
        if isinstance(last, HumanMessage):
            calls = self.script.get(last.content)
            if calls:
                return {"messages": [AIMessage(content="", tool_calls=[
                    {"name": n, "args": a, "id": f"call-{uuid.uuid4().hex[:8]}"} for n, a in calls
                ])], "status": "streaming"}
            return {"messages": [AIMessage(content="Hello.")], "status": "done"}
        return {"messages": [AIMessage(content="Here is what I found.")], "status": "done"}


class FakeReads:
    def __init__(self):
        self.calls = []

    async def __call__(self, name, args, **_):
        self.calls.append(name)
        return {"ok": True, "tool": name, "count": 1, "items": [{"name": "web-01"}]}


@pytest.fixture
def mcp(monkeypatch):
    fake = FakeMCP()
    monkeypatch.setattr(workflow_nodes, "execute_tool_via_mcp", fake)
    monkeypatch.setenv("ENABLE_WRITE_ACTIONS", "true")
    return fake


@pytest.fixture
def reads(monkeypatch):
    fake = FakeReads()
    monkeypatch.setattr(registry, "execute_tool", fake)
    return fake


@pytest.fixture
def graph(monkeypatch, reads):
    async def no_save(state):
        return {}
    monkeypatch.setattr(workflow, "agent_node", ScriptedAgent())
    monkeypatch.setattr(workflow, "save_session_node", no_save)
    return workflow.build_graph(MemorySaver())


async def _start(graph, message, session="s1"):
    config = {"configurable": {"thread_id": session}}
    async for _ in graph.astream(fresh_turn_state(session_id=session, message=message), config=config):
        pass
    return config


async def _resume(graph, config, value):
    async for _ in graph.astream(Command(resume=value), config=config):
        pass
    return (await graph.aget_state(config)).values


def _history_is_valid(messages):
    """Every tool call the model made has exactly one answer, so the next LLM call won't fail."""
    asked = [tc["id"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls]
    answered = [m.tool_call_id for m in messages if isinstance(m, ToolMessage)]
    return sorted(asked) == sorted(answered)


async def test_action_pauses_for_approval_and_runs_nothing(graph, mcp):
    config = await _start(graph, "power on web-01")
    proposal = await stream_routes.pending_proposal(graph, config)
    assert proposal["tool"] == "power_on_vm"
    assert proposal["args"] == {"vm_name": "web-01", "vm_id": "vm-42"}
    assert mcp.write_calls() == []


async def test_approve_runs_the_action_with_a_valid_token(graph, mcp):
    config = await _start(graph, "power on web-01")
    proposal = await stream_routes.pending_proposal(graph, config)
    values = await _resume(graph, config, {"action_id": proposal["action_id"], "decision": "approve", "approver": "achintha"})

    [(tool, args, token)] = mcp.write_calls()
    assert tool == "power_on_vm" and args == proposal["args"]
    assert verify_approval(token, tool=tool, args=args)["approver"] == "achintha"
    assert values["final_answer"].startswith("Done.")
    assert values["answer_source"] == "action"
    assert values["messages"][-1].content == values["final_answer"]
    assert _history_is_valid(values["messages"])
    assert await stream_routes.pending_proposal(graph, config) is None


async def test_reject_runs_nothing(graph, mcp):
    mcp.vm["power_state"] = "poweredOn"
    config = await _start(graph, "reboot web-01", session="s2")
    proposal = await stream_routes.pending_proposal(graph, config)
    values = await _resume(graph, config, {"action_id": proposal["action_id"], "decision": "reject"})
    assert mcp.write_calls() == []
    assert values["final_answer"].startswith("Cancelled.")
    assert _history_is_valid(values["messages"])


async def test_expired_approval_runs_nothing(graph, mcp, monkeypatch):
    config = await _start(graph, "power on web-01")
    proposal = await stream_routes.pending_proposal(graph, config)
    monkeypatch.setattr(workflow_nodes._time, "time", lambda: proposal["expires_at"] + 1)
    values = await _resume(graph, config, {"action_id": proposal["action_id"], "decision": "approve"})
    assert mcp.write_calls() == []
    assert "approval window closed" in values["final_answer"]


async def test_mismatched_action_id_runs_nothing(graph, mcp):
    config = await _start(graph, "power on web-01")
    values = await _resume(graph, config, {"action_id": "someone-elses", "decision": "approve"})
    assert mcp.write_calls() == []
    assert values["final_answer"].startswith("Cancelled.")


async def test_precondition_failure_skips_the_gate(graph, mcp):
    mcp.vm["power_state"] = "poweredOn"
    config = await _start(graph, "power on web-01")
    assert await stream_routes.pending_proposal(graph, config) is None
    values = (await graph.aget_state(config)).values
    assert "already powered on" in values["final_answer"]
    assert _history_is_valid(values["messages"])


async def test_new_message_abandons_the_pending_approval(graph, mcp, reads):
    config = await _start(graph, "power on web-01")
    await _start(graph, "list vms")
    assert await stream_routes.pending_proposal(graph, config) is None
    values = (await graph.aget_state(config)).values
    assert values.get("proposal") is None
    assert reads.calls == ["list_vms"]
    assert mcp.write_calls() == []


async def test_flag_off_blocks_actions(graph, mcp, monkeypatch):
    monkeypatch.setenv("ENABLE_WRITE_ACTIONS", "false")
    config = await _start(graph, "power on web-01")
    values = (await graph.aget_state(config)).values
    assert "ENABLE_WRITE_ACTIONS" in values["final_answer"]
    assert await stream_routes.pending_proposal(graph, config) is None
    assert mcp.calls == []


async def test_mixed_step_skips_the_read_and_never_runs_it(graph, mcp, reads):
    config = await _start(graph, "list vms and power on web-01")
    proposal = await stream_routes.pending_proposal(graph, config)
    assert proposal["tool"] == "power_on_vm"
    assert reads.calls == []  # the ToolNode never saw this step


async def test_only_one_change_per_step(graph, mcp):
    config = await _start(graph, "power on web-01 and web-02")
    proposal = await stream_routes.pending_proposal(graph, config)
    assert proposal["args"]["vm_name"] == "web-01"
    values = await _resume(graph, config, {"action_id": proposal["action_id"], "decision": "approve"})
    assert len(mcp.write_calls()) == 1
    assert _history_is_valid(values["messages"])


async def test_write_tools_are_gated_in_the_registry():
    specs = {s.name: s for s in get_all_tool_specs()}
    for name in SUPPORTED_ACTIONS:
        assert specs[name].requires_approval
        assert specs[name].enabled is WRITE_ACTIONS_ENABLED
        result = await registry.execute_tool(name, {"vm_name": "web-01"})
        assert result["error_code"] == "TOOL_REQUIRES_APPROVAL"


def test_router_sends_write_calls_to_the_approval_workflow():
    def state(*names):
        return {"messages": [HumanMessage(content="x"), AIMessage(content="", tool_calls=[
            {"name": n, "args": {}, "id": n} for n in names])]}
    assert workflow_nodes.route_after_agent(state("list_vms")) == "tools"
    assert workflow_nodes.route_after_agent(state("list_vms", "power_off_vm")) == "plan_action"
    assert workflow_nodes.route_after_agent(state()) == "save_session"


# ── HTTP routes ─────────────────────────────────────────────────────────────


def _events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def client(graph, monkeypatch):
    async def _graph():
        return graph
    monkeypatch.setattr(stream_routes.runtime, "graph", _graph)
    from app.main import app
    return TestClient(app)


def test_stream_emits_approval_required_then_approve_executes(client, mcp):
    events = _events(client.post("/stream", json={"session_id": "h1", "message": "power on web-01"}).text)
    types = [e["type"] for e in events]
    assert "approval_required" in types and types[-1] == "done"
    assert not any(e["type"] == "tool_call" and e["tool"] == "power_on_vm" for e in events)
    proposal = next(e for e in events if e["type"] == "approval_required")["proposal"]

    events = _events(client.post("/approve", json={
        "session_id": "h1", "action_id": proposal["action_id"], "decision": "approve", "approver": "ops"}).text)
    final = next(e for e in events if e["type"] == "final")
    assert final["content"].startswith("Done.")
    assert "llm_start" not in [e["type"] for e in events]
    assert len(mcp.write_calls()) == 1

    again = client.post("/approve", json={"session_id": "h1", "action_id": proposal["action_id"], "decision": "approve"})
    assert again.status_code == 409
    assert len(mcp.write_calls()) == 1


def test_approve_with_wrong_action_id_is_409(client, mcp):
    client.post("/stream", json={"session_id": "h2", "message": "power on web-01"})
    resp = client.post("/approve", json={"session_id": "h2", "action_id": "nope", "decision": "approve"})
    assert resp.status_code == 409
    assert mcp.write_calls() == []


def test_approve_without_pending_action_is_409(client, mcp):
    resp = client.post("/approve", json={"session_id": "never-used", "action_id": "x", "decision": "approve"})
    assert resp.status_code == 409


def test_read_only_requests_still_work(client, mcp, reads):
    events = _events(client.post("/stream", json={"session_id": "h3", "message": "list vms"}).text)
    types = [e["type"] for e in events]
    assert "tool_call" in types and "tool_result" in types and "final" in types
    assert "approval_required" not in types
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["status"] == "success" and result["data_count"] == 1
