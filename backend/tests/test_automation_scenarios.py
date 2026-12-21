from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.automation.models import AutomationJob, Notification
from app.db.database import Base, make_engine
from app.db.models import Proposal, Task
from app.main import app
from app.policy import Action, AreaPolicy, Origin, Outcome, decide, issue_scoped_context
from http_helpers import owner_headers


NOW = datetime(2035, 1, 8, 9, tzinfo=UTC)
PLANS = '/api/plans/2035-01-08'
SETTINGS = '/api/automation/settings'
SCHEDULE = '/api/schedule/settings'


class AutomationScenarioTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'automation_scenario_' + uuid4().hex
        self.engine = make_engine().execution_options(schema_translate_map={None: self.schema})
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as conn:
            conn.execute(CreateSchema(self.schema))
            Base.metadata.create_all(conn)
        self.addCleanup(self.drop_schema)
        state = dict(app.state._state)
        self.addCleanup(app.state._state.update, state)
        self.addCleanup(app.state._state.clear)
        app.state.engine = self.engine
        self.client = TestClient(app, headers=owner_headers())
        self.addCleanup(self.client.close)

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def call(self, method, path, *, status=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    def change(self, path, fields, method='PATCH'):
        tag = self.call('GET', path).headers['ETag']
        return self.call(method, path, headers={'If-Match': tag}, json=fields)

    def automation(self, **fields):
        self.change(SETTINGS, {'enabled': True, **fields}, 'PUT')

    def configure(self, **fields):
        self.change(SCHEDULE, {'timezone': 'UTC'})
        self.automation(**fields)

    def tick(self, instant):
        from app.automation.worker import tick
        tick(self.engine, now=instant)

    def scan(self, instant):
        from app.automation.scheduler import schedule_jobs
        schedule_jobs(self.engine, now=instant)

    def rows(self, model):
        with Session(self.engine) as session:
            return session.scalars(select(model).order_by(model.id)).all()

    def task(self, **fields):
        return self.call('POST', '/api/tasks', status=201, json={'title': 'Task', **fields}).json()

    def draft(self):
        return self.call('POST', f'{PLANS}/draft', status=201)

    def activate(self):
        draft = self.draft()
        proposal = self.call('POST', f'{PLANS}/revisions/1/proposal', status=201,
                             json={'reason': 'Review'}, headers={'If-Match': draft.headers['ETag']}).json()
        return self.call('POST', f'/api/proposals/{proposal["id"]}/approve').json()['result']['plan_id']

    def test_fold_runs_earlier_minute_once_gap_and_missed_days_are_skipped(self):
        self.change(SCHEDULE, {'timezone': 'America/New_York'})
        self.automation(morning_time='02:30')
        self.tick(datetime(2035, 3, 11, 7, 45, tzinfo=UTC))
        self.tick(datetime(2035, 3, 12, 4, 5, tzinfo=UTC))
        self.assertEqual(self.rows(AutomationJob), [])
        self.automation(morning_time='01:30')
        self.tick(datetime(2035, 11, 4, 5, 29, tzinfo=UTC))
        self.assertEqual(self.rows(AutomationJob), [])
        self.tick(datetime(2035, 11, 4, 6, 30, tzinfo=UTC))
        self.tick(datetime(2035, 11, 4, 7, 29, tzinfo=UTC))
        self.assertEqual([(row.due_at, row.state) for row in self.rows(AutomationJob)], [
            (datetime(2035, 11, 4, 5, 30, tzinfo=UTC), 'done'),
        ])

    def test_disabled_missing_zone_and_expired_daily_trigger_do_not_execute(self):
        self.automation(morning_time='09:00')
        self.tick(NOW)
        self.assertEqual(self.rows(AutomationJob), [])
        self.configure(morning_time='09:00')
        self.tick(NOW + timedelta(hours=2))
        self.assertEqual(self.rows(AutomationJob), [])
        self.scan(NOW)
        self.change(SETTINGS, {}, 'PUT')
        self.tick(NOW)
        self.assertEqual([row.state for row in self.rows(AutomationJob)], ['skipped'])
        self.assertEqual(self.rows(Notification), [])

    def test_concurrent_morning_creates_one_draft_with_unknown_capacity(self):
        self.configure(morning_time='09:00')
        self.task(estimated_minutes=20)
        start = Barrier(2, timeout=10)

        def concurrent_tick():
            start.wait()
            self.tick(NOW)

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(concurrent_tick) for _ in range(2)]
            for job in jobs:
                job.result(timeout=15)

        self.assertEqual(len(self.call('GET', f'{PLANS}/revisions').json()), 1)
        self.call('GET', PLANS, status=404)
        draft = self.call('GET', f'{PLANS}/revisions/1').json()
        self.assertEqual([item['scheduled_start'] for item in draft['items']], [None])
        self.assertEqual([(row.kind, row.entity_type, row.entity_id) for row in self.rows(Notification)],
                         [('morning', 'daily_plan', draft['id'])])

    def test_morning_leaves_an_existing_draft_untouched(self):
        self.configure(morning_time='09:00')
        existing = self.draft()
        self.tick(NOW)
        current = self.call('GET', f'{PLANS}/revisions/1')
        self.assertEqual(current.headers['ETag'], existing.headers['ETag'])
        self.assertEqual(len(self.call('GET', f'{PLANS}/revisions').json()), 1)
        self.assertEqual(self.rows(Notification), [])

    def test_morning_schedule_edit_after_closure_keeps_one_draft_for_the_day(self):
        self.configure(morning_time='09:00')
        self.tick(NOW)
        path = f'{PLANS}/revisions/1'
        tag = self.call('GET', path).headers['ETag']
        proposal = self.call('POST', f'{path}/proposal', status=201, json={'reason': 'Review'},
                             headers={'If-Match': tag}).json()
        self.call('POST', f'/api/proposals/{proposal["id"]}/approve')
        tag = self.call('GET', path).headers['ETag']
        self.call('POST', f'{path}/close', headers={'If-Match': tag})
        self.automation(morning_time='09:15')
        self.tick(NOW + timedelta(minutes=15))
        self.assertEqual([row['status'] for row in self.call('GET', f'{PLANS}/revisions').json()], ['closed'])

    def test_failed_morning_notification_rolls_back_draft_before_retry(self):
        self.configure(morning_time='09:00')
        with self.engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{self.schema}".notifications ADD CONSTRAINT fixture_failure '
                              "CHECK (kind <> 'morning')"))
        self.tick(NOW)
        self.assertEqual(self.call('GET', f'{PLANS}/revisions').json(), [])
        failed, = self.rows(AutomationJob)
        self.assertEqual((failed.state, failed.attempts), ('pending', 1))
        with self.engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{self.schema}".notifications DROP CONSTRAINT fixture_failure'))
        self.tick(NOW + timedelta(minutes=2))
        self.tick(NOW + timedelta(minutes=3))
        self.assertEqual(len(self.call('GET', f'{PLANS}/revisions').json()), 1)
        self.assertEqual(len(self.rows(Notification)), 1)
        retried, = self.rows(AutomationJob)
        self.assertEqual((retried.state, retried.attempts), ('done', 2))

    def test_reminder_uses_anchor_and_revalidates_current_target_and_lead(self):
        self.configure(deadline_lead_minutes=15, event_lead_minutes=15, review_lead_minutes=15,
                       date_reminder_time='09:15')
        task = self.task(due_date='2035-01-08')
        cancelled = self.call('POST', '/api/events', status=201, json={
            'title': 'Appointment', 'start_at': '2035-01-08T09:15:00Z',
        }).json()
        upcoming = self.call('POST', '/api/events', status=201, json={
            'title': 'Other appointment', 'start_at': '2035-01-08T09:15:00Z',
        }).json()
        self.scan(NOW)
        self.change(f'/api/events/{cancelled["id"]}', {'status': 'cancelled'})
        self.change(f'/api/tasks/{task["id"]}', {'title': 'Renamed'})
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=3))
        self.assertCountEqual([(row.kind, row.entity_type, row.entity_id) for row in self.rows(Notification)], [
            ('deadline_reminder', 'task', task['id']), ('event_reminder', 'event', upcoming['id']),
        ])
        self.assertCountEqual([row.state for row in self.rows(AutomationJob)], ['done', 'skipped', 'done'])
        self.automation(event_lead_minutes=14)
        self.tick(NOW + timedelta(minutes=4))
        self.assertEqual(len(self.rows(Notification)), 2)
        self.assertEqual(len(self.rows(AutomationJob)), 4)

    def test_reminder_discovery_advances_after_a_batch_of_identical_target_times(self):
        self.configure(deadline_lead_minutes=15)
        deadline = NOW + timedelta(minutes=15, microseconds=123456)
        with Session(self.engine) as session, session.begin():
            session.add_all(Task(title='Timed deadline', due_at=deadline) for _ in range(201))

        self.scan(NOW + timedelta(seconds=1))
        first_batch = self.rows(AutomationJob)
        self.assertEqual(len(first_batch), 200)
        self.scan(NOW + timedelta(seconds=16))
        discovered = self.rows(AutomationJob)
        self.assertEqual(len(discovered), 201)
        self.assertEqual({job.payload['entity_id'] for job in discovered}, set(range(1, 202)))

    def test_reminder_discovery_advances_from_exact_to_date_only_deadlines(self):
        self.configure(deadline_lead_minutes=15, date_reminder_time='09:15')
        deadline = NOW + timedelta(minutes=15)
        with Session(self.engine) as session, session.begin():
            session.add_all(Task(title='Timed deadline', due_at=deadline) for _ in range(200))
        dated = self.task(due_date='2035-01-08')

        self.scan(NOW)
        self.scan(NOW + timedelta(seconds=15))
        discovered = self.rows(AutomationJob)
        self.assertEqual(len(discovered), 201)
        self.assertIn(dated['id'], {job.payload['entity_id'] for job in discovered})

    def test_midnight_reminder_scan_does_not_count_ineligible_dates_against_limit(self):
        self.configure(deadline_lead_minutes=0, date_reminder_time='00:05')
        with Session(self.engine) as session, session.begin():
            session.add_all(Task(title='Yesterday', due_date=date(2035, 1, 7)) for _ in range(200))
        today = self.task(due_date='2035-01-08')
        self.tick(datetime(2035, 1, 8, 0, 5, tzinfo=UTC))
        self.assertEqual([row.entity_id for row in self.rows(Notification)], [today['id']])

    def test_review_reminder_reads_current_topic_and_roadmap(self):
        self.configure(review_lead_minutes=15, date_reminder_time='09:15')
        category = self.call('POST', '/api/categories', status=201, json={'title': 'Learning'}).json()
        roadmap = self.call('POST', '/api/learning/roadmaps', status=201, json={
            'title': 'Physics', 'category_id': category['id'], 'learning_goal': 'Measurement', 'status': 'active',
        }).json()
        topic = self.call('POST', '/api/learning/topics', status=201, json={
            'title': 'Scale', 'roadmap_id': roadmap['id'], 'next_review_on': '2035-01-08',
        }).json()
        self.scan(NOW)
        self.change(f'/api/learning/topics/{topic["id"]}', {'next_review_on': '2035-01-09'})
        self.tick(NOW)
        self.assertEqual(self.rows(Notification), [])
        self.tick(NOW + timedelta(days=1))
        self.assertEqual([(row.kind, row.entity_type, row.entity_id) for row in self.rows(Notification)],
                         [('review_reminder', 'learning_topic', topic['id'])])

    def test_worker_stores_owner_only_immutable_evening_and_prior_week_reports(self):
        self.configure(evening_time='09:00', weekly_time='09:00')
        self.tick(NOW)
        references = {row.kind: row.entity_id for row in self.rows(Notification)}
        self.assertEqual(set(references), {'evening', 'weekly'})
        reports = {}
        for kind, expected in [('evening', ('2035-01-08', '2035-01-08')), ('weekly', ('2035-01-01', '2035-01-07'))]:
            path = f'/api/automation/reports/{references[kind]}'
            self.call('GET', path, status=401, headers={'Authorization': 'Bearer unauthorized'})
            report = self.call('GET', path).json()['report']
            self.assertEqual((report['start_date'], report['end_date']), expected)
            self.assertIsNone(report['productivity']['score'])
            reports[path] = report
        self.task(due_date='2035-01-08')
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.rows(Notification)), 2)
        for path, report in reports.items():
            self.assertEqual(self.call('GET', path).json()['report'], report)

    def test_weekly_schedule_edit_keeps_one_snapshot_for_the_same_complete_week(self):
        self.configure(weekly_time='09:00')
        self.tick(NOW)
        self.automation(weekly_time='09:00', weekly_weekday=1)
        self.tick(NOW + timedelta(days=1))
        notifications = self.rows(Notification)
        self.assertEqual(len(notifications), 1)
        original = notifications[0]
        report = self.call('GET', f'/api/automation/reports/{original.entity_id}').json()
        self.assertEqual(report['report']['end_date'], '2035-01-07')

    def test_changed_plan_inputs_replace_pending_adaptation_and_require_owner_approval(self):
        self.configure(adaptation_enabled=True)
        unchanged = self.task()
        active_id = self.activate()
        self.tick(NOW)
        self.change(f'/api/tasks/{unchanged["id"]}', {'title': 'Renamed'})
        self.tick(NOW)
        self.assertEqual(len(self.rows(Proposal)), 1)
        self.task(priority='critical')

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.tick, NOW) for _ in range(2)]
            for job in jobs:
                job.result(timeout=15)
        self.tick(NOW + timedelta(minutes=1))
        first = [row for row in self.rows(Proposal) if row.origin == 'scheduled']
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].allowed_actions, ['plan_adapt'])
        self.assertEqual(first[0].allowed_area_ids, [])
        self.assertEqual(self.call('GET', PLANS).json()['id'], active_id)
        self.call('POST', f'/api/proposals/{first[0].id}/approve', status=401,
                  headers={'Authorization': 'Bearer unauthorized'})
        self.task(priority='high')
        stale = self.call('POST', f'/api/proposals/{first[0].id}/approve', status=409).json()
        self.assertEqual(stale['status'], 'conflict')
        self.tick(NOW + timedelta(minutes=2))
        self.task(priority='low')
        self.tick(NOW + timedelta(minutes=3))
        scheduled = [row for row in self.rows(Proposal) if row.origin == 'scheduled']
        self.assertCountEqual([row.status for row in scheduled], ['conflict', 'conflict', 'pending'])
        pending, = [row for row in scheduled if row.status == 'pending']
        approved = self.call('POST', f'/api/proposals/{pending.id}/approve').json()
        self.assertEqual(approved['status'], 'approved')
        self.assertEqual(self.call('GET', PLANS).json()['id'], pending.target_id)
        self.assertEqual(len(self.rows(Notification)), 3)

    def test_recurrent_priority_conflict_creates_a_fresh_approval_proposal(self):
        self.configure(adaptation_enabled=True)
        task = self.task()
        path = f'/api/tasks/{task["id"]}'
        active_id = self.activate()
        for minute, priority in enumerate(('high', 'critical')):
            self.change(path, {'priority': priority})
            self.tick(NOW + timedelta(minutes=minute))

        self.change(path, {'title': 'Renamed'})
        self.tick(NOW + timedelta(minutes=2))
        self.change(path, {'priority': 'high'})
        self.tick(NOW + timedelta(minutes=3))
        self.tick(NOW + timedelta(minutes=4))
        scheduled = [row for row in self.rows(Proposal) if row.origin == 'scheduled']
        self.assertCountEqual([row.status for row in scheduled], ['conflict', 'conflict', 'pending'])
        self.assertEqual(len(self.rows(Notification)), 3)
        self.assertEqual(self.call('GET', PLANS).json()['id'], active_id)
        pending, = [row for row in scheduled if row.status == 'pending']
        approved = self.call('POST', f'/api/proposals/{pending.id}/approve').json()
        self.assertEqual(approved['status'], 'approved')
        self.assertEqual(self.call('GET', PLANS).json()['id'], pending.target_id)

    def test_scoped_context_cannot_mint_the_worker_grant_or_activate_plans(self):
        from app.policy import ScheduledPlanGrant

        with self.assertRaises(ValueError):
            issue_scoped_context(origin=Origin.SCHEDULED, actor='scheduled_fixture',
                                 allowed_actions=[ScheduledPlanGrant.ADAPT],
                                 allowed_area_ids=[])
        for autonomy, expected in [('L0', Outcome.DENY), ('L1', Outcome.REQUIRE_APPROVAL), ('L2', Outcome.ALLOW)]:
            area = AreaPolicy(1, True, autonomy)
            scoped = issue_scoped_context(origin=Origin.SCHEDULED, actor='scheduled_fixture',
                                          allowed_actions=[Action.PLAN_ACTIVATE, Action.TASK_CREATE],
                                          allowed_area_ids=[1])
            self.assertIs(decide(scoped, Action.PLAN_ACTIVATE, area), Outcome.DENY)
            self.assertIs(decide(scoped, Action.TASK_CREATE, area), expected)
