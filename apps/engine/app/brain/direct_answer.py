from __future__ import annotations

from app.brain.prompts import DIRECT_ANSWER_SYSTEM
from app.brain.schemas import BrainPlan
from app.graph.reporting import _general_knowledge_answer
from app.llm.base import LLMMessage, LLMProvider


def direct_answer(plan: BrainPlan, user_message: str) -> str:
    if plan.task_type == "blocked":
        return "This request is blocked by the safety policy. No action was taken."
    if plan.task_type == "clarification":
        return "I need a more specific VM, host, datastore, alarm, or documentation topic before I can continue. No action was taken."
    if plan.task_type == "general_knowledge":
        return f"{_general_knowledge_answer(user_message)}\n\nNo action was taken."
    return "I need more information before I can continue. No action was taken."


async def create_direct_answer(provider: LLMProvider | None, plan: BrainPlan, user_message: str) -> tuple[str, bool]:
    if provider is None or plan.task_type not in {"general_knowledge", "self_description", "model_status"}:
        return direct_answer(plan, user_message), False
    try:
        answer = await provider.complete(
            [
                LLMMessage(role="system", content=DIRECT_ANSWER_SYSTEM),
                LLMMessage(role="user", content=user_message),
            ]
        )
    except Exception:
        return direct_answer(plan, user_message), False
    answer = (answer or "").strip()
    if not answer:
        return direct_answer(plan, user_message), False
    if "no action was taken" not in answer.lower():
        answer = f"{answer}\n\nNo action was taken."
    return answer, True
