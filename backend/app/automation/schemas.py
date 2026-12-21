"""Validated settings and allowlisted owner-facing projections."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, StrictBool, model_validator

from app.automation.models import MAX_ATTEMPTS


ClockTime = Annotated[str, Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
LeadMinutes = Annotated[int, Field(strict=True, ge=0, le=7 * 24 * 60)]
Weight = Annotated[int, Field(strict=True, ge=0, le=100)]


class FormulaWeights(BaseModel):
    model_config = ConfigDict(extra='forbid')

    plan_completion: Weight
    deadline_adherence: Weight

    @model_validator(mode='after')
    def require_enabled_component(self):
        if not (self.plan_completion or self.deadline_adherence):
            raise ValueError('At least one component must have positive weight')
        return self


class ProductivityFormula(BaseModel):
    model_config = ConfigDict(extra='forbid')

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    weights: FormulaWeights
    minimum_sample: Annotated[int, Field(strict=True, ge=1, le=100)]


class AutomationConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: StrictBool = False
    morning_time: ClockTime | None = None
    evening_time: ClockTime | None = None
    weekly_time: ClockTime | None = None
    weekly_weekday: Annotated[int, Field(strict=True, ge=0, le=6)] = 0
    adaptation_enabled: StrictBool = False
    deadline_lead_minutes: LeadMinutes | None = None
    event_lead_minutes: LeadMinutes | None = None
    review_lead_minutes: LeadMinutes | None = None
    date_reminder_time: ClockTime = '09:00'
    productivity_formula: ProductivityFormula | None = None


class SettingsView(AutomationConfig):
    version: int


class WorkView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    state: Literal['pending', 'done', 'failed', 'skipped']
    attempts: int
    expires_at: datetime


class JobView(WorkView):
    due_at: datetime


class NotificationView(WorkView):
    entity_type: str | None
    entity_id: int | None
    created_at: datetime


DeliveryId = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
DeliveryKind = Literal[
    'morning', 'adaptation', 'evening', 'weekly', 'deadline_reminder', 'event_reminder', 'review_reminder', 'notice',
]


class NotificationFence(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: DeliveryId
    attempt: Annotated[int, Field(strict=True, ge=1, le=MAX_ATTEMPTS)]
    lease_until: AwareDatetime


class NotificationClaim(NotificationFence):
    kind: DeliveryKind
    entity_id: DeliveryId | None

    @model_validator(mode='after')
    def require_reference_for_known_kind(self):
        if (self.kind == 'notice') != (self.entity_id is None):
            raise ValueError('Invalid notification reference')
        return self


class NotificationFinish(NotificationFence):
    delivered: StrictBool


class ReportView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: Literal['evening', 'weekly']
    local_date: date
    created_at: datetime
    report: dict[str, JsonValue]
