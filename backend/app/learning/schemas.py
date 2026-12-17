"""Owner learning writes and persisted views."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.knowledge.schemas import LinkId
from app.scheduling.schemas import LocalDate


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r'^[^\x00]*$')]
Description = Annotated[str, Field(max_length=4000, pattern=r'^[^\x00]*$')]
Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000, pattern=r'^[^\x00]*$')]
Position = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
LinkIds = Annotated[list[Annotated[LinkId, Field(strict=True)]], Field(max_length=50)]
RoadmapStatus = Literal['draft', 'active', 'archived']


class LearningPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: Title | None = None
    description: Description | None = None

    @model_validator(mode='after')
    def require_nonnull_values(self):
        for name in self.model_fields_set - {'description', 'parent_id', 'next_review_on'}:
            if getattr(self, name) is None:
                raise ValueError(f'{name} cannot be null')
        return self


class RoadmapPatch(LearningPatch):
    category_id: LinkId | None = None
    learning_goal: Goal | None = None
    status: RoadmapStatus | None = None


class RoadmapInput(RoadmapPatch):
    title: Title
    category_id: LinkId
    learning_goal: Goal
    status: Literal['draft', 'active'] = 'draft'


class TopicPatch(LearningPatch):
    roadmap_id: LinkId | None = None
    parent_id: LinkId | None = None
    position: Position | None = None
    archived: Annotated[bool, Field(strict=True)] | None = None
    next_review_on: LocalDate | None = None
    linked_task_ids: LinkIds | None = None
    linked_note_ids: LinkIds | None = None
    linked_document_ids: LinkIds | None = None


class TopicInput(LearningPatch):
    title: Title
    roadmap_id: LinkId
    parent_id: LinkId | None = None
    position: Position = 0
    next_review_on: LocalDate | None = None
    linked_task_ids: LinkIds = Field(default_factory=list)
    linked_note_ids: LinkIds = Field(default_factory=list)
    linked_document_ids: LinkIds = Field(default_factory=list)


class LearningView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class RoadmapView(LearningView):
    category_id: int | None
    learning_goal: str
    status: RoadmapStatus


class TopicView(LearningView):
    roadmap_id: int
    parent_id: int | None
    position: int
    status: str
    archived: bool
    last_studied_on: date | None
    next_review_on: date | None
    linked_task_ids: list[int]
    linked_note_ids: list[int]
    linked_document_ids: list[int]
