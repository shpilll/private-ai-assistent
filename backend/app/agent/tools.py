from collections.abc import Callable
from dataclasses import dataclass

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


@dataclass
class Tool:
    description: str
    arguments: type[BaseModel]
    execute: Callable

    def schema(self, name):
        return {"type": "function", "function": {"name": name, "description": self.description,
                "parameters": self.arguments.model_json_schema()}}


def registry(engine: Engine, embeddings: Embeddings):
    index = IndexStore(engine)

    def listing(model, view):
        def execute(args):
            with Session(engine) as db:
                rows = CoreService(db, model).list(args.offset, args.limit)
                return [view.model_validate(row).model_dump(mode="json") for row in rows]
        return execute

    return {
        "search_knowledge": Tool("Search indexed notes and documents for relevant passages and URLs.",
                                 Search, lambda a: retrieve(index, embeddings, a)),
        "get_tasks": Tool("List tasks with IDs, status and due dates.", Page, listing(models.Task, schemas.TaskView)),
        "get_projects": Tool("List projects with IDs.", Page, listing(models.Project, schemas.ProjectView)),
    }
