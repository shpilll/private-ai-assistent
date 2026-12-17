import unittest
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.db.database import Base, make_engine
from app.db.models import Category, OperationAudit, Task
from app.learning.models import LearningRoadmap
from app.main import app
from http_helpers import owner_headers


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'analytics_test_' + uuid4().hex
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
        self.client = TestClient(app, headers=owner_headers(), raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def request(self, method, path, status=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    def zone(self, timezone):
        path = '/api/schedule/settings'
        tag = self.request('GET', path).headers['ETag']
        self.request('PATCH', path, headers={'If-Match': tag}, json={'timezone': timezone})

    def summary(self, start, end=None, **filters):
        return self.request('GET', '/api/activities/summary', params={
            'start_date': start, 'end_date': end or start, **filters,
        }).json()

    def test_calendar_dst_and_exact_clipping(self):
        self.zone('America/New_York')
        for previous, day, following, seconds in [
            ('2026-03-07T23:59:53-05:00', '2026-03-08', '2026-03-09T00:00:11-04:00', 82800),
            ('2026-10-31T23:59:53-04:00', '2026-11-01', '2026-11-02T00:00:11-05:00', 90000),
        ]:
            created = self.request('POST', '/api/activities', 201,
                                   json={'started_at': previous, 'ended_at': following})
            self.assertEqual(self.summary(day)['elapsed_seconds'], seconds)
            result = self.summary(previous[:10], following[:10])
            self.assertEqual([row['elapsed_seconds'] for row in result['days']], [7, seconds, 11])
            self.assertEqual(result['record_count'], 1)
            self.request('GET', f"/api/activities/{created.json()['id']}")

    def test_reported_date_unknown_and_excluded_states(self):
        self.zone('America/New_York')
        self.request('POST', '/api/activities', 201, json={'local_date': '2026-11-01', 'duration_seconds': 60})
        self.zone('UTC')
        created = datetime(2026, 11, 2, tzinfo=UTC)
        with self.engine.begin() as conn:
            for state in ('recorded', 'cancelled'):
                conn.execute(insert(Activity).values(outcome='Outcome', state=state, source='manual',
                                                    created_at=created, updated_at=created))
        timer_task = self.request('POST', '/api/tasks', 201, json={'title': 'Running'}).json()['id']
        self.request('POST', '/api/activity-timer', 201, json={'task_id': timer_task})
        self.assertEqual(self.summary('2026-11-01')['elapsed_seconds'], 60)
        unknown = self.summary('2026-11-02')
        self.assertEqual((unknown['elapsed_seconds'], unknown['record_count'], unknown['unknown_duration_count']),
                         (None, 1, 1))
        empty = self.summary('2026-11-03')
        self.assertEqual((empty['elapsed_seconds'], empty['record_count'], empty['unknown_duration_count']),
                         (None, 0, 0))

    def test_access_range_and_skipped_date(self):
        path = '/api/activities/summary'
        self.request('GET', path, 401, headers={'Authorization': 'Bearer unauthorized'})
        self.request('GET', '/api/learning/progress', 401, headers={'Authorization': 'Bearer unauthorized'})
        self.request('GET', path, 422, params={'start_date': '2026-01-01', 'end_date': '2026-02-01'})
        self.zone('Pacific/Apia')
        response = self.request('GET', path, 422, params={'start_date': '2011-12-30', 'end_date': '2011-12-30'})
        self.assertEqual(response.json()['detail']['code'], 'nonexistent_local_day')
        self.zone('America/St_Johns')
        response = self.request('GET', path, 422, params={'start_date': '2009-11-01', 'end_date': '2009-11-01'})
        self.assertEqual(response.json()['detail']['code'], 'disjoint_local_day')

    def test_activity_group_caps_filters_and_authoritative_completion(self):
        def task(title, status='done'):
            return self.request('POST', '/api/tasks', 201, json={'title': title, 'status': status}).json()['id']

        done, reopened, old = task('Done'), task('Reopened', 'todo'), task('Old')
        instant = datetime(2026, 1, 1, 23, 59, tzinfo=UTC)
        with self.engine.begin() as conn:
            conn.execute(update(Task).where(Task.id.in_([done, reopened])).values(completed_at=instant))
            conn.execute(update(Task).where(Task.id == old).values(completed_at=None))
        area = self.request('POST', '/api/categories', 201, json={'title': 'Area'}).json()['id']
        roadmap = self.request('POST', '/api/learning/roadmaps', 201,
                               json={'title': 'Roadmap', 'learning_goal': 'Practice', 'category_id': area}).json()
        topic = self.request('POST', '/api/learning/topics', 201,
                             json={'title': 'Topic', 'roadmap_id': roadmap['id']}).json()['id']
        with self.engine.begin() as conn:
            ids = conn.execute(insert(Category).returning(Category.id),
                               [{'title': f'Group {i}'} for i in range(52)]).scalars()
            conn.execute(insert(Activity), [
                dict(category_id=category, outcome='Outcome', state='recorded', source='manual',
                     created_at=instant, updated_at=instant)
                for category in ids
            ])
        self.request('POST', '/api/activities', 201, json={
            'started_at': '2026-01-01T22:00:00Z', 'ended_at': '2026-01-01T23:00:00Z',
            'task_id': done, 'learning_topic_id': topic, 'category_id': area,
        })
        with self.engine.connect() as conn:
            before = list(conn.execute(select(OperationAudit.id).order_by(OperationAudit.id)))
        result = self.summary('2026-01-01')
        self.assertEqual(result['timezone'], 'UTC')
        self.assertEqual(result, self.summary('2026-01-01'))
        self.assertEqual(result['record_count'], 53)
        self.assertEqual(result['completed_task_count'], 1)
        self.assertEqual(result['groups']['category']['total_groups'], 53)
        self.assertEqual(len(result['groups']['category']['items']), 50)
        self.assertEqual(result['groups']['task']['items'][0]['id'], None)
        scoped = self.summary('2026-01-01', task_id=done, topic_id=topic)
        self.assertEqual((scoped['elapsed_seconds'], scoped['record_count'], scoped['completed_task_count']),
                         (3600, 1, 1))
        self.assertEqual(self.summary('2026-01-01', topic_id=topic + 1)['completed_task_count'], 0)
        self.assertEqual(self.summary('2026-01-02')['completed_task_count'], 0)
        with self.engine.connect() as conn:
            self.assertEqual(list(conn.execute(select(OperationAudit.id).order_by(OperationAudit.id))), before)

    def test_learning_progress_archive_draft_scope_and_no_writes(self):
        path = '/api/learning'
        area = self.request('POST', '/api/categories', 201, json={'title': 'Learning'}).json()['id']
        roadmap = self.request('POST', path + '/roadmaps', 201, json={
            'title': 'Draft', 'learning_goal': 'Practice', 'category_id': area,
        })
        roadmap_id = roadmap.json()['id']
        topic = self.request('POST', path + '/topics', 201, json={'title': 'Topic', 'roadmap_id': roadmap_id})
        topic_path = path + f"/topics/{topic.json()['id']}"
        self.request('POST', topic_path + '/records', 201, headers={'If-Match': topic.headers['ETag']},
                     json={'kind': 'study', 'local_date': '2026-01-01', 'status': 'in_progress'})
        archived = self.request('POST', path + '/topics', 201, json={'title': 'Archived', 'roadmap_id': roadmap_id})
        self.request('DELETE', path + f"/topics/{archived.json()['id']}", 204,
                     headers={'If-Match': archived.headers['ETag']})
        with self.engine.connect() as conn:
            before = list(conn.execute(select(OperationAudit.id)))
        result = self.request('GET', path + '/progress', params={'roadmap_id': roadmap_id}).json()
        self.assertEqual(result, {'total_topics': 1, 'status_counts': {
            'not_started': 0, 'in_progress': 1, 'mastered': 0, 'needs_review': 0,
        }})
        self.assertEqual(self.request('GET', path + '/progress', params={'roadmap_id': roadmap_id + 1})
                         .json()['total_topics'], 0)
        with self.engine.connect() as conn:
            self.assertEqual(list(conn.execute(select(OperationAudit.id))), before)
        topic_id = topic.json()['id']
        self.assertEqual(self.request('GET', path + '/progress', params={'topic_id': topic_id}).json(), result)
        with self.engine.begin() as conn:
            conn.execute(update(LearningRoadmap).where(LearningRoadmap.id == roadmap_id).values(status='archived'))
        self.assertEqual(self.request('GET', path + '/progress').json()['total_topics'], 0)
