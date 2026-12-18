"""Revalidate a claimed occurrence and commit its effect with the job."""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analytics.service import build_report
from app.approvals.service import ProposalService
from app.automation.delivery import enqueue_notification
from app.automation.models import AutomationJob, AutomationReport, Notification
from app.automation.scheduler import DAILY_KINDS, current_reminder, current_schedule, daily_trigger
from app.knowledge.service import acquire_core_lock
from app.planning.service import PlanService
from app.policy import ScheduledPlanGrant, _issue_scheduled_plan_context


_INBOX_TTL = timedelta(hours=24)


def _notify(session: Session, *, kind: str, key: str, entity_type: str, entity_id: int,
            now: datetime, payload: dict | None = None) -> None:
    enqueue_notification(session, kind=kind, key=key, entity_type=entity_type, entity_id=entity_id,
                         payload=payload or {}, expires_at=now + _INBOX_TTL)


def _report(session: Session, kind: str, day: date, now: datetime) -> bool:
    start = end = day
    if kind == 'weekly':
        end = day - timedelta(days=day.weekday() + 1)
        start = end - timedelta(days=6)
    existing = session.scalar(select(AutomationReport.id).where(
        AutomationReport.kind == kind, AutomationReport.local_date == end,
    ))
    if existing is not None:
        return False
    row = AutomationReport(kind=kind, local_date=end, created_at=now,
                           report=build_report(session, start_date=start, end_date=end, now=now))
    session.add(row)
    session.flush()
    _notify(session, kind=kind, key=f'{kind}:{end}', entity_type='automation_report', entity_id=row.id, now=now)
    return True


def run_scenario(session: Session, job: AutomationJob, *, clock: Callable[[], datetime]) -> bool:
    acquire_core_lock(session)
    now = clock()
    schedule = current_schedule(session)
    if schedule is None or not job.due_at <= now < job.expires_at:
        return False

    if job.kind == 'reminder':
        reminder = current_reminder(session, schedule, job.payload, now)
        if reminder is None or reminder.key != job.key or reminder.payload != job.payload:
            return False
        reference = reminder.payload
        _notify(session, kind=f'{reference["reminder_kind"]}_reminder', key=reference['reference'],
                entity_type=reference['entity_type'], entity_id=reference['entity_id'], now=now)
        return True

    day = now.astimezone(schedule.zone).date()
    request_id = uuid5(NAMESPACE_URL, f'lifeos:automation:{job.key}')
    if job.kind in DAILY_KINDS:
        trigger = daily_trigger(job.kind, schedule, now)
        if trigger is None or trigger.key != job.key or trigger.payload != job.payload:
            return False
        if job.kind in ('evening', 'weekly'):
            return _report(session, job.kind, day, now)

        key = f'morning:{day}'
        if session.scalar(select(Notification.id).where(Notification.key == key)) is not None:
            return False
        context = _issue_scheduled_plan_context(ScheduledPlanGrant.DRAFT, day, request_id=request_id)
        draft = PlanService(session).generate_scheduled_morning(day, context=context, now=now)
        if draft is None:
            return False
        _notify(session, kind='morning', key=key, entity_type='daily_plan', entity_id=draft.id, now=now)
        return True

    fingerprint = job.payload.get('fingerprint')
    if (job.kind != 'adaptation' or not schedule.config.adaptation_enabled or not isinstance(fingerprint, str)
            or job.payload.get('local_date') != str(day) or job.key != f'adaptation:{day}:{fingerprint}'):
        return False
    context = _issue_scheduled_plan_context(ScheduledPlanGrant.ADAPT, day, request_id=request_id)
    proposal = ProposalService(session).apply_scheduled_adaptation(
        day, context=context, fingerprint=fingerprint, now=now,
    )
    if proposal is None:
        return False
    _notify(session, kind='adaptation', key=job.key, entity_type='daily_plan', entity_id=proposal.target_id,
            now=now, payload={'proposal_id': str(proposal.id)})
    return True
