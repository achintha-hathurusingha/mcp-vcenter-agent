import json
import logging
from typing import Any
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage, AIMessage

from app.graph.state import AgentState
from app.llm.provider_factory import factory as llm_factory
from app.graph.actions import write_actions_enabled
from app.prompts.vcenter_admin import SYSTEM_PROMPT, WRITE_ACTIONS_PROMPT
from app.tools.registry import get_langchain_tools

logger = logging.getLogger(__name__)

async def agent_node(state: AgentState) -> dict[str, Any]:
    """Invoke the LLM with bound tools."""
    messages = state.get("messages", [])
    if not messages:
        user_msg = state.get("user_message", "")
        if user_msg:
            messages = [HumanMessage(content=user_msg)]
            
    # Add system prompt if not present
    if not any(isinstance(m, SystemMessage) for m in messages):
        system_prompt = SYSTEM_PROMPT
        if write_actions_enabled():
            system_prompt += WRITE_ACTIONS_PROMPT
        messages = [SystemMessage(content=system_prompt)] + messages

    provider = state.get("provider", "gemini")
    model = state.get("model", "gemini-2.5-flash")

    # Fallback to gemini if client fails
    client = llm_factory.get_client(provider)
    
    tools = get_langchain_tools()
    
    # Check if the client supports LangChain's ChatModels natively. 
    # Since we installed langchain-google-genai, etc., we can create the ChatModel instance directly
    chat_model = None
    if provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI
        import os
        api_key = os.getenv("GOOGLE_API_KEY")
        if api_key:
            chat_model = ChatGoogleGenerativeAI(model=model, google_api_key=api_key)
    elif provider == "openai":
        from langchain_openai import ChatOpenAI
        import os
        api_key = os.getenv("OPENAI_API_KEY")
        if api_key:
            chat_model = ChatOpenAI(model=model, openai_api_key=api_key)
            
    if not chat_model:
        # Fallback if no LLM configured:
        return {"messages": [AIMessage(content="LLM is not configured properly.")], "status": "done"}
        
    chat_model_with_tools = chat_model.bind_tools(tools)
    response = await chat_model_with_tools.ainvoke(messages)
    
    return {
        "messages": [response],
        "status": "streaming" if response.tool_calls else "done"
    }

async def save_session_node(state: AgentState) -> dict[str, Any]:
    """Persist the session title and metadata to Postgres."""
    from app.settings import get_settings
    import asyncpg
    
    try:
        dsn = get_settings().postgres_dsn
    except RuntimeError:  # DB_URL not set (local runs, tests): nothing to persist to
        return {}
    session_id = state.get("session_id")
    if not dsn or not session_id:
        return {}
        
    messages = state.get("messages", [])
    if not messages:
        return {}
        
    # Find the first user message for title, or generate one
    title = "New Session"
    for m in messages:
        if isinstance(m, HumanMessage):
            title = str(m.content)[:50] + ("..." if len(str(m.content)) > 50 else "")
            break
            
    try:
        conn = await asyncpg.connect(dsn)
        await conn.execute("""
            INSERT INTO sessions (id, title, message_count)
            VALUES ($1, $2, $3)
            ON CONFLICT (id) DO UPDATE 
            SET title = EXCLUDED.title,
                message_count = EXCLUDED.message_count,
                updated_at = CURRENT_TIMESTAMP
        """, session_id, title, len(messages))
        await conn.close()
    except Exception as e:
        logger.error(f"Failed to save session: {e}")
        
    return {}


# ── Approval-gated write actions ────────────────────────────────────────────
#
#   agent ──(write tool call)──> plan_action ──> approval_gate ──> execute_action
#                                     │                │                 │
#                                     └────────────────┴──> finish_action <┘ ──> save_session
#
# The model can only propose a write. plan_action resolves the exact VM and
# checks preconditions, approval_gate pauses the run with interrupt() until a
# person decides, and execute_action mints a signed single-use token only
# after approval. finish_action reports the outcome verbatim and ends the turn,
# so the model never paraphrases a result or chains a second change.

import time as _time

import structlog
from langgraph.types import interrupt

from app.graph import actions
from app.safety.approval_token import ApprovalError, sign_approval
from app.tools.mcp_client import execute_tool_via_mcp

audit = structlog.get_logger("audit")


def _last_ai_message(state: AgentState) -> AIMessage | None:
    for m in reversed(state.get("messages", []) or []):
        if isinstance(m, AIMessage):
            return m
        if isinstance(m, HumanMessage):
            return None
    return None


def route_after_agent(state: AgentState) -> str:
    """Send write-tool calls to the approval workflow, other calls to the ToolNode."""
    msg = _last_ai_message(state)
    calls = list(getattr(msg, "tool_calls", None) or [])
    if not calls:
        return "save_session"
    if any(c.get("name") in actions.SUPPORTED_ACTIONS for c in calls):
        return "plan_action"
    return "tools"


