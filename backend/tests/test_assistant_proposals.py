from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.agent.commands import CommandRequest, CommandService
from app.agent.models import AgentCommandReceipt
from app.agent.tools import registry
from app.approvals.schemas import Decision
from app.approvals.service import ProposalService
from app.db.database import Base, make_engine
from app.db.models import Chunk, Note, OperationAudit, Proposal, Task, WorkflowReceipt
from app.db.search import IndexStore
from app.knowledge.service import CoreService, Operation, acquire_core_lock
from app.main import app
from app.planning.models import DailyPlan
from app.policy import Action, Origin, _issue_owner_context, issue_approved_context, issue_scoped_context
from http_helpers import owner_headers


DAY = '2037-01-03'
PLANS = f'/api/plans/{DAY}'
REASON = 'Review the exact change'
TAG = '"' + '0' * 64 + '"'
PROPOSE_TASK = {'operation': 'propose_task', 'reason': REASON, 'data': {'title': '  Proposed fixture  '}}


def command(*actions, request_id=None):
    return CommandRequest.model_validate({'request_id': request_id or uuid4(), 'actions': actions})


class AssistantProposalTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'assistant_proposals_' + uuid4().hex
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
        settings = self.call('GET', '/api/schedule/settings')
        self.call('PATCH', '/api/schedule/settings', headers={'If-Match': settings.headers['ETag']},
                  json={'timezone': 'UTC'})

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def call(self, method, path, *, expected=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def execute(self, *actions, context=None, request_id=None):
        with Session(self.engine) as db:
            return CommandService(db).execute(command(*actions, request_id=request_id),
                                              context=context or _issue_owner_context())

    def count(self, model):
        with Session(self.engine) as db:
            return db.scalar(select(func.count()).select_from(model))

    def audits(self):
        with Session(self.engine) as db:
            return db.execute(select(OperationAudit.operation, OperationAudit.object_type, OperationAudit.object_id)
                              .order_by(OperationAudit.id)).all()

    def proposal(self, identifier):
        return self.call('GET', f'/api/proposals/{identifier}').json()

    def decide(self, identifier, decision='approve', expected=200, **kwargs):
        return self.call('POST', f'/api/proposals/{identifier}/{decision}', expected=expected, **kwargs).json()

    def addressed(self, operation, path, **fields):
        current = self.call('GET', path)
        return {'operation': operation, 'target_id': current.json()['id'], 'if_match': current.headers['ETag'],
                'reason': REASON, **fields}

    def plan_action(self, response, mode, **fields):
        return {'operation': 'propose_plan_revision', 'mode': mode, 'local_date': DAY, 'reason': REASON,
                'target_id': response.json()['id'], 'revision': response.json()['revision'],
                'if_match': response.headers['ETag'], **fields}

    @contextmanager
    def rejected_write(self, table, condition):
        with self.engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{self.schema}".{table} '
                              f'ADD CONSTRAINT fixture_failure CHECK ({condition}) NOT VALID'))
        try:
            yield
        finally:
            with self.engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE "{self.schema}".{table} DROP CONSTRAINT fixture_failure'))

    def test_owner_task_is_pending_and_only_approval_creates_it(self):
        try:
            receipt = self.execute(PROPOSE_TASK)
        except ValidationError:
            self.fail('The owner command schema must register explicit task proposals')
        identifier = receipt.results[0].proposal_id
        self.assertEqual(receipt.model_dump(mode='json')['results'],
                         [{'operation': 'propose_task', 'object_type': 'proposal', 'proposal_id': str(identifier)}])
        pending = self.proposal(identifier)
        self.assertEqual((pending['operation'], pending['status'], pending['origin'], pending['result']),
                         ('owner_action', 'pending', 'owner_http', None))
        self.assertEqual(pending['payload']['data']['title'], 'Proposed fixture')
        self.assertTrue({'actor', 'allowed_actions', 'expected_versions', 'request_id'}.isdisjoint(pending))
        self.assertEqual((self.count(Task), self.audits()), (0, []))
        approved = self.decide(identifier)
        saved = self.call('GET', '/api/tasks').json()
        self.assertEqual([(row['title'], row['id']) for row in saved], [('Proposed fixture', 1)])
        self.assertEqual(approved['result'], {'object_type': 'task', 'object_id': 1})
        self.assertEqual(self.decide(identifier), approved)
        self.assertEqual(self.decide(identifier, 'reject', expected=409), approved)
        self.assertEqual(self.execute(PROPOSE_TASK, request_id=receipt.request_id), receipt)
        self.assertEqual(self.audits(), [('task_create', 'task', 1)])

    def test_scoped_and_approval_contexts_cannot_submit_or_decide_owner_envelope(self):
        actions = {Action.TASK_CREATE, Action.TASK_DELETE, Action.CORE_UPDATE, Action.PLAN_ACTIVATE}
        scoped = issue_scoped_context(origin=Origin.AGENT, actor='fixture', allowed_actions=actions,
                                      allowed_area_ids=[1])
        owner = _issue_owner_context()
        executor = issue_approved_context(approver=owner, original=owner, proposal_id=uuid4(),
                                          action=Action.TASK_CREATE, area=None)
        try:
            identifier = self.execute(PROPOSE_TASK).results[0].proposal_id
        except ValidationError:
            self.fail('Owner proposal submission must be registered before testing its authority')
        for context in (scoped, executor):
            with self.subTest(context=context.origin), Session(self.engine) as db:
                for invoke in (
                    lambda: self.execute(PROPOSE_TASK, context=context),
                    lambda: ProposalService(db).decide(identifier, Decision.APPROVE, context=context),
                    lambda: ProposalService(db).submit(Action.TASK_CREATE, context=owner, values={'title': 'x'}),
                ):
                    with self.assertRaises(HTTPException) as rejection:
                        invoke()
                    self.assertEqual(rejection.exception.status_code, 403)
        self.decide(identifier, expected=401, headers={'Authorization': 'Bearer unauthorized'})
        self.decide(identifier, expected=422, json={'origin': 'owner_http'})
        self.assertEqual(self.count(Task), 0)

    def test_unregistered_actions_spoofed_authority_and_incomplete_reviews_fail_validation(self):
        active = {'operation': 'propose_plan_revision', 'mode': 'adaptation', 'target_id': 1,
                  'local_date': DAY, 'revision': 1, 'if_match': TAG, 'reason': REASON}
        for action in (
            {**PROPOSE_TASK, 'actor': 'owner'}, {**PROPOSE_TASK, 'expected_versions': {}},
            {**PROPOSE_TASK, 'reason': '  '}, {**PROPOSE_TASK, 'data': {'title': 'x', 'source': 'approved_proposal'}},
            {**PROPOSE_TASK, 'operation': 'owner_action'},
            {'operation': 'approve_proposal', 'target_id': 1},
            {'operation': 'delete_task', 'target_id': 1, 'if_match': TAG},
            {'operation': 'delete_memory', 'target_id': 1, 'if_match': TAG},
            {'operation': 'update_goal', 'target_id': 1, 'if_match': TAG, 'data': {}},
            {'operation': 'plan_activate', 'target_id': 1, 'if_match': TAG},
            {key: value for key, value in active.items() if key != 'target_id'},
            {key: value for key, value in active.items() if key != 'revision'},
            {key: value for key, value in active.items() if key != 'if_match'},
            {**active, 'if_match': 'W/' + TAG}, {**active, 'revision': True},
            {**active, 'mode': 'reviewed_revision', 'data': {'items': []}},
        ):
            with self.subTest(action=action), self.assertRaises(ValidationError):
                command(action)
        self.assertTrue(set(('propose_task', 'propose_task_deletion', 'update_goal', 'propose_plan_revision',
                             'propose_memory_deletion', 'approve_proposal')).isdisjoint(registry(None, None)))

    def test_link_drift_and_target_etag_make_approval_a_terminal_conflict(self):
        category = self.call('POST', '/api/categories', expected=201, json={'title': 'Fixture area'}).json()
        goal = self.call('POST', '/api/goals', expected=201,
                         json={'title': 'Fixture goal', 'category_id': category['id']}).json()
        goal_path = f'/api/goals/{goal["id"]}'
        task = self.call('POST', '/api/tasks', expected=201,
                         json={'title': 'Fixture task', 'goal_id': goal['id']}).json()
        task_path = f'/api/tasks/{task["id"]}'
        deletion = self.addressed('propose_task_deletion', task_path)
        change = self.addressed('update_goal', goal_path, data={'title': 'Changed goal'})
        try:
            receipt = self.execute(deletion, change)
        except ValidationError:
            self.fail('Task deletion and goal updates must be registered as review actions')
        delete_id, goal_id = (entry.proposal_id for entry in receipt.results)
        self.assertEqual(self.call('GET', goal_path).json(), goal)
        self.assertEqual(self.call('GET', task_path).json(), task)
        self.assertEqual(self.decide(goal_id)['result'], {'object_type': 'goal', 'object_id': goal['id']})
        conflict = self.decide(delete_id, expected=409)
        self.assertEqual(conflict['status'], 'conflict')
        self.assertEqual(self.decide(delete_id, expected=409), conflict)
        self.assertEqual(self.call('GET', task_path).json(), task)
        with self.assertRaises(HTTPException) as stale:
            self.execute(change)
        self.assertEqual(stale.exception.status_code, 412)
        fresh = self.execute(self.addressed('propose_task_deletion', task_path)).results[0].proposal_id
        self.assertEqual(self.decide(fresh)['result'], {'object_type': 'task', 'object_id': task['id']})
        self.call('GET', task_path, expected=404)

    def test_expiry_tampering_and_rejection_are_terminal_without_effect(self):
        class Earlier(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) - timedelta(minutes=11)

        try:
            with patch('app.approvals.service.datetime', Earlier):
                expired = self.execute(PROPOSE_TASK).results[0].proposal_id
            altered, rejected = (row.proposal_id for row in self.execute(PROPOSE_TASK, PROPOSE_TASK).results)
        except ValidationError:
            self.fail('Owner proposal must support sealed expiry and rejection')
        with Session(self.engine) as db, db.begin():
            row = db.get(Proposal, altered)
            db.get(WorkflowReceipt, (row.origin, row.request_id)).digest = '0' * 64
        for identifier, decision, code, status in (
            (expired, 'approve', 409, 'expired'), (altered, 'approve', 409, 'conflict'),
            (rejected, 'reject', 200, 'rejected'),
        ):
            terminal = self.decide(identifier, decision, expected=code)
            self.assertEqual(terminal['status'], status)
            self.assertEqual(self.decide(identifier, decision, expected=code), terminal)
        self.assertEqual((self.count(Task), self.audits()), (0, []))

    def test_owner_review_checks_expiry_again_after_live_validation(self):
        identifier = self.execute(PROPOSE_TASK).results[0].proposal_id
        expiry = datetime.fromisoformat(self.proposal(identifier)['expires_at'])
        check_times = iter((expiry - timedelta(seconds=1), expiry))

        class CrossingExpiry(datetime):
            @classmethod
            def now(cls, tz=None):
                return next(check_times, expiry).astimezone(tz)

        with patch('app.approvals.service.datetime', CrossingExpiry):
            terminal = self.decide(identifier, expected=409)
        self.assertEqual(terminal['status'], 'expired')
        self.assertEqual(self.decide(identifier, expected=409), terminal)
        self.assertEqual((self.count(Task), self.audits()), (0, []))

    def test_concurrent_reuse_of_command_id_creates_one_proposal_and_receipt(self):
        request_id = uuid4()
        barrier = Barrier(2, timeout=10)

        def submit():
            barrier.wait()
            return self.execute(PROPOSE_TASK, request_id=request_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [job.result() for job in (pool.submit(submit), pool.submit(submit))]
        self.assertEqual(first, second)
        self.assertEqual((self.count(Proposal), self.count(WorkflowReceipt), self.count(AgentCommandReceipt)), (1, 1, 1))
        with self.assertRaises(HTTPException) as duplicate:
            self.execute({**PROPOSE_TASK, 'reason': 'Different review reason'}, request_id=request_id)
        self.assertEqual(duplicate.exception.status_code, 409)

    def test_memory_deletion_rolls_back_on_database_failure_and_audits_once_under_concurrency(self):
        memory = self.execute({'operation': 'save_memory', 'data': {
            'kind': 'note', 'title': 'Fixture', 'body': 'Sensitive synthetic text',
        }}).results[0].objects[0].object_id
        path = f'/api/memory/{memory}'
        note_id = self.call('GET', path).json()['note_id']
        try:
            identifier = self.execute(self.addressed('propose_memory_deletion', path)).results[0].proposal_id
        except ValidationError:
            self.fail('Memory deletion must support an owner proposal')
        pending = self.proposal(identifier)
        self.assertNotIn('Sensitive synthetic text', str(pending))
        for table, condition in (
            ('operation_audit', "operation <> 'delete_memory'"),
            ('proposals', "operation <> 'owner_action' OR status <> 'approved'"),
        ):
            with self.subTest(table=table), self.rejected_write(table, condition):
                self.call('POST', f'/api/proposals/{identifier}/approve', expected=500)
                self.assertEqual(self.proposal(identifier), pending)
                self.call('GET', path)
                self.call('GET', f'/api/memory/notes/{note_id}')
        barrier = Barrier(2, timeout=10)

        def approve():
            barrier.wait()
            return self.decide(identifier)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [job.result() for job in (pool.submit(approve), pool.submit(approve))]
        self.assertEqual(first, second)
        self.assertEqual(first['result'], {'object_type': 'memory', 'object_id': memory})
        self.call('GET', path, expected=404)
        self.call('GET', f'/api/memory/notes/{note_id}', expected=404)
        self.assertEqual(self.audits(), [('save_memory', 'memory', memory), ('delete_memory', 'memory', memory)])

    def test_memory_deletion_expires_while_waiting_for_index_publisher_note_lock(self):
        memory = self.execute({'operation': 'save_memory', 'data': {
            'kind': 'note', 'title': 'Fixture', 'body': 'Synthetic indexed note',
        }}).results[0].objects[0].object_id
        path = f'/api/memory/{memory}'
        store = IndexStore(self.engine)
        snapshot = store.candidate('notes', 'fixture-profile')
        self.assertTrue(store.publish(snapshot, 'fixture-profile', [
            {'start': 0, 'text': snapshot.body, 'embedding': [0.25] * 1536},
        ]))
        before = self.call('GET', path)
        note_path = f'/api/memory/notes/{snapshot.id}'
        note_before = self.call('GET', note_path)
        identifier = self.execute(self.addressed('propose_memory_deletion', path)).results[0].proposal_id
        expiry = datetime.fromisoformat(self.proposal(identifier)['expires_at'])

        class ReviewClock(datetime):
            instant = expiry - timedelta(seconds=1)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        with patch('app.approvals.service.datetime', ReviewClock), ThreadPoolExecutor(max_workers=1) as pool:
            with Session(self.engine) as publisher, publisher.begin():
                # The index publisher takes the Note lock without the core lock.
                publisher.get(Note, snapshot.id, with_for_update=True)
                pid = publisher.scalar(text('SELECT pg_backend_pid()'))
                approval = pool.submit(self.client.post, f'/api/proposals/{identifier}/approve')
                with self.engine.connect() as observer:
                    check_waiter = text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_locks WHERE NOT granted AND :holder = ANY(pg_blocking_pids(pid))
                        )
                    """)
                    deadline = monotonic() + 5
                    while not observer.scalar(check_waiter, {'holder': pid}):
                        self.assertLess(monotonic(), deadline, 'Approval did not wait for the Note lock')
                        sleep(0.01)
                ReviewClock.instant = expiry + timedelta(seconds=1)
            response = approval.result(timeout=5)

        self.assertEqual(response.status_code, 409, response.text)
        terminal = response.json()
        self.assertEqual((terminal['status'], terminal['result']), ('expired', None))
        self.assertEqual(self.decide(identifier, expected=409), terminal)
        self.assertEqual(self.call('GET', path).json(), before.json())
        self.assertEqual(self.call('GET', path).headers['ETag'], before.headers['ETag'])
        self.assertEqual(self.call('GET', note_path).json(), note_before.json())
        with Session(self.engine) as db:
            self.assertEqual(db.execute(select(Chunk.note_id, Chunk.text)).all(), [(snapshot.id, snapshot.body)])
        self.assertEqual(self.audits(), [('save_memory', 'memory', memory)])

    def test_plan_review_requires_exact_draft_and_replays_legacy_plan_result(self):
        draft = self.call('POST', f'{PLANS}/draft', expected=201)
        reviewed = self.plan_action(draft, 'reviewed_revision')
        try:
            first = self.execute(reviewed)
        except ValidationError:
            self.fail('Exact draft review must be available as a batch step')
        identifier = first.results[0].proposal_id
        self.assertEqual(self.proposal(identifier)['payload']['etag'], draft.headers['ETag'])
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.decide(identifier)['result'], {'plan_id': draft.json()['id']})
        self.assertEqual(self.execute(reviewed, request_id=first.request_id), first)
        with self.assertRaises(HTTPException) as wrong_address:
            self.execute({**reviewed, 'target_id': reviewed['target_id'] + 100})
        self.assertEqual(wrong_address.exception.status_code, 404)

    def test_cancel_then_adapt_is_atomic_and_uses_reviewed_active_baseline(self):
        draft = self.call('POST', f'{PLANS}/draft', expected=201)
        proposal = self.call('POST', f'{PLANS}/revisions/1/proposal', expected=201,
                             headers={'If-Match': draft.headers['ETag']}, json={'reason': REASON}).json()
        self.decide(proposal['id'])
        active = self.call('GET', PLANS)
        event_id = self.call('POST', '/api/events', expected=201, json={
            'title': 'Fixture event', 'start_at': f'{DAY}T10:00:00Z', 'end_at': f'{DAY}T11:00:00Z',
        }).json()['id']
        event_path = f'/api/events/{event_id}'
        cancel = self.addressed('update_event', event_path, data={'status': 'cancelled'})
        del cancel['reason']
        adaptation = self.plan_action(active, 'adaptation', data={'items': []})
        request_id = uuid4()
        try:
            with self.rejected_write('workflow_receipts', "origin <> 'owner_http'"):
                with self.assertRaises(HTTPException) as failure:
                    self.execute(cancel, adaptation, request_id=request_id)
                self.assertEqual(failure.exception.status_code, 500)
        except ValidationError:
            self.fail('Active adaptation must join the event change in the command transaction')
        self.assertEqual(self.call('GET', event_path).json()['status'], 'scheduled')
        self.assertEqual((self.count(DailyPlan), self.count(Proposal), self.count(AgentCommandReceipt)), (1, 1, 0))

        for changes, expected in (({'if_match': TAG}, 412), ({'revision': 2}, 404), ({'target_id': 99}, 404)):
            with self.subTest(changes=changes), self.assertRaises(HTTPException) as stale:
                self.execute(cancel, {**adaptation, **changes}, request_id=request_id)
            self.assertEqual(stale.exception.status_code, expected)
        self.assertEqual(self.call('GET', event_path).json()['status'], 'scheduled')

        receipt = self.execute(cancel, adaptation, adaptation, request_id=request_id)
        self.assertEqual(self.call('GET', event_path).json()['status'], 'cancelled')
        self.assertEqual(self.call('GET', PLANS).json(), active.json())
        first, second = (row.proposal_id for row in receipt.results[1:])
        self.assertNotEqual(first, second)
        self.assertEqual([self.proposal(i)['payload']['revision'] for i in (first, second)], [2, 3])
        self.assertEqual(self.count(WorkflowReceipt), 3)
        self.assertEqual(self.execute(cancel, adaptation, adaptation, request_id=request_id), receipt)
        with self.assertRaises(HTTPException) as duplicate:
            self.execute(cancel, adaptation, request_id=request_id)
        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertEqual(self.decide(first)['result'], {'plan_id': self.proposal(first)['target_id']})
        self.assertEqual(self.decide(second, expected=409)['status'], 'conflict')

    def test_adaptation_etag_is_checked_after_a_competing_core_edit(self):
        task = self.call('POST', '/api/tasks', expected=201, json={'title': 'Task on active plan'}).json()
        task_tag = self.call('GET', f'/api/tasks/{task["id"]}').headers['ETag']
        draft = self.call('POST', f'{PLANS}/draft', expected=201)
        submission = self.execute(self.plan_action(draft, 'reviewed_revision'))
        self.decide(submission.results[0].proposal_id)
        active = self.call('GET', PLANS)
        self.assertEqual(len(active.json()['items']), 1)
        adaptation = self.plan_action(active, 'adaptation')
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(self.engine) as writer, writer.begin():
                acquire_core_lock(writer)
                pid = writer.scalar(text('SELECT pg_backend_pid()'))
                waiting = pool.submit(self.execute, adaptation)
                with self.engine.connect() as observer:
                    check_waiter = text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
                            AND :holder = ANY(pg_blocking_pids(pid))
                        )
                    """)
                    deadline = monotonic() + 5
                    while not observer.scalar(check_waiter, {'holder': pid}):
                        self.assertLess(monotonic(), deadline, 'Adaptation did not await the core lock')
                        sleep(0.01)
                core = CoreService(writer, Task)
                update = core.prepare(Operation.UPDATE, record_id=task['id'], values={'status': 'done'})
                core.apply(update, _issue_owner_context(), if_match=task_tag, require_if_match=True)
            with self.assertRaises(HTTPException) as stale:
                waiting.result(timeout=5)
        self.assertEqual(stale.exception.status_code, 412)
        self.assertEqual((self.count(DailyPlan), self.count(Proposal), self.count(WorkflowReceipt)), (1, 1, 1))
        current = self.call('GET', PLANS)
        self.assertEqual(current.json()['id'], active.json()['id'])
        self.assertNotEqual(current.headers['ETag'], active.headers['ETag'])

    def test_trusted_phase_two_scope_retains_l0_l1_l2_behavior(self):
        for level in ('L0', 'L1', 'L2'):
            area_id = self.call('POST', '/api/categories', expected=201,
                                json={'title': f'Fixture {level}', 'autonomy_level': level}).json()['id']
            scoped = issue_scoped_context(origin=Origin.SCHEDULED, actor='scripted-fixture',
                                          allowed_actions=[Action.TASK_CREATE], allowed_area_ids=[area_id])
            with self.subTest(level=level), Session(self.engine) as db:
                service = ProposalService(db)
                values = {'title': f'Draft for {level}', 'category_id': area_id}
                if level == 'L0':
                    with self.assertRaises(HTTPException) as denied:
                        service.submit(Action.TASK_CREATE, context=scoped, values=values, reason=REASON)
                    self.assertEqual(denied.exception.status_code, 403)
                    continue
                submission = service.submit(Action.TASK_CREATE, context=scoped, values=values, reason=REASON)
                self.assertEqual(service.submit(Action.TASK_CREATE, context=scoped, values=values, reason=REASON),
                                 submission)
                if level == 'L1':
                    self.assertEqual(submission.status, 'pending')
                    result = self.decide(submission.proposal_id)['result']
                    self.assertEqual(set(result), {'task_id'})
                else:
                    self.assertEqual(submission.status, 'applied')
                    self.assertIsNotNone(submission.task_id)
                    self.assertIsNone(submission.proposal_id)
        self.assertCountEqual([row['title'] for row in self.call('GET', '/api/tasks').json()],
                              ['Draft for L1', 'Draft for L2'])
