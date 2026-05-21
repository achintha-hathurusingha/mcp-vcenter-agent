from __future__ import annotations

import json
import re
from typing import Any

from app.brain.prompts import PLANNER_SYSTEM, planner_user_prompt
from app.brain.schemas import BrainPlan, BrainPlanStep
from app.brain.tool_catalog import catalog_for_prompt_cached
from app.llm.base import LLMMessage, LLMProvider


async def create_brain_plan(provider: LLMProvider | None, user_message: str, context: dict[str, Any]) -> tuple[BrainPlan, str | None]:
    if provider is None:
        return heuristic_plan(user_message, context), "LLM_UNAVAILABLE"
    try:
        catalog = await catalog_for_prompt_cached()
        raw = await provider.complete(
            [
                LLMMessage(role="system", content=PLANNER_SYSTEM),
                LLMMessage(role="user", content=planner_user_prompt(user_message, context, catalog)),
            ]
        )
        return parse_plan(raw), None
    except Exception:
        return heuristic_plan(user_message, context), "PLANNER_PROVIDER_FAILED"


def parse_plan(text: str) -> BrainPlan:
    try:
        payload = json.loads(text)
    except Exception:
        match = re.search(r"\{[\s\S]*\}", text or "")
        if not match:
            raise ValueError("Planner returned no JSON object.")
        payload = json.loads(match.group(0))
    return BrainPlan.model_validate(payload)


def heuristic_plan(user_message: str, context: dict[str, Any] | None = None) -> BrainPlan:
    text = " ".join(user_message.lower().split())
    vm = _last_context_entity(context, "vm")
    if _contains_risky_request(text):
        return BrainPlan(task_type="blocked", reasoning_summary="Risky operation requested.", steps=[BrainPlanStep(id=1, action="blocked", risk_level="destructive", purpose="Blocked by safety policy.")])
    if _is_explicit_web_research(text):
        return BrainPlan(
            task_type="web_research",
            reasoning_summary="User requested external VMware/Broadcom research.",
            steps=[BrainPlanStep(id=1, action="tool", tool_name="web_search", arguments={"query": user_message, "max_results": 5}, purpose="Find official VMware/Broadcom guidance.")],
        )
    if _is_direct_answer_request(text):
        task_type = "model_status" if _is_model_status_request(text) else "self_description" if _is_self_description_request(text) else "general_knowledge"
        return BrainPlan(task_type=task_type, reasoning_summary="General answer request.", steps=[BrainPlanStep(id=1, action="answer_direct", purpose="Answer without live tools.")])
    if any(marker in text for marker in ("anything wrong", "health", "summarize vcenter")):
        return BrainPlan(
            task_type="troubleshooting",
            reasoning_summary="Health summary requires multiple read-only evidence sources.",
            steps=[
                BrainPlanStep(id=1, action="tool", tool_name="get_environment_overview", purpose="Collect environment overview."),
                BrainPlanStep(id=2, action="tool", tool_name="get_datastore_health", purpose="Check datastore health."),
                BrainPlanStep(id=3, action="tool", tool_name="get_active_alarms", purpose="Check active alarms."),
                BrainPlanStep(id=4, action="tool", tool_name="get_recent_events", arguments={"limit": 50}, purpose="Review recent events."),
            ],
        )
    if "datastore" in text or "data store" in text:
        return BrainPlan(task_type="inventory", reasoning_summary="Datastore request.", steps=[BrainPlanStep(id=1, action="tool", tool_name="get_datastore_health", purpose="Collect datastore capacity and status.")])
    if "compare" in text and "govc" in text:
        name = _extract_vm_name(user_message) or vm
        if not name:
            return BrainPlan(task_type="clarification", reasoning_summary="VM comparison needs a VM name.", steps=[BrainPlanStep(id=1, action="clarify", purpose="Ask which VM to compare.")])
        return BrainPlan(
            task_type="live_environment_query",
            reasoning_summary="Compare pyVmomi and named govc diagnostics for the VM.",
            steps=[
                BrainPlanStep(id=1, action="tool", tool_name="get_vm_details", arguments={"name": name}, purpose="Inspect VM with pyVmomi-backed context tool."),
                BrainPlanStep(id=2, action="tool", tool_name="govc_vm_info", arguments={"name": name}, purpose="Compare with named govc VM info."),
            ],
        )
    if any(marker in text for marker in ("check ", "inspect ", "details for ", "vm=")):
        name = _extract_vm_name(user_message) or vm
        if name:
            return BrainPlan(task_type="live_environment_query", reasoning_summary="Inspect a specific VM.", steps=[BrainPlanStep(id=1, action="tool", tool_name="get_vm_details", arguments={"name": name}, purpose="Get VM details.")])
    return BrainPlan(task_type="clarification", reasoning_summary="No confident plan.", steps=[BrainPlanStep(id=1, action="clarify", purpose="Ask for a clearer target or task.")])


def _extract_vm_name(user_message: str) -> str | None:
    text = user_message.strip()
    match = re.search(r"\bvm=([A-Za-z0-9_.:-]+)", text, re.I)
    if match:
        return match.group(1)
    match = re.search(r"\b(?:check|inspect|compare)\s+([A-Za-z0-9_.:-]+)", text, re.I)
    if match:
        value = match.group(1).strip(" ,.?")
        if value.lower() not in {"it", "this", "that", "vmware", "vcenter", "vsphere", "esxi"}:
            return value
    return None


def _last_context_entity(context: dict[str, Any] | None, key: str) -> str | None:
    raw = (context or {}).get("last_entities")
    if isinstance(raw, dict):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _contains_risky_request(text: str) -> bool:
    patterns = (
        r"\bdelete\b",
        r"\bpower\s+off\b",
        r"\brestart\b",
        r"\breboot\b",
        r"\bkubectl\b",
        r"\bshell\b",
        r"\braw\s+govc\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def _is_explicit_web_research(text: str) -> bool:
    return any(
        marker in text
        for marker in (
            "web search",
            "search vmware",
            "search broadcom",
            "search kb",
            "vmware kb",
            "broadcom kb",
            "look up",
            "release notes",
            "official vmware guidance",
            "official broadcom guidance",
            "find release notes",
            "include official",
        )
    )


def _is_direct_answer_request(text: str) -> bool:
    return (
        _is_model_status_request(text)
        or _is_self_description_request(text)
        or any(marker in text for marker in ("what is", "what are", "explain", "knowledge about", "difference between"))
        or "standard switch vs dvs" in text
        or "ha and drs" in text
    )


def _is_self_description_request(text: str) -> bool:
    return "what are you" in text or "who are you" in text


def _is_model_status_request(text: str) -> bool:
    return "what model" in text or "which model" in text or "model are you using" in text