async def plan_action_node(state: AgentState) -> dict[str, Any]:
    """Resolve the VM and turn the model's write call into a proposal for a person."""
    msg = _last_ai_message(state)
    calls = list(getattr(msg, "tool_calls", None) or [])
    write_calls = [c for c in calls if c.get("name") in actions.SUPPORTED_ACTIONS]
    call = write_calls[0]
    action_call = {"id": call.get("id"), "name": call["name"]}

    # Every other call in this step is answered without running, so the
    # message history stays valid and only one change is ever pending.
    skipped = [
        ToolMessage(
            tool_call_id=c.get("id"),
            name=c.get("name"),
            content=json.dumps({
                "ok": False,
                "error_code": "SKIPPED",
                "message": "Not run: a change is waiting for approval. Ask again after it is decided.",
            }),
        )
        for c in calls
        if c is not call
    ]

    def fail(reason: str) -> dict[str, Any]:
        return {
            "messages": skipped,
            "action_call": action_call,
            "proposal": None,
            "action_outcome": "precondition_failed",
            "action_reason": reason,
            "status": "running_tool",
        }

    if not actions.write_actions_enabled():
        return fail("Write actions are turned off on this console (ENABLE_WRITE_ACTIONS is false).")

    args, reason = actions.normalize_action_args(call["name"], call.get("args"))
    if args is None:
        return fail(reason or "The request could not be prepared.")

    lookup = await execute_tool_via_mcp("get_vm_details", {"name": args["vm_name"]})
    proposal, reason = actions.build_proposal(
        action={"tool": call["name"], "args": args},
        vm_lookup=lookup,
        session_id=state.get("session_id", ""),
    )
    if proposal is None:
        return fail(reason or "The request could not be prepared.")

    audit.info("audit_action_proposed", action_id=proposal["action_id"], session_id=proposal["session_id"],
               tool=proposal["tool"], args=proposal["args"])
    return {
        "messages": skipped,
        "action_call": action_call,
        "proposal": proposal,
        "action_outcome": None,
        "action_reason": None,
        "status": "awaiting_approval",
    }


async def approval_gate_node(state: AgentState) -> dict[str, Any]:
    """Pause until a person approves or rejects.

    interrupt() checkpoints the run and ends the stream; only POST /approve
    resumes it. This node re-runs from the top on resume, so nothing with side
    effects happens before interrupt().
    """
    proposal = state.get("proposal") or {}
    decision = interrupt(proposal)

    if not isinstance(decision, dict) or decision.get("action_id") != proposal.get("action_id"):
        return {"action_outcome": "rejected", "approval": {"decision": "invalid"}}

    approved = decision.get("decision") == "approve"
    if approved and _time.time() > float(proposal.get("expires_at", 0)):
        audit.info("audit_action_expired", action_id=proposal.get("action_id"), tool=proposal.get("tool"))
        return {"action_outcome": "expired", "approval": decision}

    audit.info(
        "audit_action_decision",
        action_id=proposal.get("action_id"),
        session_id=proposal.get("session_id"),
        tool=proposal.get("tool"),
        args=proposal.get("args"),
        decision=decision.get("decision"),
        approver=decision.get("approver"),
    )
    if not approved:
        return {"action_outcome": "rejected", "approval": decision}
    return {"approval": decision, "status": "running_tool"}


async def execute_action_node(state: AgentState) -> dict[str, Any]:
    """Run an approved action. The token is minted here, after the decision, never earlier."""
    proposal = state.get("proposal") or {}
    approval = state.get("approval") or {}
    try:
        token = sign_approval(
            action_id=proposal["action_id"],
            tool=proposal["tool"],
            args=proposal["args"],
            session_id=proposal.get("session_id", ""),
            approver=str(approval.get("approver") or "console-user"),
        )
    except ApprovalError as exc:
        result = {"status": "error", "tool": proposal.get("tool"), "summary": str(exc)}
    else:
        result = await execute_tool_via_mcp(proposal["tool"], proposal["args"], approval_token=token)

    audit.info(
        "audit_action_result",
        action_id=proposal.get("action_id"),
        tool=proposal.get("tool"),
        status=result.get("status"),
        summary=str(result.get("summary", ""))[:200],
    )
    return {"action_outcome": "executed", "action_result": result, "status": "streaming"}


async def finish_action_node(state: AgentState) -> dict[str, Any]:
    """Answer the write call and end the turn with a verbatim report."""
    call = state.get("action_call") or {}
    outcome = state.get("action_outcome") or "unknown"
    proposal = state.get("proposal")
    result = state.get("action_result")
    answer = actions.format_action_answer(outcome, proposal, result, state.get("action_reason"))
    tool_payload = {
        "outcome": outcome,
        "ok": outcome == "executed" and (result or {}).get("status") == "success",
        "message": answer,
    }
    return {
        "messages": [
            ToolMessage(tool_call_id=call.get("id"), name=call.get("name"), content=json.dumps(tool_payload)),
            AIMessage(content=answer),
        ],
        "final_answer": answer,
        "answer_source": "action",
        "status": "done",
    }
