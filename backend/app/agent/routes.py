import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import (
    BaseModel, ConfigDict, StrictBool, StringConstraints, TypeAdapter, ValidationError, ValidationInfo,
    field_validator, model_validator,
)
from sqlalchemy.orm import Session

from app.agent.commands import CommandReceipt, CommandRequest, CommandService
from app.agent.orchestrator import AssistantMode, assistant_events
from app.agent.service import run_agent
from app.agent.tools import registry
from app.db.confirmations import ConfirmationConflict, decide_deletion
from app.knowledge.routes import session_for_request
from app.policy import ExecutionContext
from app.security import owner_execution

router = APIRouter(prefix="/api/agent", tags=["agent"])
logger = logging.getLogger(__name__)
_legacy_message = TypeAdapter(Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)])


class AgentRequest(BaseModel):
    mode: AssistantMode | None = None
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

    @model_validator(mode="before")
    @classmethod
    def advanced_fields(cls, data):
        if isinstance(data, dict) and data.get("mode") is not None:
            extras = [{"type": "extra_forbidden", "loc": (key,), "input": None}
                      for key in data if key not in cls.model_fields]
            if extras:
                raise ValidationError.from_exception_data(cls.__name__, extras)
        return data

    @field_validator("message", mode="before")
    @classmethod
    def legacy_limit(cls, value, info: ValidationInfo):
        if info.data.get("mode") is None:
            return _legacy_message.validate_python(value)
        return value


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool


def advanced_error(code, message):
    return {"status": "error", "error": {"code": code, "message": message}, "tools": []}


def advanced_turn(data, state, context, *, history=(), stream=False):
    try:
        yield from assistant_events(
            data.message, state.ai.tool_caller, state.engine, state.ai.embeddings, history,
            mode=data.mode, context=context, stream=stream, limits=state.agent_limits,
        )
    except Exception:
        # Adapter exceptions may carry provider content or credentials.
        logger.error("Advanced assistant turn failed")
        yield "result", advanced_error("internal_error", "The assistant turn could not finish.")


@router.post("/run")
def run(data: AgentRequest, request: Request, response: Response,
        context: ExecutionContext = Depends(owner_execution)):
    if data.mode is not None:
        response.headers["Cache-Control"] = "no-store"
        events = advanced_turn(data, request.app.state, context)
        return next((value for kind, value in events if kind == "result"),
                    advanced_error("internal_error", "The assistant turn could not finish."))

    providers = request.app.state.ai
    tools = registry(request.app.state.engine, providers.embeddings)
    return run_agent(data.message, providers.tool_caller, tools)


@router.post("/commands", response_model=CommandReceipt, response_model_exclude_none=True)
def commands(data: CommandRequest, db: Session = Depends(session_for_request),
             context: ExecutionContext = Depends(owner_execution)):
    return CommandService(db).execute(data, context=context)


@router.post("/confirmations/{action_id}")
def decide(action_id: UUID, data: Decision, db: Session = Depends(session_for_request),
           context: ExecutionContext = Depends(owner_execution)):
    try:
        return decide_deletion(db, action_id, data.confirm, context=context)
    except ConfirmationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
