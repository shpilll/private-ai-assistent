from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.db.models import OperationAudit, TaskStatusHistory
from app.db.database import Base, make_engine
from app.main import app
from http_helpers import owner_headers


PATH = '/api/activities'
DAY = {'local_date': '2026-01-03', 'duration_seconds': 5400}
TIMED = {'started_at': '2026-01-03T18:00:00+07:00', 'ended_at': '2026-01-03T18:20:00+07:00'}


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'activity_test_' + uuid4().hex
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

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def request(self, method, path, status=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    def test_owner_and_duration_without_exact_times(self):
        self.request('GET', PATH, 401, headers={'Authorization': 'Bearer unauthorized'})
        response = self.request('POST', PATH, 201, json=DAY)
        row = response.json()
        self.assertEqual((row['local_date'], row['duration_seconds']), ('2026-01-03', 5400))
        self.assertIsNone(row['started_at'])
        self.assertIsNone(row['ended_at'])
        self.assertEqual(row['day_start_at'], '2026-01-03T00:00:00Z')
        self.assertEqual(row['day_end_at'], '2026-01-04T00:00:00Z')
        for data in ({}, {'task_id': 999, **DAY}, {'category_id': 999, **DAY}, {**DAY, **TIMED},
                     {'started_at': TIMED['started_at']}, {**DAY, 'state': 'running'},
                     {**DAY, 'comment': 'a\x00b', 'duration_seconds': 600}, {**DAY, 'outcome': 'x' * 2001}):
            self.request('POST', PATH, 422, json=data)

    def test_timing_task_reference_etag_and_cancel(self):
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Task', 'estimated_minutes': 90})
        task_id = task.json()['id']
        created = self.request('POST', PATH, 201, json={**TIMED, 'task_id': task_id})
        self.assertEqual(created.json()['duration_seconds'], 1200)
        self.assertEqual(created.json()['started_at'], '2026-01-03T11:00:00Z')
        path = f"{PATH}/{created.json()['id']}"
        tag = created.headers['ETag']
        task_path = f'/api/tasks/{task_id}'
        task_tag = self.request('GET', task_path).headers['ETag']
        self.request('DELETE', task_path, 204, headers={'If-Match': task_tag})
        self.assertIsNone(self.request('GET', path).json()['task_id'])
        self.request('PATCH', path, 412, headers={'If-Match': tag}, json={'comment': 'corrected'})
        current = self.request('GET', path)
        self.request('PATCH', path, 428, json={'comment': 'corrected'})
        fixed = self.request('PATCH', path, headers={'If-Match': current.headers['ETag']},
                             json={'comment': 'corrected'})
        self.assertEqual(fixed.json()['comment'], 'corrected')
        self.assertEqual(fixed.json()['duration_seconds'], 1200)
        self.request('DELETE', path, 204, headers={'If-Match': fixed.headers['ETag']})
        cancelled = self.request('GET', path)
        self.assertEqual(cancelled.json()['state'], 'cancelled')
        self.assertEqual(self.request('GET', PATH).json(), [])
        self.request('PATCH', path, 409, headers={'If-Match': cancelled.headers['ETag']},
                     json={'comment': None})

    def test_overlapping_half_open_intervals_and_duration_identity(self):
        self.request('POST', PATH, 201, json=TIMED)
        self.request('POST', PATH, 409, json=TIMED)
        self.request('POST', PATH, 201, json={**TIMED, 'started_at': TIMED['ended_at'],
                                             'ended_at': '2026-01-03T18:40:00+07:00'})
        self.request('POST', PATH, 409, json=DAY)
        category = self.request('POST', '/api/categories', 201, json={'title': 'Other Area'}).json()
        separate = {**DAY, 'category_id': category['id']}
        first = self.request('POST', PATH, 201, json=separate).json()
        self.request('POST', PATH, 409, json=separate)
        newest = self.request('POST', PATH, 201, json={**separate, 'duration_seconds': 600}).json()
        self.assertEqual([row['id'] for row in self.request('GET', PATH, params={
            'category_id': category['id'], 'limit': 1, 'offset': 1,
        }).json()], [first['id']])
        self.assertGreater(newest['id'], first['id'])


    def test_calendar_changes_preserve_reported_bounds_and_dst_uses_actual_seconds(self):
        settings = '/api/schedule/settings'
        before = self.request('GET', settings)
        configured = self.request('PATCH', settings, headers={'If-Match': before.headers['ETag']},
                                  json={'timezone': 'America/New_York'})
        reported = self.request('POST', PATH, 201, json={'local_date': '2026-11-01', 'duration_seconds': 60})
        row = reported.json()
        self.assertEqual(row['day_start_at'], '2026-11-01T04:00:00Z')
        self.assertEqual(row['day_end_at'], '2026-11-02T05:00:00Z')
        self.request('PATCH', settings, headers={'If-Match': configured.headers['ETag']},
                     json={'timezone': 'UTC'})
        self.request('POST', PATH, 409, json={'started_at': '2026-11-02T04:30:00Z',
                                             'ended_at': '2026-11-02T04:40:00Z'})
        self.request('POST', PATH, 201, json={'started_at': '2026-11-02T05:00:00Z',
                                             'ended_at': '2026-11-02T05:10:00Z'})
        self.request('DELETE', f"{PATH}/{row['id']}", 204, headers={'If-Match': reported.headers['ETag']})
        folded = self.request('POST', PATH, 201, json={'started_at': '2026-11-01T01:15:00-04:00',
                                                       'ended_at': '2026-11-01T01:15:00-05:00'})
        self.assertEqual(folded.json()['duration_seconds'], 3600)

    def test_task_area_resolution_and_timing_replacement(self):
        area = self.request('POST', '/api/categories', 201, json={'title': 'Area'}).json()
        other = self.request('POST', '/api/categories', 201, json={'title': 'Other'}).json()
        goal = self.request('POST', '/api/goals', 201, json={'title': 'Goal', 'category_id': area['id']}).json()
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Task', 'goal_id': goal['id']}).json()
        entries = {**DAY, 'task_id': task['id']}
        self.request('POST', PATH, 422, json={**entries, 'category_id': other['id']})
        created = self.request('POST', PATH, 201, json={**entries, 'outcome': 'Initial'})
        row = created.json()
        self.assertEqual(row['category_id'], area['id'])
        path = f"{PATH}/{row['id']}"
        match = {'If-Match': created.headers['ETag']}
        self.request('PATCH', path, 422, headers=match, json={'duration_seconds': 600})
        fixed = self.request('PATCH', path, headers=match, json={**TIMED, 'outcome': None})
        self.assertIsNone(fixed.json()['local_date'])
        self.assertIsNone(fixed.json()['day_start_at'])
        self.assertIsNone(fixed.json()['outcome'])
        self.assertEqual(fixed.json()['duration_seconds'], 1200)
        self.assertEqual(fixed.json()['version'], row['version'] + 1)

    def test_database_checks_and_serialize_concurrent_actual_intervals(self):
        barrier = Barrier(2)

        def create():
            client = TestClient(app, headers=owner_headers(), raise_server_exceptions=False)
            try:
                barrier.wait(timeout=10)
                return client.post(PATH, json=TIMED).status_code
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: create(), range(2))), [201, 409])
        with self.engine.connect() as conn:
            audits = conn.execute(select(OperationAudit.operation, OperationAudit.result)
                                  .where(OperationAudit.object_type == 'activity')).all()
        self.assertEqual(audits, [('activity_create', 'applied')])

        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.execute(Activity.__table__.update().values(duration_seconds=1))
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            running = dict(source='timer', state='running', started_at=TIMED['started_at'],
                           created_at=TIMED['started_at'], updated_at=TIMED['started_at'])
            conn.execute(insert(Activity), [running, running])

    def test_repeating_task_preserves_historical_area_but_explicit_conflict_is_rejected(self):
        area_a = self.request('POST', '/api/categories', 201, json={'title': 'Original'}).json()['id']
        area_b = self.request('POST', '/api/categories', 201, json={'title': 'New'}).json()['id']
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Task', 'category_id': area_a}).json()['id']
        created = self.request('POST', PATH, 201, json={**DAY, 'task_id': task})
        task_path = f'/api/tasks/{task}'
        self.request('PATCH', task_path, headers={'If-Match': self.request('GET', task_path).headers['ETag']},
                     json={'category_id': area_b})
        path = f"{PATH}/{created.json()['id']}"
        match = {'If-Match': created.headers['ETag']}
        repeated = self.request('PATCH', path, headers=match, json={'task_id': task})
        self.assertEqual((repeated.json()['task_id'], repeated.json()['category_id']), (task, area_a))
        self.assertEqual(repeated.headers['ETag'], created.headers['ETag'])
        self.request('PATCH', path, 422, headers=match, json={'task_id': task, 'category_id': area_a})

    def test_reassignment_preserves_omitted_area_for_unclassified_task(self):
        area_a = self.request('POST', '/api/categories', 201, json={'title': 'Fallback'}).json()['id']
        area_b = self.request('POST', '/api/categories', 201, json={'title': 'Destination'}).json()['id']
        original = self.request('POST', '/api/tasks', 201,
                                json={'title': 'Original', 'category_id': area_a}).json()['id']
        unclassified = self.request('POST', '/api/tasks', 201, json={'title': 'Unclassified'}).json()['id']
        destination = self.request('POST', '/api/tasks', 201,
                                   json={'title': 'Destination', 'category_id': area_b}).json()['id']
        created = self.request('POST', PATH, 201, json={**DAY, 'task_id': original})
        path = f"{PATH}/{created.json()['id']}"
        moved = self.request('PATCH', path, headers={'If-Match': created.headers['ETag']},
                             json={'task_id': unclassified})
        self.assertEqual((moved.json()['task_id'], moved.json()['category_id']), (unclassified, area_a))
        cleared = self.request('PATCH', path, headers={'If-Match': moved.headers['ETag']},
                               json={'category_id': None})
        self.assertEqual((cleared.json()['task_id'], cleared.json()['category_id']), (unclassified, None))
        moved_again = self.request('PATCH', path, headers={'If-Match': cleared.headers['ETag']},
                                   json={'task_id': destination})
        self.assertEqual((moved_again.json()['task_id'], moved_again.json()['category_id']), (destination, area_b))

    def test_timer_serialization_replay_and_cancellation(self):
        timer = '/api/activity-timer'
        tasks = [self.request('POST', '/api/tasks', 201, json={'title': title}).json()['id']
                 for title in ('First', 'Second')]
        barrier = Barrier(2)

        def start(task_id):
            client = TestClient(app, headers=owner_headers(), raise_server_exceptions=False)
            try:
                barrier.wait(timeout=10)
                return client.post(timer, json={'task_id': task_id}).status_code
            finally:
                client.close()

        now = datetime(2026, 11, 1, 5, 59, 59, tzinfo=UTC)
        with patch('app.activity.service.datetime', wraps=datetime) as clock:
            clock.now.return_value = now
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(start, tasks)), [201, 409])
            current = self.request('GET', timer)
            row = current.json()
            timer_id, task_id = row['id'], row['task_id']
            stop = f'{timer}/{timer_id}/stop'
            self.request('POST', stop, 409)
            self.request('POST', PATH, 409, json={
                'started_at': '2026-11-01T06:00:00Z', 'ended_at': '2026-11-01T06:01:00Z',
            })
            settings = self.request('GET', '/api/schedule/settings')
            self.request('PATCH', '/api/schedule/settings', headers={'If-Match': settings.headers['ETag']},
                         json={'timezone': 'America/New_York'})
            clock.now.return_value = now + timedelta(seconds=2)
            result = self.request('POST', stop)
            self.assertEqual(result.json()['ended_at'], '2026-11-01T06:00:01Z')
            self.assertEqual(result.json()['duration_seconds'], 2)
            self.assertIsNone(self.request('GET', timer).json())
            self.assertNotEqual(self.request('GET', f'/api/tasks/{task_id}').json()['status'], 'done')
            self.request('POST', PATH, 409, json={
                'task_id': task_id, 'local_date': '2026-11-01', 'duration_seconds': 60,
            })
            clock.now.return_value = now + timedelta(minutes=5)
            new = self.request('POST', timer, 201, json={'task_id': task_id})
            replay = self.request('POST', stop)
            self.assertEqual(replay.json(), result.json())
            self.assertEqual(replay.headers['ETag'], result.headers['ETag'])
            self.assertEqual(self.request('GET', timer).json()['id'], new.json()['id'])
            with self.engine.connect() as conn:
                self.assertEqual(conn.scalar(select(func.count()).select_from(Activity)), 2)
                self.assertEqual(conn.scalar(select(func.count()).select_from(OperationAudit).where(
                    OperationAudit.operation == 'timer_stop', OperationAudit.object_id == timer_id,
                )), 1)
            fixed = self.request('PATCH', f'{PATH}/{timer_id}', headers={'If-Match': result.headers['ETag']},
                                 json={'outcome': 'Verified'})
            self.assertEqual(fixed.json()['outcome'], 'Verified')
            new_id = new.json()['id']
            self.request('DELETE', f'{timer}/{new_id}', 428)
            self.request('DELETE', f'{timer}/{new_id}', 204, headers={'If-Match': new.headers['ETag']})
            self.assertEqual(self.request('GET', f'{PATH}/{new_id}').json()['state'], 'cancelled')
            self.request('POST', f'{timer}/{new_id}/stop', 409)
            with self.engine.connect() as conn:
                self.assertEqual(conn.scalar(select(func.count()).select_from(OperationAudit).where(
                    OperationAudit.operation == 'activity_cancel', OperationAudit.object_id == new_id,
                )), 1)

    def test_completion_and_activity_share_one_transaction(self):
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Combined', 'estimated_minutes': 90}).json()
        task_path = f"/api/tasks/{task['id']}"
        target = f'{task_path}/complete-with-activity'
        match = {'If-Match': self.request('GET', task_path).headers['ETag']}
        self.request('POST', target, 428, json=TIMED)
        self.request('POST', target, 412, headers={'If-Match': '"stale"'}, json=TIMED)
        self.request('POST', PATH, 201, json=TIMED)
        self.request('POST', target, 409, headers=match, json=TIMED)
        # Reject the activity audit inside PostgreSQL after the task has been updated and flushed.
        with self.engine.begin() as conn:
            conn.exec_driver_sql(
                f"ALTER TABLE {self.schema}.operation_audit ADD CONSTRAINT test_reject_activity "
                "CHECK (object_type <> 'activity' OR object_id = 1)"
            )
        self.request('POST', target, 500, headers=match, json={'outcome': 'Verified'})
        self.assertEqual(self.request('GET', task_path).json(), task)
        with self.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(func.count()).select_from(TaskStatusHistory)), 0)
            self.assertEqual(conn.scalar(select(func.count()).select_from(Activity)), 1)
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"ALTER TABLE {self.schema}.operation_audit DROP CONSTRAINT test_reject_activity")
        recorded = self.request('POST', target, headers=match, json={'outcome': 'Verified', 'comment': 'Done'}).json()
        self.assertEqual(recorded['task']['status'], 'done')
        self.assertEqual(recorded['activity']['task_id'], task['id'])
        self.assertEqual(recorded['activity']['outcome'], 'Verified')
        self.assertEqual(recorded['activity']['comment'], 'Done')
        self.assertIsNone(recorded['activity']['duration_seconds'])
        current = self.request('GET', task_path)
        self.request('POST', target, 409, headers={'If-Match': current.headers['ETag']}, json={'outcome': 'Again'})
        other = self.request('POST', '/api/tasks', 201, json={'title': 'Ordinary', 'estimated_minutes': 40}).json()
        self.request('PATCH', f"/api/tasks/{other['id']}", json={'status': 'done'})
        with self.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(func.count()).select_from(TaskStatusHistory)), 2)
            self.assertEqual(conn.scalar(select(func.count()).select_from(Activity)), 2)

    def test_complete_with_timing_or_without_activity(self):
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Timed'}).json()
        path = f"/api/tasks/{task['id']}"
        match = {'If-Match': self.request('GET', path).headers['ETag']}
        target = f'{path}/complete-with-activity'
        self.request('POST', target, 422, headers=match, json={**TIMED, 'task_id': task['id'] + 1})
        response = self.request('POST', target, headers=match, json=TIMED)
        self.assertEqual(response.json()['activity']['duration_seconds'], 1200)
        self.assertEqual(response.json()['task']['status'], 'done')
        self.assertEqual(response.headers['ETag'], self.request('GET', path).headers['ETag'])
        other = self.request('POST', '/api/tasks', 201, json={'title': 'Untimed'}).json()
        path = f"/api/tasks/{other['id']}"
        result = self.request('POST', f'{path}/complete-with-activity',
                              headers={'If-Match': self.request('GET', path).headers['ETag']}).json()
        self.assertEqual(result['task']['status'], 'done')
        self.assertIsNone(result['activity'])

    def test_timer_refuses_subsecond_stop_across_a_second_boundary(self):
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Timer'}).json()
        start = datetime(2026, 1, 1, 0, 0, 0, 900000, tzinfo=UTC)
        with patch('app.activity.service.datetime', wraps=datetime) as clock:
            clock.now.return_value = start
            row = self.request('POST', '/api/activity-timer', 201, json={'task_id': task['id']}).json()
            stop = f"/api/activity-timer/{row['id']}/stop"
            clock.now.return_value = start + timedelta(milliseconds=200)
            self.request('POST', stop, 409)
            self.assertEqual(self.request('GET', '/api/activity-timer').json(), row)
            clock.now.return_value = start + timedelta(seconds=1)
            self.assertEqual(self.request('POST', stop).json()['duration_seconds'], 1)

    def test_timer_cancellation_keeps_update_timestamp_monotonic(self):
        task = self.request('POST', '/api/tasks', 201, json={'title': 'Timer'}).json()
        start = datetime(2026, 1, 1, 0, 0, 0, 100000, tzinfo=UTC)
        with patch('app.activity.service.datetime', wraps=datetime) as clock:
            for delay, expected in ((200, '2026-01-01T00:00:00.300000Z'), (-200, '2026-01-01T00:00:00.100000Z')):
                with self.subTest(delay=delay):
                    clock.now.return_value = start
                    result = self.request('POST', '/api/activity-timer', 201, json={'task_id': task['id']})
                    record_id = result.json()['id']
                    clock.now.return_value = start + timedelta(milliseconds=delay)
                    self.request('DELETE', f'/api/activity-timer/{record_id}', 204,
                                 headers={'If-Match': result.headers['ETag']})
                    row = self.request('GET', f'{PATH}/{record_id}').json()
                    self.assertEqual(row['updated_at'], expected)
