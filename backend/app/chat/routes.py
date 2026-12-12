import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.agent.routes import AgentRequest
from app.agent.service import agent_events
from app.agent.tools import registry
from app.db.chat import ChatStore
from app.db.records import RecordMissing
from app.knowledge.routes import session_for_request
from app.rag.providers import ProviderError

router = APIRouter(prefix="/api/chats", tags=["chat"])
logger = logging.getLogger(__name__)


class ChatRequest(AgentRequest):
    request_id: UUID


@router.post("", status_code=201)
def create(db: Session = Depends(session_for_request)):
    return ChatStore(db).create()


@router.get("")
def conversations(db: Session = Depends(session_for_request)):
    return ChatStore(db).conversations()


@router.get("/{chat_id}")
def history(chat_id: UUID, db: Session = Depends(session_for_request)):
    return ChatStore(db).history(chat_id)


def line(kind, data):
    return json.dumps({"type": kind, "data": data}, ensure_ascii=False) + "\n"


def stream_turn(engine, ai, chat_id, data):
    try:
        with Session(engine) as db:
            store = ChatStore(db)
            store.get(chat_id)
            previous = store.replay(chat_id, data.request_id)
            replay = None
            if previous is not None:
                if previous.prompt != data.message:
                    raise ValueError("Этот запрос уже использован для другого сообщения.")
                replay = store.view(previous)
            else:
                context = store.context(chat_id)
        if replay is not None:
            yield line("done", replay)
            return

        tools = registry(engine, ai.embeddings)
        for kind, value in agent_events(data.message, ai.tool_caller, tools, context, stream=True):
            if kind == "result":
                turn = {"request_id": str(data.request_id), "prompt": data.message, **value}
                yield line("done", turn)
            else:
                yield line(kind, value)
    except RecordMissing:
        yield line("error", "Диалог не найден.")
    except (ProviderError, ValueError) as exc:
        yield line("error", str(exc))
    except Exception:
        logger.exception("Chat turn failed")
        yield line("error", "Не удалось завершить сообщение.")


@router.post(
    "/{chat_id}/messages",
    response_class=StreamingResponse,
    responses={200: {
        "description": "One JSON event per line. The stream ends with done or error.",
        "content": {"application/x-ndjson": {"schema": {"type": "string"}}},
    }},
)
def message(chat_id: UUID, data: ChatRequest, request: Request):
    """Stream a transient read-only reply or replay a matching stored legacy turn."""
    events = stream_turn(request.app.state.engine, request.app.state.ai, chat_id, data)
    return StreamingResponse(events, media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
