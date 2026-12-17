"""Execute a structured owner command and store its result in one transaction."""

import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.actions import (
    DIRECT_ACTIONS, DIRECT_COMMAND_ORIGIN, OWNER_PROPOSAL_ACTIONS, TRACKER_ACTIONS, CommandAction,
    ObjectResult, ObjectType, ProposePlanRevision,
)
from app.agent.models import AgentCommandReceipt
from app.approvals.service import ProposalService
from app.db.models import OperationAudit
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import acquire_core_lock
from app.policy import ExecutionContext


class CommandRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    request_id: UUID
    actions: Annotated[tuple[CommandAction, ...], Field(min_length=1, max_length=8)]


class ActionResult(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    operation: str
    object_type: ObjectType
    objects: tuple[ObjectResult, ...]


class ProposalActionResult(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    operation: Literal['propose_task', 'propose_task_deletion', 'update_goal', 'propose_memory_deletion',
                       'propose_plan_revision']
    object_type: Literal['proposal'] = 'proposal'
    proposal_id: UUID


class CommandReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    request_id: UUID
    results: tuple[ActionResult | ProposalActionResult, ...]


def _digest(request: CommandRequest) -> str:
    # Preserve Phase 4 normalization. Tracker patches and evidence distinguish
    # omitted fields from explicitly provided values, so hash their supplied fields.
    actions = [
        action.model_dump(mode='json', warnings='error', exclude_unset=action.operation in TRACKER_ACTIONS)
        for action in request.actions
    ]
    payload = json.dumps(actions, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(payload.encode('ascii')).hexdigest()


class CommandService:
    def __init__(self, session: Session):
        self.session = session

    def execute(self, request: CommandRequest, *, context: ExecutionContext) -> CommandReceipt:
        """Use an idle session. The command owns the transaction through commit."""
        if not isinstance(context, ExecutionContext) or context.origin is not DIRECT_COMMAND_ORIGIN:
            raise HTTPException(403, 'Owner execution is required')
        if not isinstance(request, CommandRequest):
            raise HTTPException(422, 'Use a validated command request')
        digest = _digest(request)
        try:
            with self.session.begin():
                acquire_core_lock(self.session)
                previous = self.session.get(AgentCommandReceipt, request.request_id, populate_existing=True)
                if previous is not None:
                    if previous.digest != digest:
                        raise HTTPException(409, 'Command ID was already used for different actions')
                    return CommandReceipt(request_id=request.request_id, results=previous.result)
                receipt = CommandReceipt(
                    request_id=request.request_id, results=tuple(self._apply(action, context) for action in request.actions),
                )
                self.session.add(AgentCommandReceipt(
                    request_id=receipt.request_id, digest=digest,
                    result=receipt.model_dump(mode='json', exclude_none=True)['results'],
                ))
                return receipt
        except RecordMissing:
            raise HTTPException(404, 'Command target does not exist') from None
        except InvalidReference:
            raise HTTPException(422, 'Linked record does not exist') from None
        except ValidationError:
            raise HTTPException(422, 'Invalid command fields') from None
        except SQLAlchemyError:
            # Do not let a driver exception expose input in SQL parameters.
            raise HTTPException(500, 'Command transaction failed') from None

    def _apply(self, action: CommandAction, context: ExecutionContext) -> ActionResult | ProposalActionResult:
        if type(action) is ProposePlanRevision:
            proposal = ProposalService(self.session).apply_plan_proposal(action, context=context)
            return ProposalActionResult(operation=action.operation, proposal_id=proposal.id)
        if type(action) is OWNER_PROPOSAL_ACTIONS.get(action.operation):
            proposal = ProposalService(self.session).apply_owner_proposal(action, context=context)
            return ProposalActionResult(operation=action.operation, proposal_id=proposal.id)
        entry = DIRECT_ACTIONS.get(action.operation)
        if entry is None or type(action) is not entry.schema:
            raise HTTPException(422, 'Unregistered command action')
        objects = entry.apply(self.session, action, context)
        if not entry.audited_by_domain:
            self.session.add_all(OperationAudit(
                request_id=context.request_id, origin=context.origin.value, actor_class='owner',
                operation=action.operation, object_type=entry.object_type, object_id=item.object_id, result='applied',
            ) for item in objects)
        return ActionResult(operation=action.operation, object_type=entry.object_type, objects=objects)
