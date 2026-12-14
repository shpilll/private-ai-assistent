"""Owner routes for editable drafts, plan proposals, plan history, and closure."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.approvals.schemas import ProposalView
from app.approvals.service import ProposalService
from app.knowledge.routes import session_for_request
from app.planning.schemas import (
    AdaptationRequest, DraftReplacement, NewDraftRequest, PlanConflicts, PlanProposalRequest, PlanView,
    RevisionNumber, RevisionSummary,
)
from app.planning.service import PlanService
from app.policy import ExecutionContext
from app.scheduling.routes import IfMatch
from app.scheduling.schemas import LocalDate
from app.security import owner_execution


router = APIRouter(prefix='/api/plans', tags=['daily plans'])
Owner = Annotated[ExecutionContext, Depends(owner_execution)]
Database = Annotated[Session, Depends(session_for_request)]


@router.post('/{local_date}/draft', status_code=201)
def create_draft(local_date: LocalDate, response: Response, context: Owner, session: Database,
                 data: NewDraftRequest | None = None) -> PlanView:
    with session.begin():
        view, response.headers['ETag'] = PlanService(session).generate_draft(local_date, context=context)
    return view


@router.get('/{local_date}')
def get_active(local_date: LocalDate, response: Response, context: Owner, session: Database) -> PlanView:
    view, response.headers['ETag'] = PlanService(session).get_active(local_date, context=context)
    return view


@router.get('/{local_date}/revisions')
def list_revisions(local_date: LocalDate, context: Owner, session: Database) -> list[RevisionSummary]:
    return PlanService(session).list_revisions(local_date, context=context)


@router.get('/{local_date}/revisions/{revision}')
def get_revision(local_date: LocalDate, revision: RevisionNumber, response: Response, context: Owner,
                 session: Database) -> PlanView:
    view, response.headers['ETag'] = PlanService(session).get_revision(local_date, revision, context=context)
    return view


@router.patch('/{local_date}/revisions/{revision}')
def replace_draft(local_date: LocalDate, revision: RevisionNumber, data: DraftReplacement, response: Response,
                  context: Owner, session: Database, if_match: IfMatch) -> PlanView:
    with session.begin():
        view, response.headers['ETag'] = PlanService(session).replace_draft(
            local_date, revision, data, context=context, if_match=if_match,
        )
    return view


@router.post('/{local_date}/revisions/{revision}/proposal', status_code=201)
def propose_activation(local_date: LocalDate, revision: RevisionNumber, data: PlanProposalRequest,
                       context: Owner, session: Database, if_match: IfMatch) -> ProposalView:
    return ProposalService(session).propose_plan(
        local_date, revision, context=context, if_match=if_match, reason=data.reason,
    )


@router.post('/{local_date}/adaptation', status_code=201)
def propose_adaptation(local_date: LocalDate, data: AdaptationRequest, context: Owner, session: Database) -> ProposalView:
    items = None if data.items is None else DraftReplacement(items=data.items)
    return ProposalService(session).propose_adaptation(local_date, context=context, reason=data.reason, items=items)


@router.get('/{local_date}/conflicts')
def conflicts(local_date: LocalDate, context: Owner, session: Database) -> PlanConflicts:
    return PlanService(session).conflicts(local_date, context=context)


@router.post('/{local_date}/revisions/{revision}/close')
def close(local_date: LocalDate, revision: RevisionNumber, response: Response, context: Owner, session: Database,
          if_match: IfMatch, data: NewDraftRequest | None = None) -> PlanView:
    with session.begin():
        view, response.headers['ETag'] = PlanService(session).close(
            local_date, revision, context=context, if_match=if_match,
        )
    return view
