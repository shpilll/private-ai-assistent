from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, insert
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.activity.service import activity_etag
from app.db.database import Base, database_url, make_engine
from app.db.models import Document
from app.knowledge.service import strong_etag
from app.learning.models import LearningTopic
from app.main import app
from http_helpers import owner_headers


PATH = '/api/activities'
DAY = {'local_date': '2026-01-03', 'duration_seconds': 5400}


class LearningTests(unittest.TestCase):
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


    def test_owner_hierarchy_archive_and_activity(self):
        roadmaps = '/api/learning/roadmaps'
        topics = '/api/learning/topics'
        self.request('GET', roadmaps, 401, headers={'Authorization': 'Bearer unauthorized'})
        category = self.request('POST', '/api/categories', 201, json={'title': 'Study'}).json()['id']
        payload = {'title': 'Roadmap', 'category_id': category, 'learning_goal': 'Practice'}
        self.request('POST', roadmaps, 422, json={**payload, 'category_id': 999})
        roadmap = self.request('POST', roadmaps, 201, json=payload)
        other = self.request('POST', roadmaps, 201, json=payload).json()['id']
        roadmap_id = roadmap.json()['id']
        parent = self.request('POST', topics, 201, json={'roadmap_id': roadmap_id, 'title': 'Parent', 'position': 10})
        parent_id = parent.json()['id']
        child_data = {'roadmap_id': roadmap_id, 'parent_id': parent_id, 'title': 'Child', 'position': 2}
        child = self.request('POST', topics, 201, json=child_data)
        child_id = child.json()['id']
        self.request('POST', topics, 422, json={**child_data, 'roadmap_id': other})
        self.assertEqual([r['id'] for r in self.request('GET', topics, params={'roadmap_id': roadmap_id}).json()],
                         [child_id, parent_id])
        parent_path = f'{topics}/{parent_id}'
        child_path = f'{topics}/{child_id}'
        parent_tag = {'If-Match': parent.headers['ETag']}
        child_tag = {'If-Match': child.headers['ETag']}
        self.request('PATCH', parent_path, 422, headers=parent_tag, json={'parent_id': child_id})
        self.request('PATCH', parent_path, 422, headers=parent_tag, json={'parent_id': parent_id})
        self.request('PATCH', parent_path, 422, headers=parent_tag, json={'linked_note_ids': [999]})
        self.request('DELETE', parent_path, 409, headers=parent_tag)
        self.request('DELETE', f'{roadmaps}/{roadmap_id}', 409, headers={'If-Match': roadmap.headers['ETag']})
        activity = self.request('POST', PATH, 201, json={**DAY, 'learning_topic_id': child_id})
        self.assertEqual(activity.json()['category_id'], category)
        task_id = self.request('POST', '/api/tasks', 201, json={'title': 'Study task'}).json()['id']
        timer = self.request('POST', '/api/activity-timer', 201,
                             json={'task_id': task_id, 'learning_topic_id': child_id})
        self.assertEqual(timer.json()['category_id'], category)
        self.assertEqual(timer.json()['learning_topic_id'], child_id)
        self.request('DELETE', child_path, 204, headers=child_tag)
        self.request('PATCH', child_path, 412, headers=child_tag, json={'title': 'Stale'})
        self.assertTrue(self.request('GET', child_path).json()['archived'])
        self.request('POST', PATH, 422, json={**DAY, 'learning_topic_id': child_id})
        activity_path = f"{PATH}/{activity.json()['id']}"
        changed = self.request('PATCH', activity_path, headers={'If-Match': activity.headers['ETag']},
                               json={'comment': 'Historical'})
        self.assertEqual(changed.json()['learning_topic_id'], child_id)
        cleared = self.request('PATCH', activity_path, headers={'If-Match': changed.headers['ETag']},
                               json={'learning_topic_id': None})
        self.assertIsNone(cleared.json()['learning_topic_id'])
    def test_links_area_deletion_and_exact_etags(self):
        roadmaps = '/api/learning/roadmaps'
        topics = '/api/learning/topics'
        area = self.request('POST', '/api/categories', 201, json={'title': 'First area'})
        area_id = area.json()['id']
        other_id = self.request('POST', '/api/categories', 201, json={'title': 'Other area'}).json()['id']
        roadmap = self.request('POST', roadmaps, 201, json={
            'title': 'Roadmap', 'category_id': area_id, 'learning_goal': 'Practice', 'status': 'active',
        })
        task_id = self.request('POST', '/api/tasks', 201, json={
            'title': 'Other task', 'category_id': other_id,
        }).json()['id']
        note_id = self.request('POST', '/api/notes', 201, json={
            'title': 'Note', 'body': 'Study notes', 'category_id': other_id,
        }).json()['id']
        with self.engine.begin() as conn:
            doc_id = conn.scalar(insert(Document).values(
                title='Document', body='Study material', category_id=other_id,
            ).returning(Document.id))
        data = {'roadmap_id': roadmap.json()['id'], 'title': 'Topic'}
        for field, value in [('linked_task_ids', task_id), ('linked_note_ids', note_id),
                             ('linked_document_ids', doc_id)]:
            self.request('POST', topics, 422, json={**data, field: [value]})
            self.request('POST', topics, 422, json={**data, field: [99999]})
        matching_note = self.request('POST', '/api/notes', 201, json={
            'title': 'Exact note', 'body': 'Study notes', 'category_id': area_id,
        })
        matching_note_id = matching_note.json()['id']
        topic = self.request('POST', topics, 201, json={**data, 'linked_note_ids': [matching_note_id]})
        topic_id = topic.json()['id']
        topic_path = f'{topics}/{topic_id}'
        self.request('DELETE', f'/api/notes/{matching_note_id}', 204)
        self.assertEqual(self.request('GET', topic_path).json()['linked_note_ids'], [matching_note_id])
        self.request('POST', PATH, 422, json={**DAY, 'category_id': other_id, 'learning_topic_id': topic_id})
        self.request('POST', PATH, 422, json={**DAY, 'task_id': task_id, 'learning_topic_id': topic_id})
        unrelated = self.request('POST', PATH, 201, json={**DAY, 'category_id': other_id})
        unrelated_path = f"{PATH}/{unrelated.json()['id']}"
        headers = {'If-Match': unrelated.headers['ETag']}
        self.request('PATCH', unrelated_path, 422, headers=headers, json={'learning_topic_id': topic_id})
        attached = self.request('PATCH', unrelated_path, headers=headers,
                                json={'learning_topic_id': topic_id, 'category_id': None})
        self.assertEqual(attached.json()['category_id'], area_id)
        category_path = f'/api/categories/{area_id}'
        category_tag = self.request('GET', category_path).headers['ETag']
        self.request('DELETE', category_path, 204, headers={'If-Match': category_tag})
        roadmap_path = f"{roadmaps}/{roadmap.json()['id']}"
        self.assertIsNone(self.request('GET', roadmap_path).json()['category_id'])
        self.request('PATCH', roadmap_path, 412, headers={'If-Match': roadmap.headers['ETag']}, json={'title': 'Stale'})
        self.assertEqual(self.request('GET', unrelated_path).json()['learning_topic_id'], topic_id)
        with self.engine.begin() as conn:
            conn.execute(delete(LearningTopic).where(LearningTopic.id == topic_id))
        self.assertIsNone(self.request('GET', unrelated_path).json()['learning_topic_id'])

    def test_concurrent_topic_patch_and_archive_have_one_exact_winner(self):
        roadmaps = '/api/learning/roadmaps'
        topics = '/api/learning/topics'
        area = self.request('POST', '/api/categories', 201, json={'title': 'Area'}).json()['id']
        roadmap = self.request('POST', roadmaps, 201, json={
            'title': 'Roadmap', 'category_id': area, 'learning_goal': 'Practice',
        })
        topic = self.request('POST', topics, 201, json={'roadmap_id': roadmap.json()['id'], 'title': 'Topic'})
        topic_path = f"{topics}/{topic.json()['id']}"
        etag = topic.headers['ETag']
        self.request('DELETE', topic_path, 428)
        for tag in ('*', f'W/{etag}', f'{etag}, {etag}'):
            self.request('DELETE', topic_path, 412, headers={'If-Match': tag})
        barrier = Barrier(2)

        def mutate(method):
            barrier.wait(timeout=10)
            kwargs = {'json': {'title': 'Changed'}} if method == 'PATCH' else {}
            return self.client.request(method, topic_path, headers={'If-Match': etag}, **kwargs)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(mutate, ['PATCH', 'DELETE']))
        self.assertIn(sorted(r.status_code for r in responses), ([200, 412], [204, 412]))
        current = self.request('GET', topic_path)
        self.assertEqual(current.json()['version'], 2)
        if not current.json()['archived']:
            self.request('DELETE', topic_path, 204, headers={'If-Match': current.headers['ETag']})
        self.assertEqual(self.request('GET', topics).json(), [])
        roadmap_path = f"{roadmaps}/{roadmap.json()['id']}"
        self.request('DELETE', roadmap_path, 204, headers={'If-Match': roadmap.headers['ETag']})
        self.assertEqual(self.request('GET', roadmaps).json(), [])
        current = self.request('GET', topic_path)
        self.request('PATCH', topic_path, 409, headers={'If-Match': current.headers['ETag']}, json={'archived': False})
        archived_roadmap = self.request('GET', roadmap_path)
        self.request('PATCH', roadmap_path, headers={'If-Match': archived_roadmap.headers['ETag']},
                     json={'status': 'active'})
        restored = self.request('PATCH', topic_path, headers={'If-Match': current.headers['ETag']},
                                json={'archived': False, 'next_review_on': '2026-12-19'})
        self.assertEqual((restored.json()['status'], restored.json()['next_review_on']), ('not_started', '2026-12-19'))


    def test_restore_revalidates_surviving_links_and_allows_explicit_repair(self):
        roadmaps = '/api/learning/roadmaps'
        topics = '/api/learning/topics'
        original_area = self.request('POST', '/api/categories', 201, json={'title': 'First area'}).json()['id']
        new_area = self.request('POST', '/api/categories', 201, json={'title': 'New area'}).json()['id']
        roadmap = self.request('POST', roadmaps, 201, json={
            'title': 'Roadmap', 'category_id': original_area, 'learning_goal': 'Practice',
        })
        old_task = self.request('POST', '/api/tasks', 201, json={
            'title': 'Old area task', 'category_id': original_area,
        }).json()['id']
        new_task = self.request('POST', '/api/tasks', 201, json={
            'title': 'New area task', 'category_id': new_area,
        }).json()['id']
        removed_note = self.request('POST', '/api/notes', 201, json={
            'title': 'Removed note', 'body': 'Study notes', 'category_id': original_area,
        }).json()['id']
        topic = self.request('POST', topics, 201, json={
            'title': 'Topic', 'roadmap_id': roadmap.json()['id'],
            'linked_task_ids': [old_task], 'linked_note_ids': [removed_note],
        })
        topic_path = f"{topics}/{topic.json()['id']}"
        roadmap_path = f"{roadmaps}/{roadmap.json()['id']}"
        roadmap_headers = {'If-Match': roadmap.headers['ETag']}
        self.request('PATCH', roadmap_path, 422, headers=roadmap_headers, json={'category_id': new_area})
        self.request('DELETE', topic_path, 204, headers={'If-Match': topic.headers['ETag']})
        self.request('DELETE', f'/api/notes/{removed_note}', 204)
        self.request('PATCH', roadmap_path, headers=roadmap_headers, json={'category_id': new_area})
        archived = self.request('GET', topic_path)
        headers = {'If-Match': archived.headers['ETag']}
        self.request('PATCH', topic_path, 422, headers=headers, json={'archived': False})
        self.request('PATCH', topic_path, 422, headers=headers, json={
            'archived': False, 'linked_task_ids': [new_task], 'linked_document_ids': [99999],
        })
        restored = self.request('PATCH', topic_path, headers=headers, json={
            'archived': False, 'linked_task_ids': [new_task], 'linked_note_ids': [removed_note],
        }).json()
        self.assertEqual(restored['linked_task_ids'], [new_task])
        self.assertEqual(restored['linked_note_ids'], [removed_note])
        self.assertFalse(restored['archived'])


