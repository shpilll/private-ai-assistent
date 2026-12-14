from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
import unittest
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.database import Base, make_engine
from app.main import app
from app.policy import Origin, _issue_owner_context, issue_scoped_context
from http_helpers import owner_headers


SETTINGS = '/api/schedule/settings'
EVENTS = '/api/events'
AVAILABILITY = '/api/availability'
SCHEDULE = '/api/schedule'


def interval(start, end):
    return {'start_at': start, 'end_at': end}


def timed(state, start, end):
    return {'state': state, **interval(start, end)}


def day_query(day, end=None):
    return {'start_date': day, 'end_date': day if end is None else end}


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'scheduling_test_' + uuid4().hex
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

    def request(self, method, path, *, expected=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def patch(self, path, payload, expected=200):
        tag = self.request('GET', path).headers['ETag']
        return self.request('PATCH', path, json=payload, headers={'If-Match': tag}, expected=expected)

    def zone(self, name='UTC'):
        return self.patch(SETTINGS, {'timezone': name}).json()

    def event(self, **fields):
        body = {'title': 'Appointment', 'start_at': '2027-01-02T10:00:00Z', **fields}
        return self.request('POST', EVENTS, expected=201, json=body).json()

    def submit(self, *entries, expected=201):
        return self.request('POST', AVAILABILITY, expected=expected, json={'entries': entries}).json()

    def calendar(self, day='2027-01-02'):
        return self.request('GET', SCHEDULE, params=day_query(day)).json()[0]

    def test_timezone_is_unset_and_absent_capacity_is_unknown(self):
        initial = self.request('GET', SETTINGS).json()
        self.assertEqual(initial, {'timezone': None, 'daily_limit_minutes': None,
                                   'reserve_minutes': None, 'version': 1})
        response = self.request('GET', SCHEDULE, params=day_query('2027-01-02'), expected=409)
        self.assertEqual(response.json()['detail']['code'], 'timezone_required')
        self.submit({'state': 'free', 'local_date': '2027-01-02'}, expected=409)
        configured = self.zone()
        result = self.calendar()
        self.assertEqual(result['free'], [])
        self.assertEqual(result['unknown'], [interval('2027-01-02T00:00:00Z', '2027-01-03T00:00:00Z')])
        self.assertEqual(result['settings'], configured)

    def test_owner_authentication_and_server_owned_fields(self):
        self.request('GET', SETTINGS, expected=401, headers={'Authorization': 'Bearer unauthorized'})
        for path, body in ((EVENTS, {'title': 'Event', 'start_at': '2027-01-02T10:00:00Z'}),
                           (SETTINGS, {'timezone': 'UTC'})):
            for field in ('actor', 'source', 'version'):
                with self.subTest(path=path, field=field):
                    if path == EVENTS:
                        self.request('POST', path, expected=422, json={**body, field: 'client'})
                    else:
                        self.patch(path, {**body, field: 'client'}, expected=422)
        for field in ('actor', 'source', 'version', 'timezone'):
            self.submit({'state': 'free', 'local_date': '2027-01-02', field: 'client'}, expected=422)
        self.request('POST', AVAILABILITY, expected=422, json={'entries': [], 'actor': 'client'})

    def test_settings_validate_and_apply_partial_changes_with_exact_tag(self):
        initial = self.request('GET', SETTINGS)
        tag = initial.headers['ETag']
        self.request('PATCH', SETTINGS, expected=428, json={'timezone': 'UTC'})
        headers = {'If-Match': tag}
        for body in ({'timezone': 'Mars/Olympus'}, {'timezone': 'localtime'}, {'timezone': '+07:00'},
                     {'reserve_minutes': -1}, {'daily_limit_minutes': 0}, {'daily_limit_minutes': '90'}):
            self.request('PATCH', SETTINGS, expected=422, json=body, headers=headers)
        changed = self.request('PATCH', SETTINGS, json={'timezone': 'America/New_York',
                                                       'daily_limit_minutes': 190}, headers=headers)
        self.assertEqual(changed.json()['version'], initial.json()['version'] + 1)
        self.request('PATCH', SETTINGS, expected=412, json={'reserve_minutes': 0}, headers=headers)
        patched = self.patch(SETTINGS, {'reserve_minutes': 0}).json()
        self.assertEqual((patched['timezone'], patched['daily_limit_minutes'], patched['reserve_minutes']),
                         ('America/New_York', 190, 0))
        self.assertEqual(patched['version'], changed.json()['version'] + 1)

    def test_timestamp_inputs_are_explicit_and_intervals_positive(self):
        start = '2027-01-02T10:00:00Z'
        for bad in (1800000000, '1800000000', '2027-01-02', '2027-01-02T10:00:00',
                    '2027-01-02 10:00:00+00:00', '2027-01-02T10:00:00-00:00'):
            with self.subTest(bad=bad):
                self.request('POST', EVENTS, expected=422, json={'title': 'Event', 'start_at': bad})
                self.submit(timed('free', bad, '2027-01-02T11:00:00Z'), expected=422)
        for bad_end in (start, '2027-01-02T09:00:00Z'):
            self.request('POST', EVENTS, expected=422,
                         json={'title': 'Event', **interval(start, bad_end)})
            self.submit(timed('free', start, bad_end), expected=422)
        row = self.event(start_at='2027-01-02T17:00:00+07:00', end_at='2027-01-02T10:30:00Z')
        self.assertEqual((row['start_at'], row['end_at']), (start, '2027-01-02T10:30:00Z'))

    def test_event_reference_update_and_cancellation(self):
        category = self.request('POST', '/api/categories', expected=201, json={'title': 'Area'}).json()
        self.request('POST', EVENTS, expected=422,
                     json={'title': 'Event', 'start_at': '2027-01-02T10:00:00Z', 'category_id': 2010000000})
        row = self.event(category_id=category['id'], description='Details')
        self.assertEqual((row['category_id'], row['description'], row['status'], row['source'], row['version']),
                         (category['id'], 'Details', 'scheduled', 'owner_direct', 1))
        path = f'{EVENTS}/{row["id"]}'
        tag = self.request('GET', path).headers['ETag']
        other = self.event()
        other_tag = self.request('GET', f'{EVENTS}/{other["id"]}').headers['ETag']
        self.request('PATCH', path, expected=428, json={'title': 'Changed'})
        for bad in ('W/' + tag, '*', other_tag, tag + ', ' + tag):
            self.request('PATCH', path, expected=412, json={'title': 'Changed'}, headers={'If-Match': bad})
        self.request('PATCH', path, expected=412, json={'title': 'Changed'},
                     headers=[('If-Match', tag), ('If-Match', tag)])
        changed = self.request('PATCH', path, json={'title': 'Updated', 'category_id': None},
                               headers={'If-Match': tag}).json()
        self.assertEqual((changed['version'], changed['status'], changed['description'], changed['category_id']),
                         (2, 'scheduled', 'Details', None))
        self.request('DELETE', path, expected=428)
        self.request('DELETE', path, expected=412, headers={'If-Match': tag})
        current_tag = self.request('GET', path).headers['ETag']
        self.request('DELETE', path, expected=204, headers={'If-Match': current_tag})
        cancelled = self.request('GET', path).json()
        self.assertEqual((cancelled['status'], cancelled['version']), ('cancelled', 3))
        self.zone()
        self.assertNotIn(row['id'], [item['id'] for item in self.calendar()['events']])
        self.assertIn(cancelled, self.request('GET', EVENTS, params=day_query('2027-01-02')).json())

    def test_event_partial_geometry_failure_preserves_tag(self):
        row = self.event(end_at='2027-01-02T11:00:00Z')
        path = f'{EVENTS}/{row["id"]}'
        original = self.request('GET', path)
        self.patch(path, {'title': 'Do not persist', 'start_at': '2027-01-02T12:00:00Z'}, expected=422)
        current = self.request('GET', path)
        self.assertEqual(current.json(), original.json())
        self.assertEqual(current.headers['ETag'], original.headers['ETag'])
        self.assertIsNone(self.patch(path, {'end_at': None}).json()['end_at'])

    def test_same_event_version_has_one_concurrent_winner(self):
        row = self.event()
        path = f'{EVENTS}/{row["id"]}'
        tag = self.request('GET', path).headers['ETag']
        barrier = Barrier(2)

        def update(title):
            barrier.wait(timeout=5)
            return self.client.patch(path, json={'title': title}, headers={'If-Match': tag})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(update, ['First', 'Second']))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 412], [r.text for r in responses])
        winner = next(r.json() for r in responses if r.status_code == 200)
        self.assertEqual(self.request('GET', path).json(), winner)
        self.assertEqual(winner['version'], 2)

    def test_date_batches_store_dst_bounds_and_inclusive_local_day_ranges(self):
        self.zone('America/New_York')
        spring, autumn = self.submit({'state': 'free', 'local_date': '2027-03-14'},
                                     {'state': 'free', 'local_date': '2027-11-07'})
        for row, day, start, end in (
            (spring, '2027-03-14', '2027-03-14T05:00:00Z', '2027-03-15T04:00:00Z'),
            (autumn, '2027-11-07', '2027-11-07T04:00:00Z', '2027-11-08T05:00:00Z'),
        ):
            self.assertEqual((row['start_at'], row['end_at'], row['local_date'], row['timezone']),
                             (start, end, day, 'America/New_York'))
            calendar = self.calendar(day)
            self.assertEqual(calendar['window'], interval(start, end))
            self.assertEqual(calendar['free'], [calendar['window']])
            self.assertEqual(calendar['availability'], [row])
        days = self.request('GET', SCHEDULE, params=day_query('2027-03-13', '2027-03-15')).json()
        self.assertEqual([x['local_date'] for x in days], ['2027-03-13', '2027-03-14', '2027-03-15'])
        self.zone('Pacific/Apia')
        self.request('GET', SCHEDULE, params=day_query('2011-12-30'), expected=422)

    def test_repeated_dst_hour_uses_explicit_offsets_and_utc_ordering(self):
        self.zone('America/New_York')
        rows = self.submit(timed('free', '2027-11-07T01:30:00-04:00', '2027-11-07T01:00:00-05:00'))
        self.assertEqual(self.calendar('2027-11-07')['free'],
                         [interval('2027-11-07T05:30:00Z', '2027-11-07T06:00:00Z')])
        self.assertEqual(self.calendar('2027-11-07')['availability'], rows)

    def test_timezone_change_preserves_original_availability_and_event_instants(self):
        self.zone('America/New_York')
        row, = self.submit({'state': 'free', 'local_date': '2027-03-14'})
        event = self.event(start_at='2027-03-14T23:00:00-04:00', end_at='2027-03-14T23:30:00-04:00')
        self.zone('UTC')
        before = self.calendar('2027-03-14')
        self.assertEqual(before['free'], [interval('2027-03-14T05:00:00Z', '2027-03-15T00:00:00Z')])
        next_day = self.calendar('2027-03-15')
        self.assertEqual(next_day['events'], [event])
        self.assertEqual(next_day['availability'], [row])
        self.assertEqual(next_day['free'], [interval('2027-03-15T00:00:00Z', '2027-03-15T03:00:00Z'),
                                            interval('2027-03-15T03:30:00Z', '2027-03-15T04:00:00Z')])
        updated = self.patch(f'{AVAILABILITY}/{row["id"]}', {'state': 'busy'}).json()
        self.assertEqual({key: updated[key] for key in ('local_date', 'timezone', 'start_at', 'end_at')},
                         {key: row[key] for key in ('local_date', 'timezone', 'start_at', 'end_at')})

    def test_cross_midnight_ranges_and_half_open_edges(self):
        self.zone()
        self.submit(timed('free', '2027-01-02T22:00:00Z', '2027-01-03T02:00:00Z'))
        event = self.event(start_at='2027-01-02T23:30:00Z', end_at='2027-01-03T00:30:00Z')
        self.event(start_at='2027-01-02T22:30:00Z', end_at='2027-01-02T23:30:00Z')
        self.event(start_at='2027-01-02T21:00:00Z', end_at='2027-01-02T22:00:00Z')
        first = self.calendar()
        self.assertEqual(first['free'], [interval('2027-01-02T22:00:00Z', '2027-01-02T22:30:00Z')])
        self.assertFalse(any(d['code'] == 'overlapping_events' for d in first['diagnostics']))
        second = self.calendar('2027-01-03')
        self.assertEqual(second['events'], [event])
        self.assertEqual(second['free'], [interval('2027-01-03T00:30:00Z', '2027-01-03T02:00:00Z')])
        self.assertEqual(self.request('GET', EVENTS, params=day_query('2027-01-03')).json(), [event])
        self.assertEqual(self.request('GET', AVAILABILITY, params=day_query('2027-01-03')).json(),
                         second['availability'])

    def test_overlapping_same_state_coalesces_calculated_free_without_replacing_rows(self):
        self.zone()
        one, two, three = self.submit(
            timed('free', '2027-01-02T08:00:00Z', '2027-01-02T10:00:00Z'),
            timed('free', '2027-01-02T09:00:00Z', '2027-01-02T11:00:00Z'),
            timed('free', '2027-01-02T11:00:00Z', '2027-01-02T11:30:00Z'))
        calendar = self.calendar()
        self.assertEqual(calendar['availability'], [one, two, three])
        self.assertEqual(calendar['free'], [interval('2027-01-02T08:00:00Z', '2027-01-02T11:30:00Z')])

    def test_busy_fixed_and_uncertain_capacity(self):
        self.zone()
        self.submit(timed('busy', '2027-01-02T00:00:00Z', '2027-01-02T06:00:00Z'),
                    timed('unknown', '2027-01-02T06:00:00Z', '2027-01-02T08:00:00Z'),
                    timed('free', '2027-01-02T08:00:00Z', '2027-01-03T00:00:00Z'))
        self.event(start_at='2027-01-02T07:00:00Z', end_at='2027-01-02T09:00:00Z')
        fixed = self.event(start_at='2027-01-02T08:30:00Z', end_at='2027-01-02T10:00:00Z')
        opened = self.event(start_at='2027-01-02T16:00:00Z')
        calendar = self.calendar()
        self.assertEqual(calendar['free'], [interval('2027-01-02T10:00:00Z', '2027-01-02T16:00:00Z')])
        self.assertEqual(calendar['unknown'], [interval('2027-01-02T06:00:00Z', '2027-01-02T07:00:00Z'),
                                               interval('2027-01-02T16:00:00Z', '2027-01-03T00:00:00Z')])
        self.assertIn(fixed, calendar['events'])
        self.assertIn(opened, calendar['events'])
        self.assertIsNone(opened['end_at'])
        self.assertEqual({d['code'] for d in calendar['diagnostics']}, {'overlapping_events', 'open_ended_event'})
        self.assertEqual(self.calendar('2027-01-03')['events'], [])

    def test_conflicting_batch_is_atomic_with_structured_details(self):
        self.zone()
        a, = self.submit(timed('free', '2027-01-02T08:00:00Z', '2027-01-02T10:00:00Z'))
        pairs = (
            (timed('busy', '2027-01-02T06:00:00Z', '2027-01-02T07:00:00Z'),
             timed('unknown', '2027-01-02T09:00:00Z', '2027-01-02T11:00:00Z')),
            (timed('free', '2027-01-02T11:00:00Z', '2027-01-02T13:00:00Z'),
             timed('busy', '2027-01-02T12:00:00Z', '2027-01-02T14:00:00Z')),
        )
        for first, second in pairs:
            conflict = self.submit(first, second, expected=409)['detail']
            self.assertEqual(conflict['code'], 'availability_conflict')
            diagnostic, = conflict['diagnostics']
            self.assertEqual(diagnostic['code'], 'availability_conflict')
            self.assertTrue(diagnostic['metadata']['start_at'])
            self.assertTrue(diagnostic['metadata']['end_at'])
            self.assertEqual(self.calendar()['availability'], [a])
        self.submit(timed('free', '2027-01-02T11:00:00Z', '2027-01-02T12:00:00Z'),
                    {'state': 'free', 'local_date': '2027-01-02', 'start_at': '2027-01-02T11:00:00Z'}, expected=422)
        self.assertEqual(self.calendar()['availability'], [a])

    def test_availability_patch_is_versioned_and_conflict_preserves_snapshot(self):
        self.zone()
        first, second = self.submit(timed('free', '2027-01-02T08:00:00Z', '2027-01-02T10:00:00Z'),
                                    timed('busy', '2027-01-02T10:00:00Z', '2027-01-02T11:00:00Z'))
        path = f'{AVAILABILITY}/{first["id"]}'
        tag = self.request('GET', path).headers['ETag']
        self.request('PATCH', path, expected=428, json={'state': 'unknown'})
        self.request('DELETE', path, expected=428)
        self.patch(path, {'end_at': '2027-01-02T10:01:00Z'}, expected=409)
        self.assertEqual(self.request('GET', path).json(), first)
        changed = self.patch(path, {'state': 'unknown'}).json()
        self.assertEqual(changed['version'], first['version'] + 1)
        self.assertEqual(changed['start_at'], first['start_at'])
        self.request('DELETE', path, expected=412, headers={'If-Match': tag})
        self.request('DELETE', path, expected=204, headers={'If-Match': self.request('GET', path).headers['ETag']})
        self.request('GET', path, expected=404)
        self.assertEqual(self.calendar()['availability'], [second])

    def test_concurrent_conflicting_availability_creates_one_row(self):
        self.zone()
        barrier = Barrier(2)

        def create(state):
            barrier.wait(timeout=5)
            return self.client.post(AVAILABILITY, json={'entries': [{'state': state, 'local_date': '2027-01-02'}]})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(create, ['free', 'busy']))
        self.assertEqual(sorted(r.status_code for r in responses), [201, 409], [r.text for r in responses])
        self.assertEqual(len(self.calendar()['availability']), 1)

    def test_date_range_validation(self):
        self.zone()
        for path in (SCHEDULE, EVENTS, AVAILABILITY):
            self.request('GET', path, params=day_query('2027-01-01', '2027-01-31'))
            for start, end in (('2027-01-01', '2027-02-01'), ('2027-02-01', '2027-01-01'),
                               ('1798761600', '2027-01-01'), ('9999-12-31', '9999-12-31')):
                self.request('GET', path, expected=422, params=day_query(start, end))

    def test_calendar_service_reads_are_owner_only_and_transaction_neutral(self):
        settings = self.zone()
        from app.scheduling.service import CalendarDay, ScheduleService

        with Session(self.engine) as session, session.begin():
            transaction = session.get_transaction()
            calendar = ScheduleService(session).calendar_day(date(2027, 1, 2), context=_issue_owner_context())
            self.assertIsInstance(calendar, CalendarDay)
            self.assertEqual(calendar.settings.version, settings['version'])
            self.assertIs(session.get_transaction(), transaction)
            for origin in (Origin.AGENT, Origin.SCHEDULED):
                context = issue_scoped_context(origin=origin, actor='fixture', allowed_actions=[], allowed_area_ids=[])
                with self.assertRaises(HTTPException) as failure:
                    ScheduleService(session).calendar_day(date(2027, 1, 2), context=context)
                self.assertEqual(failure.exception.status_code, 403)
                self.assertIs(session.get_transaction(), transaction)

    def test_category_deletion_detaches_event_and_advances_its_version(self):
        category = self.request('POST', '/api/categories', expected=201, json={'title': 'Area'}).json()
        row = self.event(category_id=category['id'])
        path = f'{EVENTS}/{row["id"]}'
        old = self.request('GET', path).headers['ETag']
        category_path = f'/api/categories/{category["id"]}'
        category_tag = self.request('GET', category_path).headers['ETag']
        self.request('DELETE', category_path, expected=204, headers={'If-Match': category_tag})
        changed = self.request('GET', path).json()
        self.assertIsNone(changed['category_id'])
        self.assertEqual(changed['version'], row['version'] + 1)
        self.request('PATCH', path, expected=412, json={'title': 'Stale'}, headers={'If-Match': old})

    def test_open_end_recomputes_cutoff_after_zone_change(self):
        self.zone('America/New_York')
        event = self.event(start_at='2027-01-03T03:00:00Z')
        self.submit(timed('free', '2027-01-02T00:00:00Z', '2027-01-04T00:00:00Z'))
        day = self.calendar()
        self.assertEqual(day['events'], [event])
        self.assertEqual(day['unknown'], [interval('2027-01-03T03:00:00Z', '2027-01-03T05:00:00Z')])
        self.zone('UTC')
        self.assertEqual(self.calendar()['events'], [])
        day = self.calendar('2027-01-03')
        self.assertEqual(day['events'], [event])
        self.assertEqual(day['unknown'], [interval('2027-01-03T03:00:00Z', '2027-01-04T00:00:00Z')])

    def test_database_enforces_settings_event_and_availability_shape(self):
        from sqlalchemy.exc import DBAPIError

        schema = self.schema
        for command in (
            f'INSERT INTO {schema}.scheduling_settings (id) VALUES (2)',
            f'UPDATE {schema}.scheduling_settings SET version=0',
            f'INSERT INTO {schema}.scheduling_events (title,start_at,source) VALUES (\'a\',now(),\'agent\')',
            f'INSERT INTO {schema}.scheduling_events (title,start_at,end_at) VALUES (\'a\',now(),now())',
            f'INSERT INTO {schema}.scheduling_events (title,start_at,status) VALUES (\'a\',now(),\'unknown\')',
            f'''INSERT INTO {schema}.scheduling_availability (state,start_at,end_at,local_date)
                VALUES ('free',now(),now()+interval '1 hour',CURRENT_DATE)''',
            f'''INSERT INTO {schema}.scheduling_availability (state,start_at,end_at)
                VALUES ('maybe',now(),now()+interval '1 hour')''',
            f'''INSERT INTO {schema}.scheduling_availability (state,start_at,end_at)
                VALUES ('busy',now(),'infinity')''',
        ):
            with self.subTest(command=command):
                with self.assertRaises(DBAPIError) as failure, self.engine.begin() as conn:
                    conn.exec_driver_sql(command)
                self.assertEqual(failure.exception.orig.sqlstate, '23514')

    def test_database_session_timezone_cannot_change_arithmetic_or_strong_tag(self):
        from sqlalchemy import event as sqlalchemy_event

        def set_zone(dbapi_connection, *_):
            previous = dbapi_connection.autocommit
            dbapi_connection.autocommit = True
            try:
                dbapi_connection.execute("SET TIME ZONE 'America/New_York'")
            finally:
                dbapi_connection.autocommit = previous

        sqlalchemy_event.listen(self.engine.pool, 'checkout', set_zone)
        self.addCleanup(sqlalchemy_event.remove, self.engine.pool, 'checkout', set_zone)
        self.zone('America/New_York')
        created = self.request('POST', EVENTS, expected=201, json={
            'title': 'Repeated hour', 'start_at': '2027-11-07T01:30:00-04:00', 'end_at': '2027-11-07T01:00:00-05:00',
        })
        path = f'{EVENTS}/{created.json()["id"]}'
        tag = self.request('GET', path).headers['ETag']
        self.assertEqual(tag, created.headers['ETag'])
        self.request('PATCH', path, json={'title': 'Still forward in UTC'}, headers={'If-Match': tag})

    def test_interval_dto_rejects_nonpositive_geometry(self):
        from pydantic import ValidationError

        from app.scheduling.service import Interval

        with self.assertRaises(ValidationError):
            Interval(start_at='2027-01-02T10:00:00Z', end_at='2027-01-02T09:00:00Z')

    def test_calendar_snapshot_cannot_combine_old_events_with_new_free_time(self):
        from queue import Queue
        from threading import Event as ThreadEvent
        from time import monotonic

        from sqlalchemy import event as sqlalchemy_event, text

        from app.scheduling.schemas import AvailabilityBatch, EventInput
        from app.scheduling.service import ScheduleService

        self.zone()
        events_read = ThreadEvent()
        continue_read = ThreadEvent()
        writer_backend = Queue()
        start, end = '2027-01-02T09:00:00Z', '2027-01-02T10:00:00Z'

        def pause_between_calendar_queries(conn, cursor, statement, params, context, executemany):
            if statement.startswith('SELECT') and f'FROM {self.schema}.scheduling_events' in statement:
                events_read.set()
                if not continue_read.wait(timeout=10):
                    raise RuntimeError('Calendar test did not release its reader')

        def add_event_then_availability():
            with Session(self.engine) as session:
                writer_backend.put(session.scalar(text('SELECT pg_backend_pid()')))
                service = ScheduleService(session)
                owner = _issue_owner_context()
                service.create_event(EventInput(title='Appointment', start_at=start, end_at=end), context=owner)
                service.create_availability(AvailabilityBatch(entries=[timed('free', start, end)]), context=owner)

        sqlalchemy_event.listen(self.engine, 'after_cursor_execute', pause_between_calendar_queries)
        self.addCleanup(sqlalchemy_event.remove, self.engine, 'after_cursor_execute', pause_between_calendar_queries)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reader = pool.submit(self.calendar)
            try:
                self.assertTrue(events_read.wait(timeout=5))
                writer = pool.submit(add_event_then_availability)
                pid = writer_backend.get(timeout=5)
                deadline = monotonic() + 5
                with self.engine.connect() as observer:
                    while not writer.done():
                        blocked = observer.scalar(text('''
                            SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
                                           AND NOT granted AND pid = :pid)
                        '''), {'pid': pid})
                        if blocked:
                            break
                        self.assertLess(monotonic(), deadline, 'Writer neither completed nor waited on the calendar read')
                        continue_read.wait(timeout=0.01)
            finally:
                continue_read.set()
            snapshot = reader.result(timeout=5)
            writer.result(timeout=5)

        self.assertEqual(snapshot['free'], [])
        self.assertEqual(snapshot['events'], [])
        self.assertEqual(snapshot['availability'], [])
        current = self.calendar()
        self.assertEqual(current['free'], [])
        self.assertEqual(len(current['events']), 1)
        self.assertEqual(len(current['availability']), 1)

    def test_disjoint_local_dates_reject_both_sides_of_midnight_rollback(self):
        zone = 'America/St_Johns'
        self.zone(zone)
        for day in ('2009-10-31', '2009-11-01'):
            with self.subTest(day=day):
                response = self.request('GET', SCHEDULE, params=day_query(day), expected=422)
                detail = response.json()['detail']
                self.assertEqual(detail['code'], 'disjoint_local_day')
                self.assertEqual(detail['metadata'], {'local_date': day, 'timezone': zone})
                self.submit({'state': 'free', 'local_date': day}, expected=422)

        self.zone('America/Havana')
        ordinary = self.calendar('2027-11-07')
        self.assertEqual(ordinary['window'], interval('2027-11-07T04:00:00Z', '2027-11-08T05:00:00Z'))
