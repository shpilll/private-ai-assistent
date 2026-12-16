from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db import models
from app.db.search import IndexStore
from app.knowledge import schemas
from app.knowledge.service import CoreService
from app.rag.providers import Embeddings
from app.rag.routes import SearchQuery
from app.rag.service import retrieve


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(0, ge=0)
    limit: int = Field(20, ge=1, le=50)


class Search(SearchQuery):
    model_config = ConfigDict(extra="forbid")


# Model tool results are a separate allowlist from the owner HTTP responses.
class TaskSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    status: schemas.TaskStatus
    due_date: date | None
    due_at: datetime | None


class ProjectSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    status: schemas.ProgressStatus


@dataclass
class Tool:
    description: str
    arguments: type[BaseModel]
    execute: Callable

    def schema(self, name):
        return {"type": "function", "function": {"name": name, "description": self.description,
                "parameters": self.arguments.model_json_schema()}}


class ToolIssue(Exception):
    """A fixed, safe status emitted by the backend while resolving a model call."""

    def __init__(self, status, code, message, **details):
        super().__init__(code)
        self.status = status
        self.data = {"code": code, "message": message, **details}


def registry(engine: Engine, embeddings: Embeddings):
    index = IndexStore(engine)

    def listing(model, view):
        def execute(args, *, budget=None):
            limit = min(args.limit, budget.max_tool_records) if budget is not None else args.limit
            with Session(engine) as db:
                rows = CoreService(db, model).list(args.offset, limit)
                return [view.model_validate(row).model_dump(mode="json") for row in rows]
        return execute

    def search(args, *, budget=None):
        if budget is None:
            return retrieve(index, embeddings, args)
        query = args.model_copy(update={"limit": min(args.limit, budget.max_tool_records)})
        return retrieve(index, embeddings, query,
                        embed=lambda inputs, **options: budget.embed(embeddings, inputs, **options))

    return {
        "search_knowledge": Tool("Search indexed notes and documents for relevant passages and URLs.",
                                 Search, search),
        "get_tasks": Tool("List task IDs, titles, statuses and deadlines.", Page, listing(models.Task, TaskSummary)),
        "get_projects": Tool("List project IDs, titles and statuses.", Page, listing(models.Project, ProjectSummary)),
    }
