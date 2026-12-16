"""Authenticated owner routes for explicit memory and reviewed Note versions."""

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.actions import SaveMemory, SaveNote, UpdateMemory, UpdateNote
from app.agent.commands import CommandReceipt, CommandRequest, CommandService
from app.knowledge.routes import session_for_request
from app.knowledge.schemas import LinkId
from app.memory.schemas import MemoryKind, MemorySummary, MemoryView, NoteVersionView
from app.memory.service import MemoryService
from app.policy import ExecutionContext
from app.security import owner_execution


router = APIRouter(prefix="/api/memory", tags=["memory"])


@router.post("/commands", response_model=CommandReceipt, response_model_exclude_none=True)
def commands(request: CommandRequest, db: Session = Depends(session_for_request),
             context: ExecutionContext = Depends(owner_execution)):
    if any(not isinstance(action, (SaveMemory, UpdateMemory, SaveNote, UpdateNote)) for action in request.actions):
        raise HTTPException(422, "Use memory or Note actions on this route")
    return CommandService(db).execute(request, context=context)


@router.get("", response_model=list[MemorySummary])
def list_memory(kind: MemoryKind | None = None, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                db: Session = Depends(session_for_request), context: ExecutionContext = Depends(owner_execution)):
    return MemoryService(db).list(context=context, offset=offset, limit=limit, kind=kind)


@router.get("/notes/{note_id}", response_model=NoteVersionView)
def get_note(note_id: LinkId, response: Response, db: Session = Depends(session_for_request),
             context: ExecutionContext = Depends(owner_execution)):
    view, etag = MemoryService(db).get_note(note_id, context=context)
    response.headers["ETag"] = etag
    return view


@router.get("/{target_id}", response_model=MemoryView)
def get_memory(target_id: LinkId, response: Response, db: Session = Depends(session_for_request),
               context: ExecutionContext = Depends(owner_execution)):
    view, etag = MemoryService(db).get(target_id, context=context)
    response.headers["ETag"] = etag
    return view


@router.delete("/{target_id}", status_code=204)
def delete_memory(request: Request, target_id: LinkId, if_match: str | None = Header(None),
                  db: Session = Depends(session_for_request), context: ExecutionContext = Depends(owner_execution)):
    if len(request.headers.getlist("if-match")) != 1:
        raise HTTPException(412, "Supply one exact strong ETag in If-Match")
    try:
        with db.begin():
            MemoryService(db).apply_delete(target_id, context=context, if_match=if_match)
    except SQLAlchemyError:
        raise HTTPException(500, "Memory transaction failed") from None
    return Response(status_code=204)
