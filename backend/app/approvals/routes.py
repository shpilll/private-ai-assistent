from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.approvals.schemas import Decision, DecisionInput, ProposalView
from app.approvals.service import ProposalService
from app.knowledge.routes import session_for_request
from app.policy import ExecutionContext
from app.security import owner_execution

router = APIRouter(prefix="/api/proposals", tags=["proposals"])
_DECISION_CONFLICT = {
    409: {"model": ProposalView, "description": "Proposal cannot take this decision"},
    412: {"description": "Reviewed proposal ETag does not match"},
}


def proposals(session: Session = Depends(session_for_request)) -> ProposalService:
    return ProposalService(session)


@router.get("", response_model=list[ProposalView])
def list_proposals(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                   context: ExecutionContext = Depends(owner_execution),
                   service: ProposalService = Depends(proposals)):
    return service.list(context=context, offset=offset, limit=limit)


@router.get("/{proposal_id}", response_model=ProposalView)
def get_proposal(proposal_id: UUID, response: Response, context: ExecutionContext = Depends(owner_execution),
                 service: ProposalService = Depends(proposals)):
    view, etag = service.get_for_review(proposal_id, context=context)
    response.headers["Cache-Control"] = "no-store"
    if etag is not None:
        response.headers["ETag"] = etag
    return view


def _review_precondition(request: Request, if_match: str | None = Header(default=None)) -> str | None:
    if len(request.headers.getlist("if-match")) > 1:
        raise HTTPException(412, "Supply one exact strong ETag in If-Match")
    return if_match


@router.post("/{proposal_id}/approve", response_model=ProposalView, responses=_DECISION_CONFLICT)
def approve_proposal(proposal_id: UUID, data: DecisionInput | None = None,
                     context: ExecutionContext = Depends(owner_execution),
                     service: ProposalService = Depends(proposals),
                     if_match: str | None = Depends(_review_precondition)):
    return _decision_response(service.decide(proposal_id, Decision.APPROVE, context=context, if_match=if_match),
                              "approved")


@router.post("/{proposal_id}/reject", response_model=ProposalView, responses=_DECISION_CONFLICT)
def reject_proposal(proposal_id: UUID, data: DecisionInput | None = None,
                    context: ExecutionContext = Depends(owner_execution),
                    service: ProposalService = Depends(proposals),
                    if_match: str | None = Depends(_review_precondition)):
    return _decision_response(service.decide(proposal_id, Decision.REJECT, context=context, if_match=if_match),
                              "rejected")


def _decision_response(view: ProposalView, success: str):
    if view.status == success:
        return view
    return JSONResponse(status_code=409, content=view.model_dump(mode="json"))
