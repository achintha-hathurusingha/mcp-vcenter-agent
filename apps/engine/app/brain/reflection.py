from __future__ import annotations

import json
import re
from typing import Any

from app.brain.prompts import REFLECTION_SYSTEM, reflection_user_prompt
from app.brain.schemas import BrainPlan, BrainPlanStep, ReflectionResult
from app.llm.base import LLMMessage, LLMProvider


async def reflect_on_results(provider: LLMProvider | None, user_message: str, plan: BrainPlan, tool_responses: list[dict[str, Any]]) -> ReflectionResult:
    if provider is None or not tool_responses:
        return ReflectionResult(verdict="complete", reason="No reflection provider or no tool results.")
    try:
        raw = await provider.complete(
            [
                LLMMessage(role="system", content=REFLECTION_SYSTEM),
                LLMMessage(role="user", content=reflection_user_prompt(user_message, plan.model_dump(), _compact(tool_responses))),
            ]
        )
        return _parse(raw)
    except Exception:
        return ReflectionResult(verdict="complete", reason="Reflection unavailable; continue to report.")


def _parse(text: str) -> ReflectionResult:
    try:
        payload = json.loads(text)
    except Exception:
        match = re.search(r"\{[\s\S]*\}", text or "")
        if not match:
            return ReflectionResult(verdict="complete", reason="Reflection returned no JSON.")
        payload = json.loads(match.group(0))
    result = ReflectionResult.model_validate(payload)
    if result.verdict == "needs_more_tools":
        result.next_tool_suggestions = [
            step for step in result.next_tool_suggestions if isinstance(step, BrainPlanStep)
        ][:4]
    return result


def _compact(tool_responses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compacted = []
    for item in tool_responses:
        response = item.get("response")
        compacted.append(
            {
                "tool_name": item.get("tool_name"),
                "ok": response.get("ok", True) if isinstance(response, dict) else True,
                "summary": str(response)[:1200],
            }
        )
    return compacted
