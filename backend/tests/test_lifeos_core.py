from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json
import unittest
from urllib.error import HTTPError
from urllib.request import Request

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.db.database import make_engine
from app.db.models import Task, TaskStatusHistory
from app.policy import _issue_owner_context
from http_helpers import owner_headers, owner_urlopen


class CoreTests(unittest.TestCase):
    def http(self, method, path, data=None, expected=200, tag=None):
        headers = {'Content-Type': 'application/json'}
        if tag is not None:
            headers['If-Match'] = tag
        request = Request('http://127.0.0.1:8000/api/' + path,
                          data=json.dumps(data).encode() if data is not None else None,
                          method=method, headers=headers)
        try:
            response = owner_urlopen(request)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            self.assertEqual(response.status, expected, body)
            return (json.loads(body) if body else None), response.headers.get('ETag')

    def create(self, resource, **values):
        row, _ = self.http('POST', resource, {'title': 'Core test', **values}, 201)
        path = f'{resource}/{row["id"]}'
        self.addCleanup(self.cleanup, path)
        return path, row

    def cleanup(self, path):
        try:
            response = owner_urlopen('http://127.0.0.1:8000/api/' + path)
        except HTTPError as error:
            if error.code == 404:
                return
            raise
        with response:
            tag = response.headers.get('ETag')
        self.http('DELETE', path, expected=204, tag=tag)

    def test_expanded_core_and_task_history(self):
        area, a = self.create('categories', strategic_priority=5, autonomy_level='L1', active=False)
        goal, g = self.create('goals', category_id=a['id'], success_criteria='Ship', status='active')
        project, p = self.create('projects', goal_id=g['id'], status='active')
        path, task = self.create('tasks', project_id=p['id'], status='inbox', priority='critical',
                                 due_date='2027-01-02', estimated_minutes=30)
        self.assertIsNone(task['due_at'])
        self.assertEqual(task['version'], 1)
        self.assertEqual(task['source'], 'owner_direct')
        self.assertIsNotNone(task['created_at'])
        done, _ = self.http('PATCH', path, {'status': 'done'})
        self.assertIsNotNone(done['completed_at'])
        self.assertEqual(done['version'], 2)
        noop, _ = self.http('PATCH', path, {'status': 'done'})
        self.assertEqual(noop['version'], 2)
        reopened, _ = self.http('PATCH', path, {'status': 'todo'})
        self.assertIsNone(reopened['completed_at'])
        engine = make_engine()
        try:
            with Session(engine) as session:
                history = session.scalars(select(TaskStatusHistory).where(TaskStatusHistory.task_id == task['id']).order_by(TaskStatusHistory.id)).all()
                self.assertEqual([(h.from_status, h.to_status) for h in history], [('inbox', 'done'), ('done', 'todo')])
        finally:
            engine.dispose()
        self.assertEqual(self.http('GET', area)[0]['strategic_priority'], 5)
        self.assertEqual(self.http('GET', goal)[0]['success_criteria'], 'Ship')
        self.assertEqual(self.http('GET', project)[0]['goal_id'], g['id'])
        self.create('tasks')  # Scope-free remains supported.

    def test_confirmation_is_explicit_and_resource_specific(self):
        path, _ = self.create('goals')
        other, _ = self.create('goals')
        _, tag = self.http('GET', path)
        self.assertTrue(tag and tag.startswith('"'))
        _, other_tag = self.http('GET', other)
        self.http('PATCH', path, {'title': 'Changed'}, 428)
        for invalid in ('*', 'W/' + tag, other_tag):
            self.http('PATCH', path, {'title': 'Changed'}, 412, invalid)
        self.http('PATCH', path, {'title': 'Changed'}, tag=tag)
        self.http('DELETE', path, expected=412, tag=tag)
        self.http('DELETE', path, expected=428)
        _, current = self.http('GET', path)
        self.http('DELETE', path, expected=204, tag=current)
        area, _ = self.create('categories')
        self.http('PATCH', area, {'strategic_priority': 4}, 428)
        self.http('PATCH', area, {'autonomy_level': 'L1'}, 428)
        self.http('PATCH', area, {'active': False}, 428)
        self.http('PATCH', area, {'title': 'Renamed'})
        for kind in ('categories', 'projects', 'tasks'):
            target, _ = self.create(kind)
            self.http('DELETE', target, expected=428)

    def test_confirmation_rejects_duplicate_if_match_header_fields(self):
        with httpx.Client(base_url='http://127.0.0.1:8000/api/') as client:
            for method, data in [('PATCH', {'title': 'Changed'}), ('DELETE', None)]:
                with self.subTest(method=method):
                    path, goal = self.create('goals')
                    _, tag = self.http('GET', path)
                    headers = [*owner_headers().items(), ('If-Match', tag), ('If-Match', tag)]
                    response = client.request(method, path, headers=headers, json=data)
                    self.assertEqual(response.status_code, 412, response.text)
                    self.assertEqual(self.http('GET', path), (goal, tag))

    def test_validation_and_exact_time(self):
        task, _ = self.create('tasks')
        for data in ({'due_at': 1800000000}, {'due_at': '1800000000'}, {'due_at': '2027-01-02T10:00:00'}, {'deferred_until': '2027-01-02'},
                     {'estimated_minutes': 0}, {'status': 'unknown'}, {'priority': 'urgent'},
                     {'source': 'owner_direct'}, {'version': 10}, {'created_at': None},
                     {'completed_at': None}, {'updated_at': None}, {'description': None}):
            self.http('PATCH', task, data, 422)
            self.http('POST', 'tasks', {'title': 'Invalid', **data}, 422)
        exact, _ = self.http('PATCH', task, {'due_at': '2027-01-02T10:00:00+07:00'})
        self.assertIsNone(exact['due_date'])
        self.assertIsNotNone(exact['due_at'])
        for resource, fields in [('categories', {'strategic_priority': 6}), ('categories', {'autonomy_level': 'L3'}),
                                 ('goals', {'status': 'todo'}), ('projects', {'status': 'todo'})]:
            self.http('POST', resource, {'title': 'Bad', **fields}, 422)

    def test_effective_area_and_parent_edits(self):
        _, a = self.create('categories')
        _, b = self.create('categories')
        goal, g = self.create('goals', category_id=a['id'])
        project, p = self.create('projects', goal_id=g['id'])
        task, _ = self.create('tasks', project_id=p['id'], category_id=a['id'])
        self.http('POST', 'projects', {'title': 'Bad', 'goal_id': g['id'], 'category_id': b['id']}, 422)
        self.http('POST', 'tasks', {'title': 'Bad', 'project_id': p['id'], 'category_id': b['id']}, 422)
        self.http('PATCH', task, {'category_id': b['id']}, 422)
        self.http('PATCH', project, {'category_id': b['id']}, 422)
        _, tag = self.http('GET', goal)
        self.http('PATCH', goal, {'category_id': b['id']}, 422, tag)
        self.assertEqual(self.http('GET', goal)[0]['category_id'], a['id'])
        # Task's direct goal and project's goal must agree even without direct areas.
        _, second = self.create('goals', category_id=b['id'])
        self.http('PATCH', task, {'category_id': None, 'goal_id': second['id']}, 422)

    def test_legacy_inconsistency_does_not_block_unrelated_edits(self):
        _, a = self.create('categories')
        _, b = self.create('categories')
        _, p = self.create('projects', category_id=a['id'])
        task, t = self.create('tasks')
        engine = make_engine()
        try:
            with Session(engine) as session:
                row = session.get(Task, t['id'])
                row.category_id, row.project_id = b['id'], p['id']
                row.source, row.created_at, row.updated_at = 'legacy_unknown', None, None
                session.commit()
            loaded, _ = self.http('GET', task)
            self.assertEqual(loaded['source'], 'legacy_unknown')
            self.assertIsNone(loaded['created_at'])
            self.http('PATCH', task, {'title': 'Legacy renamed'})
            self.http('PATCH', task, {'category_id': a['id']})
        finally:
            engine.dispose()

    def test_concurrent_parent_link_and_child_create_cannot_conflict(self):
        _, a = self.create('categories')
        _, b = self.create('categories')
        _, goal = self.create('goals', category_id=a['id'])
        project_path, project = self.create('projects')
        barrier = Barrier(2)

        def request(method, path, values):
            barrier.wait(timeout=5)
            req = Request('http://127.0.0.1:8000/api/' + path, method=method,
                          data=json.dumps(values).encode(), headers={'Content-Type': 'application/json'})
            try:
                response = owner_urlopen(req)
            except HTTPError as error:
                response = error
            with response:
                return response.status, json.load(response)

        with ThreadPoolExecutor(max_workers=2) as pool:
            parent = pool.submit(request, 'PATCH', project_path, {'goal_id': goal['id']})
            child = pool.submit(request, 'POST', 'tasks', {'title': 'Concurrent', 'project_id': project['id'], 'category_id': b['id']})
            parent_result, child_result = parent.result(timeout=10), child.result(timeout=10)
        if child_result[0] == 201:
            self.addCleanup(self.cleanup, f"tasks/{child_result[1]['id']}")
        self.assertIn((parent_result[0], child_result[0]), ((200, 422), (422, 201)))

    def test_failed_area_change_rolls_back_status_history_and_metadata(self):
        _, a = self.create('categories')
        _, b = self.create('categories')
        _, project = self.create('projects', category_id=a['id'])
        path, task = self.create('tasks', project_id=project['id'])
        self.http('PATCH', path, {'category_id': b['id'], 'status': 'done'}, 422)
        current, _ = self.http('GET', path)
        self.assertEqual(current, task)
        engine = make_engine()
        try:
            with Session(engine) as session:
                self.assertEqual(session.scalars(select(TaskStatusHistory).where(TaskStatusHistory.task_id == task['id'])).all(), [])
        finally:
            engine.dispose()

    def test_parent_delete_updates_affected_task_version(self):
        project, p = self.create('projects')
        path, task = self.create('tasks', project_id=p['id'])
        _, tag = self.http('GET', project)
        self.http('DELETE', project, expected=204, tag=tag)
        changed, _ = self.http('GET', path)
        self.assertIsNone(changed['project_id'])
        self.assertEqual(changed['version'], task['version'] + 1)
        self.assertNotEqual(changed['updated_at'], task['updated_at'])

    def test_retained_project_cannot_validate_stale_area(self):
        from fastapi import HTTPException
        from app.db.models import Project
        from app.knowledge.service import CoreService

        _, a = self.create('categories')
        _, b = self.create('categories')
        _, p = self.create('projects', category_id=a['id'])
        path, t = self.create('tasks', category_id=a['id'])
        engine = make_engine()
        self.addCleanup(engine.dispose)
        with Session(engine, expire_on_commit=False) as first, Session(engine) as second:
            cached = first.get(Project, p['id'])
            CoreService(second, Project).update(p['id'], {'category_id': b['id']}, context=_issue_owner_context())
            self.assertEqual(cached.category_id, a['id'])
            with self.assertRaises(HTTPException) as failure:
                CoreService(first, Task).update(t['id'], {'project_id': p['id']}, context=_issue_owner_context())
            self.assertEqual(failure.exception.status_code, 422)
        self.assertIsNone(self.http('GET', path)[0]['project_id'])

    def test_parent_delete_after_other_session_updates_retained_task(self):
        from app.db.models import Project
        from app.knowledge.service import CoreService

        project, p = self.create('projects')
        path, t = self.create('tasks', project_id=p['id'])
        _, tag = self.http('GET', project)
        engine = make_engine()
        self.addCleanup(engine.dispose)
        with Session(engine, expire_on_commit=False) as first, Session(engine) as second:
            cached = first.get(Task, t['id'])
            updated = CoreService(second, Task).update(t['id'], {'title': 'Updated elsewhere'}, context=_issue_owner_context())
            self.assertEqual(updated.version, 2)
            self.assertEqual(cached.version, 1)
            CoreService(first, Project).delete(p['id'], context=_issue_owner_context(), if_match=tag)
        persisted, _ = self.http('GET', path)
        self.assertIsNone(persisted['project_id'])
        self.assertEqual(persisted['version'], 3)
        self.assertEqual(persisted['title'], 'Updated elsewhere')
