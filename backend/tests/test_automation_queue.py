import asyncio
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.database import Base, make_engine
from app.main import app
from http_helpers import owner_headers


NOW = datetime(2026, 12, 18, tzinfo=UTC)
TTL = NOW + timedelta(hours=2)
SETTINGS = '/api/automation/settings'


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'automation_test_' + uuid4().hex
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

    def test_owner_settings(self):
        for path in (SETTINGS, '/api/automation/jobs', '/api/notifications'):
            self.assertEqual(self.client.get(path, headers={'Authorization': 'Bearer unauthorized'}).status_code, 401)
        start = self.client.get(SETTINGS)
        self.assertEqual(start.status_code, 200, start.text)
        self.assertFalse(start.json()['enabled'])
        self.assertIsNone(start.json()['productivity_formula'])
        self.assertEqual(start.json()['date_reminder_time'], '09:00')
        self.assertEqual(self.client.put(SETTINGS, json={}).status_code, 428)
        etag = start.headers['ETag']
        for invalid in ({'morning_time': '9:00'}, {'event_lead_minutes': 10081},
                        {'enabled': 'true'}, {'weekly_weekday': 7}, {'version': 1},
                        {'productivity_formula': {'version': 1, 'weights': {
                            'plan_completion': 0, 'deadline_adherence': 0}, 'minimum_sample': 3}}):
            self.assertEqual(self.client.put(SETTINGS, headers={'If-Match': etag}, json=invalid).status_code, 422)
        for tag in ('*', 'W/' + etag, etag + ', ' + etag):
            self.assertEqual(self.client.put(SETTINGS, headers={'If-Match': tag}, json={}).status_code, 412)
        duplicate_headers = list(owner_headers().items()) + [('If-Match', etag), ('If-Match', etag)]
        self.assertEqual(self.client.put(SETTINGS, headers=duplicate_headers, json={}).status_code, 412)
        token = owner_headers()['Authorization'].removeprefix('Bearer ')
        basic = 'Basic ' + b64encode(f'owner:{token}'.encode()).decode()
        headers = {'Authorization': basic, 'If-Match': etag, 'Origin': 'http://other.example'}
        self.assertEqual(self.client.put(SETTINGS, headers=headers, json={}).status_code, 403)
        data = {'enabled': True, 'productivity_formula': {'version': 1, 'weights': {
            'plan_completion': 100, 'deadline_adherence': 0}, 'minimum_sample': 3}}
        updated = self.client.put(SETTINGS, headers={'If-Match': etag}, json=data)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()['productivity_formula'], data['productivity_formula'])
        self.assertEqual(updated.json()['version'], start.json()['version'] + 1)
        self.assertEqual(self.client.put(SETTINGS, headers={'If-Match': etag}, json={}).status_code, 412)

    def test_internal_claims_deduplication_and_atomic_retry(self):
        from app.automation.delivery import enqueue_notification
        from app.automation.models import AutomationJob, Notification
        from app.automation.queue import enqueue_job, run_one

        with Session(self.engine) as session, session.begin():
            for key, due, expires in [('first', NOW, TTL), ('second', NOW, TTL),
                                      ('expired', NOW - timedelta(hours=2), NOW)]:
                row = enqueue_job(session, kind='morning', key=key, due_at=due,
                                  expires_at=expires, payload={'secret': 'private'})
                duplicate = enqueue_job(session, kind='morning', key=key, due_at=due,
                                        expires_at=expires, payload={'secret': 'replacement'})
                self.assertEqual(row.id, duplicate.id)
                self.assertEqual(duplicate.payload, {'secret': 'private'})
        barrier = Barrier(2, timeout=5)

        def handle(session, job):
            barrier.wait()
            enqueue_notification(session, kind=job.kind, key=job.key, entity_type='task',
                                 entity_id=1, payload={}, expires_at=TTL)
            if job.key == 'second':
                raise ValueError('private exception text')

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(run_one, self.engine, {'morning': handle}, now=NOW) for _ in range(2)]
            self.assertTrue(all(result.result(timeout=10) for result in outcomes))
        with Session(self.engine) as session:
            jobs = {row.key: row for row in session.scalars(select(AutomationJob))}
            self.assertEqual(jobs['expired'].state, 'skipped')
            self.assertEqual(jobs['first'].state, 'done')
            self.assertEqual((jobs['second'].state, jobs['second'].attempts), ('pending', 1))
            self.assertEqual([row.key for row in session.scalars(select(Notification))], ['first'])

        def abort(session, job):
            enqueue_notification(session, kind=job.kind, key=job.key, entity_type='task',
                                 entity_id=1, payload={}, expires_at=TTL)
            raise SystemExit(1)

        with self.assertRaises(SystemExit):
            run_one(self.engine, {'morning': abort}, now=NOW + timedelta(minutes=5))
        with Session(self.engine) as session:
            row = session.get(AutomationJob, jobs['second'].id)
            self.assertEqual((row.state, row.attempts), ('pending', 1))
            self.assertEqual([row.key for row in session.scalars(select(Notification))], ['first'])
        for minute in (10, 20):
            def fail(session, job):
                raise ValueError('private exception text')
            self.assertTrue(run_one(self.engine, {'morning': fail}, now=NOW + timedelta(minutes=minute)))
        response = self.client.get('/api/automation/jobs')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        self.assertNotIn('replacement', response.text)
        by_id = self.client.get(f"/api/automation/jobs/{jobs['second'].id}")
        self.assertEqual(by_id.json()['state'], 'failed')

    def test_delivery_recovers_crash_with_fenced_ack(self):
        from app.automation.delivery import LEASE_DURATION, deliver_one, enqueue_notification
        from app.automation.models import Notification

        checked_out = [0]

        @event.listens_for(self.engine, 'checkout')
        def check_out(*args):
            checked_out[0] += 1

        @event.listens_for(self.engine, 'checkin')
        def check_in(*args):
            checked_out[0] -= 1

        with Session(self.engine) as session, session.begin():
            row = enqueue_notification(session, kind='reminder', key='one', entity_type='task',
                                       entity_id=2, payload={'secret': 'private'}, expires_at=TTL)
            row_id = row.id
        callbacks = []

        def accept_then_crash(message):
            self.assertEqual(checked_out[0], 0)
            callbacks.append((message.id, message.key))
            raise SystemExit(1)

        self.assertFalse(deliver_one(self.engine, None, now=NOW))
        with self.assertRaises(SystemExit):
            deliver_one(self.engine, accept_then_crash, now=NOW)
        self.assertFalse(deliver_one(self.engine, self.fail, now=NOW))

        def accept(message):
            self.assertEqual(checked_out[0], 0)
            callbacks.append((message.id, message.key))

        self.assertTrue(deliver_one(self.engine, accept, now=NOW + LEASE_DURATION))
        self.assertEqual(callbacks, [(row_id, 'one')] * 2)
        with Session(self.engine) as session:
            row = session.get(Notification, row_id)
            self.assertEqual((row.state, row.attempts), ('done', 2))
        response = self.client.get(f'/api/notifications/{row_id}')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        self.assertEqual(response.json()['entity_id'], 2)

    def test_owner_notification_http_uses_exact_live_fence_and_server_retry_clock(self):
        from app.automation.delivery import enqueue_notification

        with Session(self.engine) as session, session.begin():
            row = enqueue_notification(session, kind='weekly', key='private-report-key',
                                       entity_type='automation_report', entity_id=8,
                                       payload={'private': 'private-report-payload'}, expires_at=TTL)
            row_id = row.id
        claim_path, finish_path = '/api/notifications/claim', '/api/notifications/finish'
        unauthorized = {'Authorization': 'Bearer unauthorized'}
        self.assertEqual(self.client.post(claim_path, headers=unauthorized).status_code, 401)
        self.assertEqual(self.client.post(finish_path, headers=unauthorized, json={}).status_code, 401)
        with patch('app.automation.routes.datetime', wraps=datetime, create=True) as clock:
            clock.now.return_value = NOW
            response = self.client.post(claim_path)
            self.assertEqual(response.status_code, 200, response.text)
            claim = response.json()
            self.assertEqual(claim, {'id': row_id, 'kind': 'weekly', 'entity_id': 8, 'attempt': 1,
                                     'lease_until': '2026-12-18T00:05:00Z'})
            self.assertEqual(self.client.post(claim_path).status_code, 204)
            fence = {key: claim[key] for key in ('id', 'attempt', 'lease_until')}
            finish = dict(fence, delivered=False)
            self.assertEqual(self.client.post(finish_path, json=dict(finish, delivered='false')).status_code, 422)
            self.assertEqual(self.client.post(finish_path, json=dict(finish, attempt=2)).status_code, 409)
            self.assertEqual(self.client.post(finish_path, json=dict(
                finish, lease_until='2026-12-18T00:05:01Z')).status_code, 409)
            clock.now.return_value = NOW + timedelta(minutes=2)
            self.assertEqual(self.client.post(finish_path, json=finish).status_code, 204)
            self.assertEqual(self.client.post(finish_path, json=finish).status_code, 409)
            clock.now.return_value = NOW + timedelta(minutes=2, seconds=59)
            self.assertEqual(self.client.post(claim_path).status_code, 204)
            clock.now.return_value = NOW + timedelta(minutes=3)
            self.assertEqual(self.client.post(claim_path).json()['attempt'], 2)
            self.assertEqual(self.client.post(finish_path, json=dict(fence, delivered=True)).status_code, 409)
            clock.now.return_value = NOW + timedelta(minutes=8)
            self.assertEqual(self.client.post(finish_path, json=dict(
                finish, attempt=2, lease_until='2026-12-18T00:08:00Z', delivered=True)).status_code, 409)
            self.assertEqual(self.client.post(claim_path).json()['attempt'], 3)
        row = self.client.get(f'/api/notifications/{row_id}').json()
        self.assertEqual((row['state'], row['attempts']), ('pending', 3))

    def test_notification_bot_recovers_ambiguous_show_and_persists_opt_in(self):
        from app.automation.delivery import enqueue_notification
        from app.telegram import notification_transport
        from app.telegram.client import BackendClient
        from app.telegram.state import Store

        with Session(self.engine) as session, session.begin():
            row = enqueue_notification(session, kind='weekly', key='one-report', entity_type='automation_report',
                                       entity_id=47, payload={'command': '/status 1 done'}, expires_at=TTL)
            row_id = row.id
        requests = []
        connections = [0]

        @event.listens_for(self.engine, 'checkout')
        def check_out(*args):
            connections[0] += 1

        @event.listens_for(self.engine, 'checkin')
        def check_in(*args):
            connections[0] -= 1

        async def record(scope, receive, send):
            requests.append((scope['method'], scope['path']))
            await app(scope, receive, send)

        transport = httpx.ASGITransport(app=record)
        shown = []

        async def ambiguous(text):
            self.assertEqual(connections[0], 0)
            shown.append(text)
            raise TimeoutError

        async def sent(text):
            self.assertEqual(connections[0], 0)
            shown.append(text)

        async def scenario(path, clock):
            token = owner_headers()['Authorization'].removeprefix('Bearer ')
            client = BackendClient('http://testserver', token, transport=transport)
            try:
                preferences = Store(path)
                self.assertFalse(preferences.enabled())
                bot = notification_transport.NotificationTransport(client, preferences, ambiguous)
                self.assertFalse(await bot.deliver_one())
                self.assertEqual(requests, [])
                preferences.set_enabled(True)
                with self.assertRaises(TimeoutError):
                    await bot.deliver_one()
                self.assertEqual(requests, [('POST', '/api/notifications/claim')])
                restarted = Store(path)
                self.assertTrue(restarted.enabled())
                bot = notification_transport.NotificationTransport(client, restarted, sent)
                self.assertFalse(await bot.deliver_one())
                clock.now.return_value = NOW + timedelta(minutes=5)
                self.assertTrue(await bot.deliver_one())
                self.assertFalse(await bot.deliver_one())
                restarted.set_enabled(False)
                self.assertFalse(Store(path).enabled())
            finally:
                await client.close()

        with TemporaryDirectory() as temp_dir, patch('app.automation.routes.datetime', wraps=datetime,
                                                     create=True) as clock:
            clock.now.return_value = NOW
            asyncio.run(scenario(Path(temp_dir) / 'bot.sqlite3', clock))
        self.assertEqual(len(shown), 2)
        self.assertEqual(shown[0], shown[1])
        self.assertIn('/report 47', shown[0])
        self.assertNotIn('/status', shown[0])
        self.assertEqual([path for method, path in requests if path != '/api/notifications/claim'],
                         ['/api/notifications/finish'])
        row = self.client.get(f'/api/notifications/{row_id}').json()
        self.assertEqual((row['state'], row['attempts']), ('done', 2))

    def test_notification_bot_links_each_reminder_to_its_exact_record(self):
        from app.automation.delivery import enqueue_notification
        from app.telegram.client import BackendClient
        from app.telegram.notification_transport import NotificationTransport
        from app.telegram.state import Store

        with Session(self.engine) as session, session.begin():
            for kind, entity_type, entity_id in (
                ('deadline_reminder', 'task', 301),
                ('event_reminder', 'event', 302),
                ('review_reminder', 'learning_topic', 303),
            ):
                enqueue_notification(session, kind=kind, key=kind, entity_type=entity_type,
                                     entity_id=entity_id, payload={}, expires_at=TTL)
        shown = []

        async def send(text):
            shown.append(text)

        async def deliver(path):
            token = owner_headers()['Authorization'].removeprefix('Bearer ')
            backend = BackendClient('http://testserver', token, transport=httpx.ASGITransport(app=app))
            try:
                store = Store(path)
                store.set_enabled(True)
                bot = NotificationTransport(backend, store, send)
                for _ in range(3):
                    self.assertTrue(await bot.deliver_one())
                self.assertFalse(await bot.deliver_one())
            finally:
                await backend.close()

        with TemporaryDirectory() as temp_dir, patch('app.automation.routes.datetime', wraps=datetime) as clock:
            clock.now.return_value = NOW
            asyncio.run(deliver(Path(temp_dir) / 'bot.sqlite3'))
        self.assertEqual([text[text.index('/'):] for text in shown], ['/task 301', '/event 302', '/topic 303'])

    def test_notification_bot_retries_known_rejection_without_exposing_unsafe_reference(self):
        from app.automation.delivery import enqueue_notification
        from app.automation.models import Notification
        from app.telegram import notification_transport
        from app.telegram.client import BackendClient
        from app.telegram.state import Store

        with Session(self.engine) as session, session.begin():
            row = enqueue_notification(session, kind='morning', key='invalid-reference',
                                       entity_type='automation_report', entity_id=47,
                                       payload={'command': '/report 47'}, expires_at=TTL)
            row_id = row.id
        shown = []

        async def rejected(text):
            shown.append(text)
            raise notification_transport.DeliveryRejected()

        async def scenario(path):
            token = owner_headers()['Authorization'].removeprefix('Bearer ')
            client = BackendClient('http://testserver', token, transport=httpx.ASGITransport(app=app))
            try:
                preferences = Store(path)
                preferences.set_enabled(True)
                bot = notification_transport.NotificationTransport(client, preferences, rejected)
                self.assertTrue(await bot.deliver_one())
                self.assertFalse(await bot.deliver_one())
            finally:
                await client.close()

        with TemporaryDirectory() as temp_dir, patch('app.automation.routes.datetime', wraps=datetime,
                                                     create=True) as clock:
            clock.now.return_value = NOW
            asyncio.run(scenario(Path(temp_dir) / 'bot.sqlite3'))
        self.assertEqual(len(shown), 1)
        self.assertNotIn('/', shown[0])
        self.assertNotIn('47', shown[0])
        with Session(self.engine) as session:
            row = session.get(Notification, row_id)
            self.assertEqual((row.state, row.attempts, row.lease_until, row.available_at),
                             ('pending', 1, None, NOW + timedelta(minutes=1)))

    def test_delivery_stale_ack_retries_and_expiration(self):
        from app.automation.delivery import LEASE_DURATION, deliver_one, enqueue_notification
        from app.automation.models import Notification

        def fail(message):
            raise RuntimeError('private transport error')

        def race(message):
            self.assertTrue(deliver_one(self.engine, fail, now=NOW + LEASE_DURATION))

        with Session(self.engine) as session, session.begin():
            for key, expires in [('retry', TTL), ('expired', NOW)]:
                row = enqueue_notification(session, kind='reminder', key=key, entity_type=None,
                                           entity_id=None, payload={}, expires_at=expires)
                duplicate = enqueue_notification(session, kind='reminder', key=key,
                                                 entity_type=None, entity_id=None,
                                                 payload={'different': True}, expires_at=expires)
                self.assertEqual(row.id, duplicate.id)
        self.assertTrue(deliver_one(self.engine, race, now=NOW))
        with Session(self.engine) as session:
            rows = {row.key: row for row in session.scalars(select(Notification))}
            self.assertEqual((rows['retry'].state, rows['retry'].attempts), ('pending', 2))
            self.assertEqual(rows['expired'].state, 'skipped')
        self.assertTrue(deliver_one(self.engine, fail, now=NOW + timedelta(minutes=15)))
        with Session(self.engine) as session:
            self.assertEqual(session.get(Notification, rows['retry'].id).state, 'failed')

    def test_concurrent_settings_writers_share_etag(self):
        etag = self.client.get(SETTINGS).headers['ETag']
        barrier = Barrier(2, timeout=5)

        def put(clock_time):
            barrier.wait()
            return self.client.put(SETTINGS, headers={'If-Match': etag}, json={'morning_time': clock_time})

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(put, ['08:00', '09:00']))
        self.assertEqual(sorted(result.status_code for result in outcomes), [200, 412])
        winner = next(result for result in outcomes if result.status_code == 200)
        self.assertEqual(self.client.get(SETTINGS).json(), winner.json())

    def test_two_delivery_runners_claim_distinct_notifications(self):
        from app.automation.delivery import deliver_one, enqueue_notification

        with Session(self.engine) as session, session.begin():
            for key in ('one', 'two'):
                enqueue_notification(session, kind='reminder', key=key, entity_type=None,
                                     entity_id=None, payload={}, expires_at=TTL)
        barrier = Barrier(2, timeout=5)
        received = []

        def accept(message):
            received.append(message.key)
            barrier.wait()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(deliver_one, self.engine, accept, now=NOW) for _ in range(2)]
            self.assertTrue(all(result.result(timeout=10) for result in outcomes))
        self.assertCountEqual(received, ['one', 'two'])
        records = self.client.get('/api/notifications').json()
        self.assertEqual([row['state'] for row in records], ['done', 'done'])
        paged = self.client.get('/api/notifications', params={'before_id': records[0]['id'], 'limit': 1})
        self.assertEqual(paged.json(), records[1:])
        self.assertEqual(self.client.get('/api/notifications?limit=201').status_code, 422)

    def test_retry_backoff_starts_when_slow_callback_fails(self):
        from app.automation.delivery import deliver_one, enqueue_notification
        from app.automation.models import AutomationJob, Notification
        from app.automation.queue import enqueue_job, run_one

        with Session(self.engine) as session, session.begin():
            job = enqueue_job(session, kind='morning', key='slow-job', due_at=NOW, expires_at=TTL, payload={})
            notification = enqueue_notification(session, kind='morning', key='slow-notification', entity_type=None,
                                                entity_id=None, payload={}, expires_at=TTL)
            job_id, notification_id = job.id, notification.id

        ticks = [0.0]

        def fail(*args):
            ticks[0] += 180
            raise ValueError('slow failure')

        def clock():
            return ticks[0]

        self.assertTrue(run_one(self.engine, {'morning': fail}, now=NOW, monotonic_clock=clock))
        self.assertTrue(deliver_one(self.engine, fail, now=NOW, monotonic_clock=clock))
        with Session(self.engine) as session:
            expected_retry = NOW + timedelta(minutes=4)
            self.assertEqual(session.get(AutomationJob, job_id).available_at, expected_retry)
            self.assertEqual(session.get(Notification, notification_id).available_at, expected_retry)
        early = NOW + timedelta(minutes=3, seconds=59)
        self.assertFalse(run_one(self.engine, {'morning': fail}, now=early, monotonic_clock=clock))
        self.assertFalse(deliver_one(self.engine, fail, now=early, monotonic_clock=clock))
        self.assertTrue(run_one(self.engine, {'morning': lambda *_: None}, now=expected_retry, monotonic_clock=clock))
        self.assertTrue(deliver_one(self.engine, lambda _: None, now=expected_retry, monotonic_clock=clock))

    def test_second_fold_uses_absolute_lease_and_retry_time(self):
        from zoneinfo import ZoneInfo

        from app.automation.delivery import deliver_one, enqueue_notification
        from app.automation.models import AutomationJob, Notification
        from app.automation.queue import enqueue_job, run_one

        zone = ZoneInfo('America/New_York')
        now = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=zone)
        due = datetime(2026, 11, 1, 1, 45, fold=0, tzinfo=zone)
        with Session(self.engine) as session, session.begin():
            enqueue_job(session, kind='morning', key='fold-job', due_at=due, expires_at=now, payload={})
            job = enqueue_job(session, kind='morning', key='fold-retry', due_at=due,
                              expires_at=now + timedelta(hours=2), payload={})
            job_id = job.id
            notification = enqueue_notification(session, kind='reminder', key='fold-send', entity_type=None,
                                                entity_id=None, payload={}, expires_at=now + timedelta(hours=2))
            record_id = notification.id

        ticks = [0.0]

        def clock():
            return ticks[0]

        def slow_failure(*args):
            ticks[0] += 180
            raise ValueError('slow failure')

        self.assertTrue(run_one(self.engine, {'morning': slow_failure}, now=now, monotonic_clock=clock))
        with Session(self.engine) as session:
            self.assertEqual(session.get(AutomationJob, job_id).available_at,
                             datetime(2026, 11, 1, 6, 34, tzinfo=UTC))

        claim_observations = []

        def accept_then_fail(message):
            with Session(self.engine) as session:
                claim_observations.append(session.get(Notification, message.id).lease_until)
            claim_observations.append(deliver_one(self.engine, lambda _: None, now=now, monotonic_clock=clock))
            slow_failure()

        self.assertTrue(deliver_one(self.engine, accept_then_fail, now=now, monotonic_clock=clock))
        self.assertEqual(claim_observations, [datetime(2026, 11, 1, 6, 35, tzinfo=UTC), False])
        with Session(self.engine) as session:
            row = session.get(Notification, record_id)
            self.assertEqual((row.state, row.attempts), ('pending', 1))
            self.assertEqual(row.available_at, datetime(2026, 11, 1, 6, 34, tzinfo=UTC))
        self.assertFalse(deliver_one(self.engine, lambda _: None, now=datetime(2026, 11, 1, 6, 33, 59, tzinfo=UTC)))
        self.assertTrue(deliver_one(self.engine, lambda _: None, now=datetime(2026, 11, 1, 6, 34, tzinfo=UTC)))
