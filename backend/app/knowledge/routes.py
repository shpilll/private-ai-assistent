from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.db import models
from app.db.records import Records
from app.knowledge import schemas
from app.knowledge.service import CoreService, acquire_core_lock, resource_etag
from app.policy import ExecutionContext
from app.security import owner_execution


def session_for_request(request: Request):
    with Session(request.app.state.engine, expire_on_commit=False) as session:
        yield session


def crud_router(path, model, input_schema, output_schema, patch_schema):
    routes = APIRouter(prefix=f"/{path}", tags=[path])

    def repository(request: Request, session: Session = Depends(session_for_request)):
        if model is models.Note and request.method in {"POST", "PATCH", "DELETE"}:
            acquire_core_lock(session)
        return CoreService(session, model) if model in models.CORE_MODELS else Records(session, model)

    def single_if_match(request: Request, if_match: str | None = Header(None)) -> str | None:
        if model in models.CORE_MODELS and len(request.headers.getlist("if-match")) > 1:
            raise HTTPException(412, "Supply one exact strong ETag in If-Match")
        return if_match

    @routes.get("", response_model=list[output_schema])
    def list_records(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                     records: Records = Depends(repository)):
        return records.list(offset, limit)

    @routes.post("", response_model=output_schema, status_code=201)
    def create_record(data: input_schema, context: ExecutionContext = Depends(owner_execution),
                      records: Records = Depends(repository)):
        if model in models.CORE_MODELS:
            return records.create(data.model_dump(), context=context)
        return records.create(data.model_dump())

    @routes.get("/{record_id}", response_model=output_schema)
    def get_record(record_id: schemas.LinkId, response: Response, records: Records = Depends(repository)):
        row = records.get(record_id)
        if model in models.CORE_MODELS:
            response.headers["ETag"] = resource_etag(row)
        return row

    @routes.patch("/{record_id}", response_model=output_schema)
    def update_record(record_id: schemas.LinkId, data: patch_schema,
                      if_match: str | None = Depends(single_if_match),
                      context: ExecutionContext = Depends(owner_execution), records: Records = Depends(repository)):
        if model in models.CORE_MODELS:
            return records.update(record_id, data, context=context, if_match=if_match)
        return records.update(record_id, data)

    @routes.delete("/{record_id}", status_code=204)
    def delete_record(record_id: schemas.LinkId, if_match: str | None = Depends(single_if_match),
                      context: ExecutionContext = Depends(owner_execution),
                      records: Records = Depends(repository)) -> Response:
        if model in models.CORE_MODELS:
            records.delete(record_id, context=context, if_match=if_match)
        else:
            records.delete(record_id)
        return Response(status_code=204)

    return routes


router = APIRouter(prefix="/api")
router.include_router(crud_router("categories", models.Category, schemas.CategoryInput,
                                schemas.CategoryView, schemas.CategoryPatch))
router.include_router(crud_router("projects", models.Project, schemas.ProjectInput,
                                schemas.ProjectView, schemas.ProjectPatch))
router.include_router(crud_router("goals", models.Goal, schemas.GoalInput,
                                schemas.GoalView, schemas.GoalPatch))
router.include_router(crud_router("tasks", models.Task, schemas.TaskInput,
                                schemas.TaskView, schemas.TaskPatch))
router.include_router(crud_router("notes", models.Note, schemas.NoteInput,
                                schemas.NoteView, schemas.NotePatch))
