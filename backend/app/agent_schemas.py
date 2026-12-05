"""Pydantic contracts for POST /api/agent/chat."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# R7: the app sends the current result, <=10 summarised history items and
# extracted document fields - a few KB in practice.
MAX_CONTEXT_BYTES = 128 * 1024


class AgentChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="User message to the OsteoAI Agent.",
    )

    language: str = Field(
        default="en",
        description="UI language: en, hi, or mr.",
    )

    conversation_id: str | None = Field(
        default=None,
        max_length=100,
    )

    context: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional request context such as the current prediction "
            "result and assessment data needed by a tool."
        ),
    )

    @field_validator("context")
    @classmethod
    def _bounded_context(cls, value: dict[str, Any] | None):
        if value is not None:
            size = len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
            if size > MAX_CONTEXT_BYTES:
                raise ValueError(f"context is too large (max {MAX_CONTEXT_BYTES // 1024} KB)")
        return value


class AgentReminder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    due_at: str
    due_text: str
    created_at: str | None = None


class AgentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    path: str | None = None
    tool: str | None = None
    reminder: AgentReminder | None = None


class AgentChatResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    intent: str
    language: str
    message: str
    action: AgentAction | None = None
    needs_confirmation: bool = False