class LearningMigrationTests(unittest.TestCase):
    def setUp(self):
        name = 'learning_migration_' + uuid4().hex
        url = database_url()
        admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
        self.addCleanup(admin.dispose)
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE {name}')

        def drop_database():
            with admin.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE {name}')

        self.addCleanup(drop_database)
        self.engine = create_engine(url.set(database=name))
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.dict(os.environ, POSTGRES_DB=name))
        self.config = Config('alembic.ini')
        command.upgrade(self.config, '0016_activity_tracker')
        with self.engine.begin() as conn:
            self.legacy = dict(conn.exec_driver_sql("""
                INSERT INTO activities(source, state, created_at, updated_at, version, outcome)
                VALUES ('manual', 'recorded', '2026-02-01 02:00:00+00', '2026-02-02 02:00:00+00', 7, 'Retained')
                RETURNING *
            """).mappings().one())

    def test_populated_activity_downgrade_is_blocked(self):
        with self.assertRaisesRegex(RuntimeError, 'restore a verified pre-upgrade backup'):
            command.downgrade(self.config, '0015_owner_action_proposals')
        with self.engine.connect() as conn:
            self.assertEqual(dict(conn.exec_driver_sql('SELECT * FROM activities').mappings().one()), self.legacy)

    def test_legacy_activity_validator_and_new_learning_rows_survive_blocked_downgrade(self):
        engine, config, legacy = self.engine, self.config, self.legacy
        tag = strong_etag('activities', legacy)
        command.upgrade(config, '0017_learning_tracker')
        with Session(engine) as session:
            activity = session.get(Activity, legacy['id'])
            self.assertIsNone(activity.learning_topic_id)
            self.assertEqual(activity_etag(activity), tag)
        with engine.connect() as conn:
            upgraded = dict(conn.exec_driver_sql('SELECT * FROM activities').mappings().one())
            self.assertIsNone(upgraded.pop('learning_topic_id'))
            self.assertEqual(upgraded, legacy)
        with engine.begin() as conn:
            roadmap_id = conn.exec_driver_sql(
                "INSERT INTO learning_roadmaps(title, category_id, learning_goal, status, created_at, updated_at) "
                "VALUES ('Roadmap', (SELECT min(id) FROM categories), 'Study', 'active', now(), now()) RETURNING id"
            ).scalar_one()
            topic_id = conn.exec_driver_sql(
                "INSERT INTO learning_topics(roadmap_id, title, position, status, created_at, updated_at, "
                "linked_task_ids, linked_note_ids, linked_document_ids) "
                "VALUES (%s, 'Topic', 0, 'not_started', now(), now(), '{}', '{}', '{}') RETURNING id",
                (roadmap_id,),
            ).scalar_one()
            conn.exec_driver_sql('UPDATE activities SET learning_topic_id=%s', (topic_id,))
        with self.assertRaisesRegex(RuntimeError, 'restore a verified pre-upgrade backup'):
            command.downgrade(config, '0016_activity_tracker')
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql('SELECT id FROM learning_roadmaps').scalar_one(), roadmap_id)
            self.assertEqual(conn.exec_driver_sql('SELECT id FROM learning_topics').scalar_one(), topic_id)
            retained = dict(conn.exec_driver_sql('SELECT * FROM activities').mappings().one())
            self.assertEqual(retained.pop('learning_topic_id'), topic_id)
            self.assertEqual(retained, legacy)
