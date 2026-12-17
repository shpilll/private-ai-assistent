"""Activity write requests and persisted owner views."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.knowledge.schemas import LinkId, TaskView
from app.scheduling.schemas import LocalDate, UtcTimestamp


MAX_DURATION = 2147483647


def _whole_seconds(value: datetime) -> datetime:
    if value.microsecond:
        raise ValueError('Activity times must use whole seconds')
    return value


WholeSeconds = Annotated[UtcTimestamp, AfterValidator(_whole_seconds)]
PositiveSeconds = Annotated[int, Field(strict=True, gt=0, le=MAX_DURATION)]
Outcome = Annotated[str, Field(max_length=2000, pattern=r'^[^\x00]*$')]
Comment = Annotated[str, Field(max_length=4000, pattern=r'^[^\x00]*$')]
TIMING_FIELDS = frozenset({'started_at', 'ended_at', 'local_date', 'duration_seconds'})


class ActivityPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    task_id: LinkId | None = None
    category_id: LinkId | None = None
    learning_topic_id: LinkId | None = None
    started_at: WholeSeconds | None = None
    ended_at: WholeSeconds | None = None
    local_date: LocalDate | None = None
    duration_seconds: PositiveSeconds | None = None
    outcome: Outcome | None = None
    comment: Comment | None = None

    @model_validator(mode='after')
    def validate_timing(self):
        timing = self.model_fields_set & TIMING_FIELDS
        if not timing:
            return self
        if timing == {'started_at', 'ended_at'} and self.started_at is not None and self.ended_at is not None:
            seconds = (self.ended_at - self.started_at).total_seconds()
            if 0 < seconds <= MAX_DURATION:
                return self
            raise ValueError('Exact activity times must define a positive duration within the supported range')
        if timing == {'local_date', 'duration_seconds'} and self.local_date is not None and self.duration_seconds is not None:
            return self
        raise ValueError('Supply started_at and ended_at, or local_date and duration_seconds')


class ActivityInput(ActivityPatch):
    @model_validator(mode='after')
    def require_timing(self):
        if not self.model_fields_set & TIMING_FIELDS:
            raise ValueError('Manual activity requires timing')
        return self


class TimerStart(BaseModel):
    model_config = ConfigDict(extra='forbid')

    task_id: LinkId
    learning_topic_id: LinkId | None = None


class CompletionActivityInput(ActivityPatch):
    @model_validator(mode='after')
    def require_activity_evidence(self):
        if self.model_fields_set and not self.model_fields_set & TIMING_FIELDS:
            if not (self.outcome or self.comment):
                raise ValueError('Activity without timing requires an outcome or comment')
        return self


class ActivityView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: int | None
    category_id: int | None
    learning_topic_id: int | None
    started_at: datetime | None
    ended_at: datetime | None
    local_date: date | None
    day_start_at: datetime | None
    day_end_at: datetime | None
    duration_seconds: int | None
    outcome: str | None
    comment: str | None
    source: Literal['manual', 'timer']
    state: Literal['recorded', 'running', 'cancelled']
    created_at: datetime
    updated_at: datetime
    version: int


class CompletionActivityView(BaseModel):
    task: TaskView
    activity: ActivityView | None
