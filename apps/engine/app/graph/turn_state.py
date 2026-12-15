from langchain_core.messages import HumanMessage


def fresh_turn_state(
    *,
    session_id: str,
    message: str,
    provider: str = "gemini",
    model: str = "gemini-2.5-flash",
    allow_high_risk: bool = False,
    page_context: dict | None = None,
) -> dict[str, object]:
    """Input for a new turn.

    The checkpointer carries every field over from the previous turn on the
    same thread, so per-turn fields (especially the approval ones) are reset
    here. `messages` is appended to the history by its reducer.
    """
    return {
        "session_id": session_id,
        "user_message": message,
        "messages": [HumanMessage(content=message)],
        "provider": provider,
        "model": model,
        "allow_high_risk": allow_high_risk,
        "page_context": page_context,
        "final_answer": None,
        "answer_source": None,
        "error": None,
        "status": "thinking",
        "action_call": None,
        "proposal": None,
        "approval": None,
        "action_outcome": None,
        "action_reason": None,
        "action_result": None,
    }
