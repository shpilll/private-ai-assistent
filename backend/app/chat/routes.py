import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.agent.routes import AgentRequest, advanced_error, advanced_turn
from app.agent.service import agent_events
from app.agent.tools import registry
from app.db.chat import ChatStore
from app.db.records import RecordMissing
from app.knowledge.routes import session_for_request
from app.policy import ExecutionContext
from app.rag.providers import ProviderError
from app.security import owner_execution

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


def stream_advanced_turn(state, chat_id, data, context):
    request_id = str(data.request_id)
    try:
        with Session(state.engine) as db:
            ChatStore(db).get(chat_id)
        store = state.agent_context
        snapshot = store.begin(chat_id)
        for kind, value in advanced_turn(data, state, context, history=snapshot, stream=True):
            if kind != "result":
                yield line(kind, value)
                continue
            status = value["status"]
            if status == "answer":
                store.append(snapshot, data.message, value["answer"])
            yield line(status, {"request_id": request_id, **value})
            return
    except RecordMissing:
        yield line("error", {"request_id": request_id, **advanced_error("chat_not_found", "Диалог не найден.")})
        return
    except Exception:
        logger.error("Advanced chat turn failed")
    else:
        logger.error("Advanced chat turn had no result")
    error = advanced_error("internal_error", "The assistant turn could not finish.")
    yield line("error", {"request_id": request_id, **error})


@router.delete("/{chat_id}/context", status_code=204)
def clear_context(chat_id: UUID, request: Request, db: Session = Depends(session_for_request),
                  context: ExecutionContext = Depends(owner_execution)):
    ChatStore(db).get(chat_id)
    request.app.state.agent_context.clear(chat_id)
    return Response(status_code=204)


@router.post(
    "/{chat_id}/messages",
    response_class=StreamingResponse,
    responses={200: {
        "description": "Legacy streams end with done or error. With a mode, the terminal event is "
                       "answer, preview, clarification, or error.",
        "content": {"application/x-ndjson": {"schema": {"type": "string"}}},
    }},
)
def message(chat_id: UUID, data: ChatRequest, request: Request, context: ExecutionContext = Depends(owner_execution)):
    """Stream an assistant turn. Requests without a mode can replay a stored legacy turn."""
    state = request.app.state
    if data.mode is None:
        events = stream_turn(state.engine, state.ai, chat_id, data)
    else:
        events = stream_advanced_turn(state, chat_id, data, context)
    return StreamingResponse(events, media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
