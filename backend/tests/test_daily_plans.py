from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.database import Base, make_engine
from app.db.models import OperationAudit
from app.db.records import RecordMissing, Records
from app.main import app
from app.policy import (
    Action, AreaPolicy, Origin, Outcome, _issue_owner_context, decide, issue_scoped_context,
)
from http_helpers import owner_headers


DAY = '2035-01-02'
DAY_PATH = f'/api/plans/{DAY}'
SETTINGS = '/api/schedule/settings'
START = '2035-01-02T09:00:00Z'
END = '2035-01-02T09:30:00Z'


class DailyPlanTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'plans_test_' + uuid4().hex
        self.engine = make_engine().execution_options(schema_translate_map={None: self.schema})
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as conn:
            conn.execute(CreateSchema(self.schema))
            Base.metadata.create_all(conn)
        self.addCleanup(self.drop_schema)
        original_state = dict(app.state._state)
        self.addCleanup(app.state._state.update, original_state)
        self.addCleanup(app.state._state.clear)
        app.state.engine = self.engine
        self.client = TestClient(app, headers=owner_headers(), raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.owner = _issue_owner_context()

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def request(self, method, path, *, expected=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def patch(self, path, body, *, expected=200):
        tag = self.request('GET', path).headers['ETag']
        return self.request('PATCH', path, headers={'If-Match': tag}, json=body, expected=expected)

    def prepare_day(self):
        self.patch(SETTINGS, {'timezone': 'UTC', 'reserve_minutes': 0})
        return self.request('POST', '/api/availability', expected=201, json={'entries': [{
            'state': 'free', 'start_at': START, 'end_at': '2035-01-02T13:00:00Z',
        }]}).json()[0]

    def task(self, title, **values):
        return self.request('POST', '/api/tasks', expected=201, json={'title': title, **values}).json()

    def draft(self, day=DAY):
        return self.request('POST', f'/api/plans/{day}/draft', expected=201)

    @staticmethod
    def path(draft):
        return f'{DAY_PATH}/revisions/{draft.json()["revision"]}'

    def snapshot(self, session, draft):
        from app.planning.service import PlanService
        return PlanService(session).get_draft_for_proposal(
            draft.json()['id'], context=self.owner, if_match=draft.headers['ETag'],
            local_date=date.fromisoformat(DAY), revision=draft.json()['revision'],
        )

    def propose(self, draft):
        return self.request('POST', f'{self.path(draft)}/proposal', expected=201,
                            headers={'If-Match': draft.headers['ETag']}, json={'reason': 'Review draft'}).json()

    def approve(self, proposal, *, expected=200):
        return self.request('POST', f'/api/proposals/{proposal["id"]}/approve', expected=expected)

    def activate(self, draft):
        return self.approve(self.propose(draft))

    def audits(self):
        with Session(self.engine) as session:
            return [(row.operation, row.origin, row.actor_class, row.object_type, row.object_id, row.result)
                    for row in session.scalars(select(OperationAudit).order_by(OperationAudit.id))
                    if row.object_type == 'daily_plan']

    def test_owner_generates_durable_ranked_revisions_in_monotonic_order(self):
        self.prepare_day()
        critical = self.task('Critical', estimated_minutes=30, priority='critical')
        todo = self.task('Todo')
        self.task('Inbox', status='inbox', estimated_minutes=30)
        self.task('Deferred', status='deferred')
        response = self.draft()
        view = response.json()
        self.assertEqual((view['revision'], view['version'], view['status'], view['timezone']), (1, 1, 'draft', 'UTC'))
        self.assertIsNone(view['base_active_revision'])
        self.assertIsNotNone(view['created_at'])
        self.assertIsNone(view['approved_at'])
        self.assertIsNone(view['closed_at'])
        self.assertEqual([(i['task_id'], i['scheduled_start']) for i in view['items']],
                         [(critical['id'], START), (todo['id'], None)])
        self.assertEqual(view['metrics']['scheduled_minutes'], 30)
        reread = self.request('GET', self.path(response))
        self.assertEqual(reread.json(), view)
        self.assertEqual(reread.headers['ETag'], response.headers['ETag'])
        self.draft()
        revisions = self.request('GET', f'{DAY_PATH}/revisions').json()
        self.assertEqual([r['revision'] for r in revisions], [2, 1])
        self.assertEqual(self.draft('2035-01-03').json()['revision'], 1)
        self.request('GET', DAY_PATH, expected=404)

    def test_timezone_and_owner_are_required_and_client_cannot_supply_state(self):
        self.request('POST', f'{DAY_PATH}/draft', expected=401, headers={'Authorization': 'Bearer unauthorized'})
        response = self.request('POST', f'{DAY_PATH}/draft', expected=409)
        self.assertEqual(response.json()['detail']['code'], 'timezone_required')
        self.prepare_day()
        self.request('POST', f'{DAY_PATH}/draft', expected=422, json={'status': 'active', 'actor': 'owner'})
        draft = self.draft()
        response = self.client.post(f'{self.path(draft)}/activate')
        self.assertIn(response.status_code, (404, 405), response.text)
        self.patch(self.path(draft), {'items': [], 'status': 'active'}, expected=422)

    def test_atomic_typed_replacement_removes_reorders_and_moves_without_task_edits(self):
        self.prepare_day()
        one = self.task('One', estimated_minutes=30)
        two = self.task('Two', estimated_minutes=30)
        three = self.task('Three')
        draft = self.draft()
        path = self.path(draft)
        item = {'task_id': three['id'], 'scheduled_start': '2035-01-02T13:00:00+02:00',
                'scheduled_end': '2035-01-02T13:15:00+02:00'}

        for match, expected in ((None, 428), ('*', 412), ('W/' + draft.headers['ETag'], 412)):
            headers = {'If-Match': match} if match is not None else {}
            self.request('PATCH', path, json={'items': []}, headers=headers, expected=expected)
        updated = self.patch(path, {'items': [item, {'task_id': two['id']}]})
        self.assertEqual(updated.json()['version'], 2)
        self.assertEqual([(i['task_id'], i['scheduled_start'], i['estimated_minutes'])
                          for i in updated.json()['items']], [(three['id'], '2035-01-02T11:00:00Z', None),
                                                            (two['id'], None, 30)])
        self.request('PATCH', path, json={'items': []}, headers={'If-Match': draft.headers['ETag']}, expected=412)
        invalid_batches = [
            ([item, {'task_id': 2_000_000_000}], 422),
            ([item, item], 409),
            ([item, {'task_id': one['id'], 'scheduled_start': '2035-01-02T11:05:00Z',
                     'scheduled_end': '2035-01-02T11:30:00Z'}], 409),
            ([{**item, 'scheduled_start': 1800000000}], 422),
            ([{**item, 'scheduled_end': None}], 409),
        ]
        for items, status in invalid_batches:
            with self.subTest(items=items):
                self.patch(path, {'items': items}, expected=status)
                self.assertEqual(self.request('GET', path).json(), updated.json())
        for row in (one, two, three):
            self.assertEqual(self.request('GET', f'/api/tasks/{row["id"]}').json(), row)

    def test_activation_preserves_snapshot_and_reports_live_status_or_missing(self):
        self.prepare_day()
        task = self.task('Reviewed title', estimated_minutes=30)
        draft = self.draft()
        self.activate(draft)
        active = self.request('GET', DAY_PATH)
        self.assertEqual(active.json()['status'], 'active')
        self.assertIsNotNone(active.json()['approved_at'])
        self.assertEqual(active.json()['items'], draft.json()['items'])
        self.assertEqual(active.json()['current_task_statuses'], [
            {'task_id': task['id'], 'status': 'todo', 'missing': False},
        ])
        self.patch(self.path(draft), {'items': []}, expected=409)
        task_path = f'/api/tasks/{task["id"]}'
        self.patch(task_path, {'status': 'done', 'title': 'Changed title'})
        changed = self.request('GET', DAY_PATH)
        self.assertEqual(changed.json()['items'], draft.json()['items'])
        self.assertNotEqual(changed.headers['ETag'], active.headers['ETag'])
        self.assertEqual(changed.json()['current_task_statuses'][0]['status'], 'done')
        self.request('DELETE', task_path, headers={'If-Match': self.request('GET', task_path).headers['ETag']},
                     expected=204)
        deleted = self.request('GET', DAY_PATH).json()
        self.assertEqual(deleted['items'], draft.json()['items'])
        self.assertEqual(deleted['current_task_statuses'], [
            {'task_id': task['id'], 'status': None, 'missing': True},
        ])
        self.assertEqual(self.audits(), [('plan_activate', 'approval', 'approval_executor', 'daily_plan',
                                         draft.json()['id'], 'applied')])

    def test_close_checks_exact_active_tag_and_audits_without_task_effect(self):
        self.prepare_day()
        task = self.task('Untouched', due_date=DAY, estimated_minutes=30)
        draft = self.draft()
        close_path = f'{self.path(draft)}/close'
        self.request('POST', close_path, headers={'If-Match': draft.headers['ETag']}, expected=409)
        self.activate(draft)
        self.request('POST', close_path, expected=428)
        self.request('POST', close_path, headers={'If-Match': draft.headers['ETag']}, expected=412)
        active = self.request('GET', DAY_PATH)
        tag = active.headers['ETag']
        self.request('POST', close_path, headers=[('If-Match', tag), ('If-Match', tag)], expected=412)
        closed = self.request('POST', close_path, headers={'If-Match': tag}).json()
        self.assertEqual(closed['status'], 'closed')
        self.assertEqual(closed['version'], active.json()['version'] + 1)
        self.assertIsNotNone(closed['closed_at'])
        self.assertEqual(closed['items'], active.json()['items'])
        self.request('GET', DAY_PATH, expected=404)
        self.assertEqual(self.request('GET', self.path(draft)).json(), closed)
        self.assertEqual(self.request('GET', f'/api/tasks/{task["id"]}').json(), task)
        self.assertEqual(self.audits()[-1], ('plan_close', 'owner_http', 'owner', 'daily_plan',
                                             draft.json()['id'], 'applied'))

    def test_draft_rejects_changes_to_candidates_calendar_settings_and_linked_resources(self):
        availability = self.prepare_day()
        area = self.request('POST', '/api/categories', expected=201, json={'title': 'Area'}).json()
        goal = self.request('POST', '/api/goals', expected=201, json={
            'title': 'Goal', 'category_id': area['id'],
        }).json()
        project = self.request('POST', '/api/projects', expected=201, json={
            'title': 'Project', 'goal_id': goal['id'],
        }).json()
        candidate = self.task('Candidate', project_id=project['id'], estimated_minutes=60)
        second_area = self.request('POST', '/api/categories', expected=201, json={'title': 'Second area'}).json()
        mutations = [
            lambda: self.task('New candidate'),
            lambda: self.patch(f'/api/tasks/{candidate["id"]}', {'status': 'waiting'}),
            lambda: self.patch(f'/api/tasks/{candidate["id"]}', {'status': 'todo'}),
            lambda: self.patch(f'/api/projects/{project["id"]}', {'status': 'done'}),
            lambda: self.patch(f'/api/goals/{goal["id"]}', {'status': 'done'}),
            lambda: self.patch(f'/api/categories/{area["id"]}', {'strategic_priority': 5}),
            lambda: self.patch(f'/api/goals/{goal["id"]}', {'category_id': second_area['id']}),
            lambda: self.request('POST', '/api/events', expected=201, json={
                'title': 'New booking', 'start_at': '2035-01-01T22:00:00Z', 'end_at': END,
            }),
            lambda: self.request('POST', '/api/availability', expected=201, json={'entries': [{
                'state': 'busy', 'start_at': '2035-01-02T16:00:00Z', 'end_at': '2035-01-02T17:00:00Z',
            }]}),
            lambda: self.patch(f'/api/availability/{availability["id"]}', {'end_at': '2035-01-02T12:00:00Z'}),
            lambda: self.patch(SETTINGS, {'daily_limit_minutes': 120}),
            lambda: self.patch(SETTINGS, {'timezone': 'America/New_York'}),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                draft = self.draft()
                mutate()
                with Session(self.engine) as session, self.assertRaises(HTTPException) as raised:
                    self.snapshot(session, draft)
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(raised.exception.detail['code'], 'plan_inputs_changed')

    def test_approval_rechecks_expected_scope_and_source_and_ignores_clock_only_passage(self):
        from app.planning.service import PlanService
        self.prepare_day()
        self.task('Candidate', estimated_minutes=30)

        class PlanningClock(datetime):
            instant = datetime(2035, 1, 2, 9, tzinfo=UTC)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        with patch('app.planning.service.datetime', PlanningClock), patch('app.approvals.service.datetime', PlanningClock):
            draft = self.draft()
            PlanningClock.instant += timedelta(seconds=30)
            proposal = self.propose(draft)
        self.request('POST', '/api/events', expected=201, json={
            'title': 'Outside', 'start_at': '2035-01-04T10:00:00Z', 'end_at': '2035-01-04T11:00:00Z',
        })
        with Session(self.engine) as session:
            service = PlanService(session)
            with self.assertRaises(RecordMissing):
                service.get_draft_for_proposal(draft.json()['id'], context=self.owner,
                                               if_match=draft.headers['ETag'], revision=2)
        PlanningClock.instant += timedelta(seconds=30)
        with patch('app.planning.service.datetime', PlanningClock), patch('app.approvals.service.datetime', PlanningClock):
            approved = self.approve(proposal).json()
            self.assertEqual(approved['status'], 'approved')
            PlanningClock.instant += timedelta(minutes=30)
            self.assertEqual(self.approve(proposal).json(), approved)
        active = self.request('GET', DAY_PATH).json()
        self.assertEqual(active['items'], draft.json()['items'])
        self.assertEqual(active['approved_at'], '2035-01-02T09:01:00Z')

        later = self.propose(self.draft())
        self.request('POST', '/api/events', expected=201, json={
            'title': 'Inside', 'start_at': START, 'end_at': END,
        })
        self.assertEqual(self.approve(later, expected=409).json()['status'], 'conflict')
        self.assertEqual(self.request('GET', DAY_PATH).json()['id'], draft.json()['id'])

    def test_proposal_can_resolve_the_reviewed_route_address_under_exclusive_lock(self):
        from app.planning.service import PlanService
        self.prepare_day()
        draft = self.draft()
        reviewed_day = date.fromisoformat(DAY)
        with Session(self.engine) as session, session.begin():
            service = PlanService(session)
            expected = service.get_draft_for_proposal(
                context=self.owner, if_match=draft.headers['ETag'], local_date=reviewed_day, revision=1,
            )
            self.assertEqual(expected.plan_id, draft.json()['id'])
            self.assertEqual(expected.local_date, reviewed_day)
            self.assertEqual(expected.revision, 1)
            with self.assertRaises(HTTPException) as raised:
                service.get_draft_for_proposal(context=self.owner, if_match='"wrong"',
                                               local_date=reviewed_day, revision=1)
            self.assertEqual(raised.exception.status_code, 412)

    def test_activation_then_closure_invalidates_drafts_from_before_the_first_approval(self):
        self.prepare_day()
        first, competing = self.draft(), self.draft()
        self.activate(first)
        self.request('POST', f'{self.path(first)}/close',
                     headers={'If-Match': self.request('GET', DAY_PATH).headers['ETag']})
        with Session(self.engine) as session, self.assertRaises(HTTPException) as raised:
            self.snapshot(session, competing)
        self.assertEqual(raised.exception.detail['code'], 'active_plan_changed')
        replacement = self.draft()
        self.assertIsNone(replacement.json()['base_active_revision'])
        self.activate(replacement)
        self.assertEqual(self.request('GET', DAY_PATH).json()['id'], replacement.json()['id'])

    def test_base_change_blocks_competing_draft_and_successor_supersedes(self):
        self.prepare_day()
        first, competing = self.draft(), self.draft()
        self.activate(first)
        with Session(self.engine) as session, self.assertRaises(HTTPException) as raised:
            self.snapshot(session, competing)
        self.assertEqual(raised.exception.detail['code'], 'active_plan_changed')
        successor = self.draft()
        self.assertEqual(successor.json()['base_active_revision'], 1)
        self.activate(successor)
        self.assertEqual(self.request('GET', self.path(first)).json()['status'], 'superseded')
        self.assertEqual(self.request('GET', DAY_PATH).json()['id'], successor.json()['id'])

    def test_manual_draft_ignores_unrelated_todo_changes_but_rechecks_selected_task(self):
        self.prepare_day()
        selected = self.task('Reviewed task')
        unrelated = self.task('Other task')
        manual = self.patch(self.path(self.draft()), {'items': [{'task_id': selected['id']}]})
        self.patch(f'/api/tasks/{unrelated["id"]}', {'priority': 'critical'})
        self.task('New todo after review')

        with Session(self.engine) as session:
            self.assertEqual(self.snapshot(session, manual).plan_id, manual.json()['id'])

        self.patch(f'/api/tasks/{selected["id"]}', {'priority': 'high'})
        with Session(self.engine) as session, self.assertRaises(HTTPException) as raised:
            self.snapshot(session, manual)
        self.assertEqual(raised.exception.detail['code'], 'plan_inputs_changed')

    def test_manual_adaptation_conflicts_ignore_unselected_todo_changes(self):
        self.prepare_day()
        self.activate(self.draft())
        selected = self.task('Reviewed task')
        area = self.request('POST', '/api/categories', expected=201, json={'title': 'Unrelated area'}).json()
        unrelated = self.task('Other task', category_id=area['id'])
        proposal = self.request('POST', f'{DAY_PATH}/adaptation', expected=201, json={
            'reason': 'Review the revised plan', 'items': [{'task_id': selected['id']}],
        }).json()
        self.approve(proposal)

        self.task('New todo after activation', category_id=area['id'])
        self.patch(f'/api/tasks/{unrelated["id"]}', {'estimated_minutes': 160})
        self.patch(f'/api/categories/{area["id"]}', {'strategic_priority': 5})
        self.assertEqual(self.request('GET', f'{DAY_PATH}/conflicts').json()['diagnostics'], [])

        self.patch(f'/api/tasks/{selected["id"]}', {'status': 'waiting'})
        conflicts = self.request('GET', f'{DAY_PATH}/conflicts').json()['diagnostics']
        self.assertIn('task_status_changed', {issue['code'] for issue in conflicts})

    def test_manual_draft_rechecks_completions_in_a_selected_tasks_area(self):
        self.prepare_day()
        area = self.request('POST', '/api/categories', expected=201, json={'title': 'Selected area'}).json()
        unrelated_area = self.request('POST', '/api/categories', expected=201,
                                      json={'title': 'Unrelated area'}).json()
        selected = self.task('Reviewed task', category_id=area['id'])
        manual = self.patch(self.path(self.draft()), {'items': [{'task_id': selected['id']}]})

        self.task('Finished elsewhere', status='done', category_id=unrelated_area['id'])
        with Session(self.engine) as session:
            self.assertEqual(self.snapshot(session, manual).plan_id, manual.json()['id'])

        self.task('Finished in the selected area', status='done', category_id=area['id'])
        with Session(self.engine) as session, self.assertRaises(HTTPException) as raised:
            self.snapshot(session, manual)
        self.assertEqual(raised.exception.detail['code'], 'plan_inputs_changed')
        self.assertIn('completions_changed', {issue['code'] for issue in raised.exception.detail['diagnostics']})

    def test_live_conflicts_report_new_booking_and_missing_task_without_mutation(self):
        self.prepare_day()
        task = self.task('Candidate', estimated_minutes=30)
        draft = self.draft()
        self.activate(draft)
        self.assertEqual(self.request('GET', f'{DAY_PATH}/conflicts').json()['diagnostics'], [])
        self.request('POST', '/api/events', expected=201, json={'title': 'Booking', 'start_at': START, 'end_at': END})
        task_path = f'/api/tasks/{task["id"]}'
        self.request('DELETE', task_path, headers={'If-Match': self.request('GET', task_path).headers['ETag']},
                     expected=204)
        response = self.request('GET', f'{DAY_PATH}/conflicts').json()
        self.assertEqual(response['revision'], 1)
        codes = {entry['code'] for entry in response['diagnostics']}
        self.assertTrue({'events_changed', 'task_missing', 'slot_no_longer_free'} <= codes, response)
        self.assertEqual(self.request('GET', DAY_PATH).json()['items'], draft.json()['items'])
        self.assertEqual(len(self.audits()), 1)

    def test_live_conflicts_report_unchanged_overlapping_events(self):
        self.prepare_day()
        event_ids = []
        for title, start, end in (
            ('First booking', START, END),
            ('Second booking', '2035-01-02T09:15:00Z', '2035-01-02T09:45:00Z'),
        ):
            event = self.request('POST', '/api/events', expected=201,
                                 json={'title': title, 'start_at': start, 'end_at': end}).json()
            event_ids.append(event['id'])
        draft = self.draft()
        self.activate(draft)
        active = self.request('GET', DAY_PATH)

        diagnostics = self.request('GET', f'{DAY_PATH}/conflicts').json()['diagnostics']
        self.assertEqual([entry['code'] for entry in diagnostics], ['overlapping_events'])
        self.assertEqual(diagnostics[0]['metadata']['event_ids'], event_ids)
        self.assertEqual(self.request('GET', DAY_PATH).headers['ETag'], active.headers['ETag'])
        self.assertEqual(len(self.audits()), 1)

    def test_scoped_context_and_generic_records_cannot_write_plans(self):
        from app.planning.models import DailyPlan
        from app.planning.service import PlanService
        self.prepare_day()
        draft = self.draft()
        scoped = issue_scoped_context(origin=Origin.AGENT, actor='assistant', allowed_actions=[Action.PLAN_ACTIVATE],
                                      allowed_area_ids=[1])
        self.assertEqual(decide(scoped, Action.PLAN_ACTIVATE, AreaPolicy(1, True, 'L2'), sensitive=True), Outcome.DENY)
        with Session(self.engine) as session:
            with self.assertRaises(HTTPException) as raised:
                PlanService(session).generate_draft(date.fromisoformat(DAY), context=scoped)
            self.assertEqual(raised.exception.status_code, 403)
            with self.assertRaises(TypeError):
                Records(session, DailyPlan).update(draft.json()['id'], {'status': 'active'})
        self.request('GET', DAY_PATH, expected=404)
        self.assertEqual(self.audits(), [])

    def test_concurrent_generations_allocate_distinct_ordered_revisions(self):
        self.prepare_day()
        gate = Barrier(2)

        def create():
            gate.wait(timeout=5)
            return self.draft().json()['revision']

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create) for _ in range(2)]
            self.assertEqual(sorted(job.result(timeout=10) for job in futures), [1, 2])

    def test_postgresql_enforces_unique_date_revision_and_partial_unique_active(self):
        with self.engine.connect() as conn:
            self.assertIsNotNone(conn.scalar(text('SELECT to_regclass(:name)'), {'name': f'{self.schema}.daily_plans'}))
        self.prepare_day()
        first, second = self.draft(), self.draft()
        self.activate(first)
        from app.planning.models import DailyPlan
        for changes, constraint in (({'revision': 1}, 'daily_plans_date_revision'),
                                    ({'status': 'active', 'approved_at': datetime.now(UTC)}, 'daily_plans_one_active')):
            with self.subTest(constraint=constraint), self.assertRaises(IntegrityError) as raised:
                with Session(self.engine) as session, session.begin():
                    row = session.get(DailyPlan, second.json()['id'])
                    for field, value in changes.items():
                        setattr(row, field, value)
            self.assertEqual(raised.exception.orig.diag.constraint_name, constraint)

    def test_activation_and_close_rollback_when_audit_insert_fails(self):
        self.prepare_day()
        first = self.draft()
        self.activate(first)
        successor = self.draft()
        proposal = self.propose(successor)
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f'ALTER TABLE {self.schema}.operation_audit ADD CONSTRAINT reject_audit '
                                 "CHECK (operation NOT IN ('plan_activate', 'plan_close')) NOT VALID")
        self.approve(proposal, expected=500)
        self.assertEqual(self.request('GET', f'/api/proposals/{proposal["id"]}').json()['status'], 'pending')
        active = self.request('GET', DAY_PATH)
        self.assertEqual(active.json()['id'], first.json()['id'])
        self.assertEqual(self.request('GET', self.path(successor)).json()['status'], 'draft')
        self.request('POST', f'{self.path(first)}/close', headers={'If-Match': active.headers['ETag']}, expected=500)
        self.assertEqual(self.request('GET', DAY_PATH).json(), active.json())
        self.assertEqual(len(self.audits()), 1)
