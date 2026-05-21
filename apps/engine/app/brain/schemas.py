from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


BrainAction = Literal["tool", "answer_direct", "clarify", "blocked"]


class BrainPlanStep(BaseModel):
    id: int
    action: BrainAction
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_level: str = "read_only"
    purpose: str = ""


class BrainPlan(BaseModel):
    task_type: str
    reasoning_summary: str = ""
    steps: list[BrainPlanStep] = Field(default_factory=list)


class ValidationResult(BaseModel):
    allowed_steps: list[BrainPlanStep] = Field(default_factory=list)
    blocked_steps: list[BrainPlanStep] = Field(default_factory=list)
    requires_approval_steps: list[BrainPlanStep] = Field(default_factory=list)
    fallback_reason: str | None = None


class ReflectionResult(BaseModel):
    verdict: Literal["complete", "needs_more_tools", "needs_clarification", "blocked"] = "complete"
    reason: str = ""
    next_tool_suggestions: list[BrainPlanStep] = Field(default_factory=list)
    missing_clarification: str | None = None

