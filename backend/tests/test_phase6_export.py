import csv
from datetime import UTC, date, datetime
from io import StringIO
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.automation.schemas import AutomationConfig
from app.automation.service import get_settings_view, replace_settings
from app.db.database import Base, make_engine
from app.db.models import Task, TaskStatusHistory
from app.learning.models import LearningRecord, LearningRoadmap, LearningTopic
from app.main import app
from app.planning.models import DailyPlan
from app.scheduling.models import Availability, Event, SchedulingSettings


DAY = date(2026, 3, 8)
WINDOW = {'start_date': '2026-03-08', 'end_date': '2026-03-08'}
START = datetime(2026, 3, 8, 5, tzinfo=UTC)
END = datetime(2026, 3, 9, 4, tzinfo=UTC)
BEFORE = datetime(2026, 3, 8, 4, tzinfo=UTC)


class ExportTests(unittest.TestCase):
    def setUp(self):
        name = 'export_test_' + uuid4().hex
        engine = make_engine().execution_options(schema_translate_map={None: name})
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(CreateSchema(name))
            Base.metadata.create_all(conn)

        def drop():
            with engine.begin() as conn:
                conn.execute(DropSchema(name, cascade=True))

        self.addCleanup(drop)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.get(SchedulingSettings, 1).timezone = 'America/New_York'
        self.db.commit()
        self.token = 'synthetic-export-owner-for-http-tests'
        auth = patch.dict(os.environ, {'LIFEOS_OWNER_TOKEN': self.token})
        binding = patch.object(app.state, 'engine', engine, create=True)
        auth.start()
        binding.start()
        self.addCleanup(auth.stop)
        self.addCleanup(binding.stop)
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.sql = []

        @event.listens_for(engine, 'after_cursor_execute')
        def capture(_, cursor, *args):
            self.sql.append(cursor.statusmessage)

    def export(self, dataset, **params):
        return self.client.get(f'/api/export/{dataset}', params=WINDOW | params,
                               headers={'Authorization': f'Bearer {self.token}'})

    def page(self, dataset, **params):
        response = self.export(dataset, **params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['rows']

    def test_owner_boundary_and_strict_query_validation(self):
        path = '/api/export/tasks'
        self.assertEqual(self.client.get(path, params=WINDOW).status_code, 401)
        self.assertEqual(self.client.get(path, params=WINDOW, auth=('owner', self.token)).status_code, 200)
        for dataset, params in [
            ('settings', {}), ('tasks', {'format': self.token}), ('tasks', {'limit': self.token}),
            ('tasks', {'start_date': self.token}), ('tasks', {'limit': 201}),
            ('tasks', {'offset': 100001}), ('tasks', {'end_date': '2026-04-08'}),
            ('tasks', {'end_date': '2026-03-07'}), ('tasks', {'start_date': '2026-03-08T00:00:00Z'}),
            ('analytics', {'offset': 1}),
        ]:
            with self.subTest(dataset=dataset, params={*params}):
                rejected = self.export(dataset, **params)
                self.assertIn(rejected.status_code, {404, 422})
                self.assertNotIn(self.token, rejected.text)
        self.assertEqual(self.client.get('/api/export/calendar',
                                        headers={'Authorization': f'Bearer {self.token}'}).status_code, 422)

    def test_formats_redact_configured_secrets_and_render_user_text_as_data(self):
        password = os.environ['POSTGRES_PASSWORD']
        title = ' \t=HYPERLINK("https://example.invalid", "x")'
        description = f'{self.token} / {password}\n| [click](https://example.invalid) <img src=x>'
        self.db.add(Task(id=1, title=title, description=description, due_date=DAY))
        self.db.commit()

        outputs = {fmt: self.export('tasks', format=fmt) for fmt in ('json', 'csv', 'markdown')}
        for fmt, response in outputs.items():
            self.assertEqual(response.status_code, 200, f'{fmt}: {response.text}')
            self.assertNotIn(self.token, response.text)
            self.assertNotIn(password, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        js, sheet, md = (outputs[fmt] for fmt in ('json', 'csv', 'markdown'))
        self.assertEqual(js.headers['content-type'], 'application/json')
        row = js.json()['rows'][0]
        self.assertEqual(row['title'], title)
        self.assertEqual(row['description'], '[redacted] / [redacted]\n| [click](https://example.invalid) <img src=x>')
        self.assertEqual(sheet.headers['content-type'], 'text/csv; charset=utf-8')
        row = next(csv.DictReader(StringIO(sheet.text)))
        self.assertEqual(row['title'], "'" + title)
        self.assertIn('\n| [click]', row['description'])
        self.assertEqual(md.headers['content-type'], 'text/markdown; charset=utf-8')
        self.assertIn('# Tasks', md.text)
        self.assertIn('&#124;', md.text)
        self.assertIn('&#60;img', md.text)
        self.assertIn('&#91;click&#93;', md.text)
        self.assertNotIn('<img', md.text)
        self.assertNotIn('](https://', md.text)

        with patch.dict(os.environ, {'POSTGRES_PASSWORD': 'America/New_York'}):
            self.assertEqual(self.export('tasks').json()['timezone'], '[redacted]')

    def test_task_selection_uses_owner_dates_and_preserves_legacy_source_and_current_status(self):
        self.db.add_all([
            Task(id=1, title='Legacy deadline', source='legacy_unknown', status='done', due_date=DAY,
                 created_at=BEFORE),
            Task(id=2, title='Timestamp wins', due_date=DAY, due_at=BEFORE, created_at=BEFORE),
            Task(id=3, title='At inclusive instant', due_at=START, created_at=BEFORE),
            Task(id=4, title='At exclusive instant', due_at=END, created_at=BEFORE),
            Task(id=5, title='Reopened after completion', source='approved_proposal', status='in_progress',
                 created_at=BEFORE),
            Task(id=6, title='Undated legacy task', source='legacy_unknown'),
        ])
        self.db.flush()
        self.db.get(Task, 6).created_at = None
        self.db.add(TaskStatusHistory(task_id=5, from_status='todo', to_status='done', changed_at=START))
        self.db.commit()
        rows = self.page('tasks')
        self.assertEqual([row['id'] for row in rows], [1, 3, 5])
        self.assertEqual(rows[0]['source'], 'legacy_unknown')
        self.assertIsNone(rows[0]['completed_at'])
        self.assertIsNone(rows[0]['due_at'])
        self.assertEqual(rows[1]['due_at'], '2026-03-08T05:00:00Z')
        self.assertEqual(rows[2]['status'], 'in_progress')
        self.assertEqual(rows[2]['source'], 'approved_proposal')
        all_tasks = self.client.get('/api/export/tasks', headers={'Authorization': f'Bearer {self.token}'})
        self.assertEqual(all_tasks.status_code, 200, all_tasks.text)
        last = all_tasks.json()['rows'][-1]
        self.assertEqual(last['id'], 6)
        self.assertIsNone(last['created_at'])

    def test_oversized_legacy_text_is_explicitly_marked_as_omitted(self):
        self.db.add(Task(id=1, title='Task', due_date=DAY, description='x' * 4001))
        self.db.commit()
        row, = self.page('tasks')
        self.assertIsNone(row['description'])
        self.assertIs(row['description_omitted'], True)
        self.assertIs(row['waiting_reason_omitted'], False)

    def test_calendar_merges_and_pages_event_and_availability_rows(self):
        self.db.add_all([
            Event(id=1, title='Old open event', start_at=BEFORE),
            Event(id=2, title='Overlap', start_at=BEFORE, end_at=END, status='cancelled'),
            Event(id=3, title='Open event', start_at=START),
            Event(id=4, title='Outside window', start_at=END),
            Availability(id=2, start_at=START, end_at=END, state='free',
                         local_date=DAY, timezone='America/New_York'),
        ])
        self.db.commit()
        first = self.export('calendar', limit=2)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers['x-next-offset'], '2')
        rows = first.json()['rows']
        self.assertEqual([(row['kind'], row['id']) for row in rows], [('event', 2), ('event', 3)])
        self.assertEqual(rows[0]['status'], 'cancelled')
        self.assertIsNone(rows[1]['end_at'])
        second = self.export('calendar', limit=2, offset=2)
        self.assertNotIn('x-next-offset', second.headers)
        self.assertEqual(second.json()['rows'][0]['kind'], 'availability')
        self.assertEqual(second.json()['rows'][0]['state'], 'free')
        self.assertEqual(second.json()['rows'][0]['local_date'], '2026-03-08')
        sheet = self.export('calendar', format='csv', limit=1)
        self.assertEqual(sheet.headers['x-next-offset'], '1')
        self.assertEqual([row['title'] for row in csv.DictReader(StringIO(sheet.text))], ['Overlap'])

    def test_plan_items_share_page_bound_and_only_project_public_fields(self):
        self.db.add_all([
            DailyPlan(id=1, local_date=DAY, timezone='America/New_York', revision=1, status='superseded',
                      approved_at=START, captured_context={'private': 'synthetic-private-plan-context'},
                      content={'items': [{'task_id': n, 'title': f'Task {n}', 'status': 'todo',
                                          'unexpected': 'synthetic-unprojected-item-field'}
                                         for n in range(1, 206)], 'diagnostics': ['synthetic-raw-diagnostics']}),
            DailyPlan(id=2, local_date=DAY, timezone='America/New_York', revision=2,
                      captured_context={}, content={'items': []}),
        ])
        self.db.commit()
        first = self.export('plans', limit=200)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers['x-next-offset'], '200')
        self.assertEqual([row['task_id'] for row in first.json()['rows']], list(range(1, 201)))
        for forbidden in ('synthetic-private-plan-context', 'synthetic-unprojected-item-field',
                          'synthetic-raw-diagnostics', 'captured_context'):
            self.assertNotIn(forbidden, first.text)
        rest = self.page('plans', limit=200, offset=200)
        self.assertEqual([row['task_id'] for row in rest], [201, 202, 203, 204, 205, None])
        self.assertEqual(rest[0]['plan_status'], 'superseded')
        self.assertEqual(rest[0]['item_position'], 201)
        self.assertIsNone(rest[-1]['item_position'])
        self.assertEqual(rest[-1]['plan_status'], 'draft')

    def test_owner_local_evidence_and_unknown_duration_are_read_only(self):
        self.db.add(LearningRoadmap(id=1, title='Roadmap', learning_goal='Practice',
                                   status='active', created_at=START, updated_at=START))
        self.db.flush()
        self.db.add(LearningTopic(id=2, roadmap_id=1, title='Topic', position=0, status='needs_review',
                                  linked_task_ids=[], linked_note_ids=[], linked_document_ids=[],
                                  created_at=START, updated_at=START))
        self.db.flush()
        self.db.add_all([
            LearningRecord(topic_id=2, kind='review', local_date=DAY, previous_status='in_progress',
                           status='needs_review', result='Recall', linked_task_ids=[], linked_note_ids=[],
                           linked_document_ids=[], created_at=END),
            Activity(id=1, source='manual', state='recorded', outcome='Observed',
                     created_at=START, updated_at=START),
            Activity(id=2, source='manual', state='recorded', started_at=BEFORE, ended_at=END,
                     duration_seconds=86400, created_at=END, updated_at=END),
            Activity(id=3, source='timer', state='running', started_at=START,
                     created_at=START, updated_at=START),
            Activity(id=4, source='manual', state='recorded', created_at=END, updated_at=END),
            Activity(id=5, source='manual', state='recorded', local_date=DAY, day_start_at=START, day_end_at=END,
                     duration_seconds=1800, created_at=END, updated_at=END),
        ])
        _, etag = get_settings_view(self.db)
        replace_settings(self.db, AutomationConfig(productivity_formula={
            'version': 1, 'weights': {'plan_completion': 60, 'deadline_adherence': 40}, 'minimum_sample': 2,
        }), etag)
        self.db.commit()
        self.sql.clear()
        activity = self.page('activity')
        self.assertEqual([item['id'] for item in activity], [1, 2, 3, 5])
        self.assertEqual([item['duration_seconds'] for item in activity], [None, 86400, None, 1800])
        self.assertEqual(activity[2]['state'], 'running')
        self.assertEqual(activity[2]['source'], 'timer')
        self.assertEqual(activity[3]['local_date'], '2026-03-08')
        learning, = self.page('learning')
        self.assertEqual((learning['kind'], learning['previous_status'], learning['status']),
                         ('review', 'in_progress', 'needs_review'))
        self.assertEqual((learning['roadmap_title'], learning['topic_title']), ('Roadmap', 'Topic'))

        analytics = self.export('analytics')
        self.assertEqual(analytics.status_code, 200, analytics.text)
        report = analytics.json()
        self.assertIn('days', report['activity'])
        self.assertEqual(report['activity']['elapsed_seconds'], 84600)
        self.assertEqual(report['activity']['unknown_duration_count'], 1)
        self.assertEqual(report['learning']['records']['review'], 1)
        self.assertIsNone(report['productivity']['score'])
        self.assertEqual(report['productivity']['formula']['minimum_sample'], 2)
        self.assertNotIn('settings', report)
        sheet = self.export('analytics', format='csv')
        self.assertEqual(sheet.headers['content-type'], 'text/csv; charset=utf-8')
        values = {row['metric']: row['value'] for row in csv.DictReader(StringIO(sheet.text))}
        self.assertEqual(values['activity.days.0.elapsed_seconds'], '84600')
        self.assertEqual(values['productivity.score'], '')
        self.assertEqual(values['productivity.formula.weights.plan_completion'], '60')
        md = self.export('analytics', format='markdown')
        self.assertEqual(md.headers['content-type'], 'text/markdown; charset=utf-8')
        self.assertIn('# Analytics', md.text)
        self.assertIn('84600', md.text)
        self.assertTrue(self.sql)
        self.assertTrue(all(statement.startswith(('SELECT ', 'SET')) for statement in self.sql), self.sql)

    def test_large_text_yields_bounded_output_and_can_be_paged_smaller(self):
        self.db.add_all(Task(id=n, title='Task', due_date=DAY, description='<' * 4000, waiting_reason='>' * 4000)
                        for n in range(1, 201))
        self.db.commit()
        large = self.export('tasks', format='markdown', limit=200)
        self.assertEqual(large.status_code, 413)
        self.assertLess(len(large.content), 1024)
        small = self.export('tasks', format='markdown', limit=1)
        self.assertEqual(small.status_code, 200, small.text)
        self.assertEqual(small.headers['x-next-offset'], '1')
