"""POST /api/agent/chat for the OsteoAI Agent foundation."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.agent.service import handle_message, handle_message_stream
from app.agent_schemas import AgentChatRequest, AgentChatResponse
from app.security import generic_error_detail, log_internal_error


router = APIRouter(
    prefix="/api/agent",
    tags=["agent"],
)


@router.post(
    "/chat",
    response_model=AgentChatResponse,
)
def chat(payload: AgentChatRequest) -> AgentChatResponse:
    try:
        result = handle_message(
            message=payload.message,
            language=payload.language,
            conversation_id=payload.conversation_id,
            context=payload.context,
        )

        return AgentChatResponse(**result)

    except Exception as exc:
        ref = log_internal_error("agent.chat", exc)
        raise HTTPException(
            status_code=500,
            detail=generic_error_detail("Agent request failed.", ref),
        ) from exc


@router.post("/chat/stream")
def chat_stream(payload: AgentChatRequest) -> StreamingResponse:
    """Same as /chat, but streams newline-delimited JSON events."""

    def events():
        try:
            for event in handle_message_stream(
                message=payload.message,
                language=payload.language,
                conversation_id=payload.conversation_id,
                context=payload.context,
            ):
                yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception as exc:  # stream already started; report in-band
            ref = log_internal_error("agent.chat_stream", exc)
            yield json.dumps(
                {"type": "error", "detail": generic_error_detail("Agent request failed.", ref)}
            ) + "\n"

    return StreamingResponse(events(), media_type="application/x-ndjson")
