from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.approvals.schemas import Decision
from app.approvals.service import ProposalService
from app.db.database import Base, make_engine
from app.db.models import OperationAudit, Proposal, WorkflowReceipt
from app.main import app
from app.planning.models import DailyPlan
from app.planning.service import PlanService
from app.policy import Action, AreaPolicy, Origin, _issue_owner_context, issue_approved_context, issue_scoped_context
from http_helpers import owner_headers


DAY = '2035-01-02'
PLANS = f'/api/plans/{DAY}'
SETTINGS = '/api/schedule/settings'
REASON = {'reason': 'Review the revised day'}
START = '2035-01-02T09:00:00Z'
END = '2035-01-02T13:00:00Z'
EVENT = {'title': 'Appointment', 'start_at': '2035-01-02T11:00:00Z', 'end_at': '2035-01-02T11:30:00Z'}


class PlanApprovalTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'plan_approval_test_' + uuid4().hex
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
        self.edit(SETTINGS, {'timezone': 'UTC', 'reserve_minutes': 0})

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def call(self, method, path, *, expected=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def edit(self, path, data):
        tag = self.call('GET', path).headers['ETag']
        return self.call('PATCH', path, headers={'If-Match': tag}, json=data)

    def free(self):
        return self.call('POST', '/api/availability', expected=201, json={'entries': [
            {'state': 'free', 'start_at': START, 'end_at': END},
        ]}).json()[0]

    def task(self, **fields):
        return self.call('POST', '/api/tasks', expected=201, json={'title': 'Reviewed task', **fields}).json()

    def draft(self):
        return self.call('POST', f'{PLANS}/draft', expected=201)

    @staticmethod
    def revision_path(draft):
        return f'{PLANS}/revisions/{draft.json()["revision"]}'

    def propose(self, draft):
        return self.call('POST', f'{self.revision_path(draft)}/proposal', expected=201, json=REASON,
                         headers={'If-Match': draft.headers['ETag']}).json()

    def decide(self, proposal, *, decision='approve', expected=200):
        return self.call('POST', f'/api/proposals/{proposal["id"]}/{decision}', expected=expected).json()

    def adapt(self, **fields):
        return self.call('POST', f'{PLANS}/adaptation', expected=201, json={**REASON, **fields}).json()

    def count(self, model, *filters):
        with Session(self.engine) as db:
            return db.scalar(select(func.count()).select_from(model).where(*filters))

    def activation_audits(self):
        with Session(self.engine) as db:
            return [(row.object_id, row.result, row.origin, row.actor_class) for row in db.scalars(
                select(OperationAudit).where(OperationAudit.operation == 'plan_activate').order_by(OperationAudit.id)
            )]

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

    def test_owner_approves_reviewed_draft_and_replays_its_durable_result(self):
        task = self.task()
        draft = self.draft()
        self.assertEqual([item['scheduled_start'] for item in draft.json()['items']], [None])
        self.assertTrue(draft.json()['diagnostics'])
        proposal = self.propose(draft)
        plan_id = draft.json()['id']
        self.assertEqual((proposal['status'], proposal['operation'], proposal['origin'], proposal['area_id'],
                          proposal['target_id'], proposal['result']),
                         ('pending', 'plan_activate', 'owner_http', None, plan_id, None))
        self.assertEqual((proposal['payload']['plan_id'], proposal['payload']['etag']),
                         (plan_id, draft.headers['ETag']))
        created_at = datetime.fromisoformat(proposal['created_at'])
        expires_at = datetime.fromisoformat(proposal['expires_at'])
        self.assertEqual((created_at.utcoffset(), expires_at.utcoffset()), (timedelta(0), timedelta(0)))
        self.assertEqual(expires_at - created_at, timedelta(minutes=10))
        self.assertTrue({'actor', 'allowed_actions', 'allowed_area_ids', 'request_id'}.isdisjoint(proposal))
        self.assertEqual(self.call('GET', '/api/proposals').json(), [proposal])
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

        approved = self.decide(proposal)
        self.assertEqual(approved['status'], 'approved')
        self.assertEqual(approved['result'], {'plan_id': plan_id})
        self.assertIsNotNone(approved['decided_at'])
        fresh_client = TestClient(app, headers=owner_headers(), raise_server_exceptions=False)
        self.addCleanup(fresh_client.close)
        active = fresh_client.get(PLANS).json()
        self.assertEqual((active['id'], active['status'], active['items']),
                         (plan_id, 'active', draft.json()['items']))
        self.assertEqual(fresh_client.post(f'/api/proposals/{proposal["id"]}/approve').json(), approved)
        self.assertEqual(self.decide(proposal, decision='reject', expected=409), approved)
        self.assertEqual(self.count(DailyPlan, DailyPlan.status == 'active'), 1)
        self.assertEqual(self.activation_audits(), [(plan_id, 'applied', 'approval', 'approval_executor')])
        self.assertEqual(self.call('GET', f'/api/tasks/{task["id"]}').json(), task)

    def test_rejection_is_terminal_and_leaves_the_draft_unchanged(self):
        draft = self.draft()
        proposal = self.propose(draft)
        rejected = self.decide(proposal, decision='reject')
        self.assertEqual((rejected['status'], rejected['result']), ('rejected', None))
        self.assertEqual(self.decide(proposal, decision='reject'), rejected)
        self.assertEqual(self.decide(proposal, expected=409), rejected)
        self.assertEqual(self.call('GET', self.revision_path(draft)).json(), draft.json())
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_owner_approval_context_cannot_activate_an_unproposed_draft(self):
        reviewed = self.propose(self.draft())
        unproposed = self.draft()
        owner = _issue_owner_context()
        unproposed_id = unproposed.json()['id']

        for proposal_id in (uuid4(), UUID(reviewed['id'])):
            with self.subTest(proposal_id=proposal_id), Session(self.engine) as db, db.begin():
                plans = PlanService(db)
                snapshot = plans.get_draft_for_proposal(unproposed_id, context=owner,
                                                        if_match=unproposed.headers['ETag'])
                executor = issue_approved_context(approver=owner, original=owner, proposal_id=proposal_id,
                                                  action=Action.PLAN_ACTIVATE, area=None, sensitive=True)
                prior_mutator = getattr(plans, '_activate', None)
                if prior_mutator is not None:
                    prior_mutator(unproposed_id, executor, expected=snapshot)
                self.assertEqual(db.get(DailyPlan, unproposed_id).status, 'draft')

        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])
        self.assertEqual(self.decide(reviewed)['result'], {'plan_id': reviewed['target_id']})
        self.assertEqual(self.call('GET', self.revision_path(unproposed)).json()['status'], 'draft')

    def test_proposal_requires_exact_etag_nonblank_reason_and_owner_context(self):
        draft = self.draft()
        route = f'{self.revision_path(draft)}/proposal'
        tag = draft.headers['ETag']
        self.call('POST', route, expected=428, json=REASON)
        for headers in ([('If-Match', tag), ('If-Match', tag)], {'If-Match': '*'}, {'If-Match': 'W/' + tag}):
            with self.subTest(headers=headers):
                self.call('POST', route, expected=412, headers=headers, json=REASON)
        for body in ({'reason': '  '}, {**REASON, 'actor': 'owner'}, {**REASON, 'allowed_actions': ['plan_activate']},
                     {**REASON, 'request_id': str(uuid4())}, {**REASON, 'expected_versions': {}},
                     {**REASON, 'expires_at': '2036-01-01T10:00:00Z'}, {**REASON, 'payload': {'items': []}}):
            with self.subTest(body=body):
                self.call('POST', route, expected=422, headers={'If-Match': tag}, json=body)
        self.call('POST', route, expected=401, headers={'Authorization': 'Bearer unauthorized', 'If-Match': tag},
                  json=REASON)
        self.call('POST', f'{PLANS}/revisions/9/proposal', expected=404, headers={'If-Match': tag}, json=REASON)
        self.edit(self.revision_path(draft), {'items': []})
        self.call('POST', route, expected=412, headers={'If-Match': tag}, json=REASON)
        self.assertEqual(self.count(Proposal), 0)
        self.assertEqual(self.count(WorkflowReceipt), 0)

    def test_scoped_l2_grants_cannot_create_or_decide_plan_proposals(self):
        area = self.call('POST', '/api/categories', expected=201,
                         json={'title': 'Trusted area', 'autonomy_level': 'L2'}).json()['id']
        draft = self.draft()
        proposal = self.propose(draft)
        owner = _issue_owner_context()
        for origin in (Origin.AGENT, Origin.SCHEDULED):
            scoped = issue_scoped_context(origin=origin, actor='fixture', allowed_actions=[Action.PLAN_ACTIVATE],
                                          allowed_area_ids=[area])
            with self.subTest(origin=origin), Session(self.engine) as db:
                service = ProposalService(db)
                for invoke in (
                    lambda: service.submit(Action.PLAN_ACTIVATE, context=scoped, target_id=draft.json()['id']),
                    lambda: service.propose_plan(date.fromisoformat(DAY), draft.json()['revision'],
                                                 context=scoped, if_match=draft.headers['ETag'], reason='Spoofed'),
                    lambda: service.propose_adaptation(date.fromisoformat(DAY), context=scoped, reason='Spoofed'),
                    lambda: service.decide(UUID(proposal['id']), Decision.APPROVE, context=scoped),
                ):
                    with self.assertRaises(HTTPException) as rejection:
                        invoke()
                    self.assertEqual(rejection.exception.status_code, 403)
                with self.assertRaises(ValueError):
                    issue_approved_context(approver=owner, original=scoped, proposal_id=UUID(proposal['id']),
                                           action=Action.PLAN_ACTIVATE, area=AreaPolicy(area, True, 'L2'),
                                           sensitive=True)
        route = f'/api/proposals/{proposal["id"]}/approve'
        self.call('POST', route, expected=422, json={'actor': 'owner', 'action': 'plan_activate'})
        self.call('POST', route, expected=401, headers={'Authorization': 'Bearer unauthorized'})
        self.assertEqual(self.call('GET', f'/api/proposals/{proposal["id"]}').json(), proposal)
        self.call('GET', PLANS, expected=404)

    def test_structured_adaptation_waits_for_one_approval_and_preserves_history(self):
        self.free()
        one = self.task(estimated_minutes=30)
        two = self.task()
        baseline = self.draft()
        self.decide(self.propose(baseline))
        before = self.call('GET', PLANS).json()
        items = [{'task_id': two['id']}, {'task_id': one['id'], 'scheduled_start': '2035-01-02T10:00:00Z',
                                        'scheduled_end': '2035-01-02T10:30:00Z'}]
        proposal = self.adapt(items=items)
        plan_id = proposal['payload']['plan_id']
        revision = proposal['payload']['revision']
        candidate = self.call('GET', f'{PLANS}/revisions/{revision}').json()
        self.assertEqual((candidate['status'], candidate['base_active_revision']), ('draft', before['revision']))
        self.assertEqual(self.call('GET', PLANS).json(), before)
        self.assertEqual([audit[0] for audit in self.activation_audits()], [before['id']])

        # A manual adaptation's captured dependencies exclude unrelated candidates.
        self.task()
        self.assertEqual(self.decide(proposal)['result'], {'plan_id': plan_id})
        after = self.call('GET', PLANS).json()
        self.assertEqual((after['id'], after['status']), (plan_id, 'active'))
        self.assertEqual([(i['task_id'], i['scheduled_start']) for i in after['items']],
                         [(two['id'], None), (one['id'], items[1]['scheduled_start'])])
        old = self.call('GET', self.revision_path(baseline)).json()
        self.assertEqual((old['status'], old['items']), ('superseded', before['items']))
        for task in (one, two):
            self.assertEqual(self.call('GET', f'/api/tasks/{task["id"]}').json(), task)

    def test_adaptation_requires_active_plan_and_rejects_invalid_timed_items(self):
        self.call('POST', f'{PLANS}/adaptation', expected=404, json=REASON)
        task = self.task(estimated_minutes=30)
        baseline = self.draft()
        self.decide(self.propose(baseline))
        self.call('POST', f'{PLANS}/adaptation', expected=422, json={**REASON, 'status': 'active'})
        self.call('POST', f'{PLANS}/adaptation', expected=409, json={**REASON, 'items': [
            {'task_id': task['id'], 'scheduled_start': START, 'scheduled_end': END},
        ]})
        self.assertEqual(self.count(DailyPlan), 1)
        self.assertEqual(self.count(Proposal), 1)
        self.assertEqual(self.count(WorkflowReceipt), 1)

    def test_proposal_rejects_a_draft_with_a_fully_elapsed_slot(self):
        self.free()
        task = self.task(estimated_minutes=5)
        draft = self.draft()
        end = datetime.fromisoformat(draft.json()['items'][0]['scheduled_end'])

        class AtSlotEnd(datetime):
            @classmethod
            def now(cls, tz=None):
                return end.astimezone(tz)

        with patch('app.planning.service.datetime', AtSlotEnd), patch('app.approvals.service.datetime', AtSlotEnd):
            response = self.call('POST', f'{self.revision_path(draft)}/proposal', expected=409, json=REASON,
                                 headers={'If-Match': draft.headers['ETag']})
            detail = response.json()['detail']
            self.assertEqual(detail['code'], 'plan_slots_elapsed')
            self.assertEqual([(entry['code'], entry['metadata']['task_id']) for entry in detail['diagnostics']],
                             [('slot_elapsed', task['id'])])
            self.assertEqual(self.call('GET', self.revision_path(draft)).json(), draft.json())
        self.assertEqual(self.count(Proposal), 0)
        self.assertEqual(self.count(WorkflowReceipt), 0)
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_approval_conflicts_if_a_slot_elapses_before_proposal_expiry(self):
        self.free()
        baseline = self.draft()
        self.decide(self.propose(baseline))
        active = self.call('GET', PLANS)
        self.task(estimated_minutes=5)

        class ReviewClock(datetime):
            instant = datetime(2035, 1, 2, 9, tzinfo=UTC)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        with patch('app.planning.service.datetime', ReviewClock), patch('app.approvals.service.datetime', ReviewClock):
            draft = self.draft()
            proposal = self.propose(draft)
            expires = self.propose(draft)
            ReviewClock.instant = datetime.fromisoformat(draft.json()['items'][0]['scheduled_end'])
            self.assertLess(ReviewClock.instant, datetime.fromisoformat(proposal['expires_at']))
            terminal = self.decide(proposal, expected=409)
            self.assertEqual((terminal['status'], terminal['result']), ('conflict', None))
            self.assertIsNotNone(terminal['decided_at'])
            ReviewClock.instant = datetime.fromisoformat(proposal['expires_at'])
            self.assertEqual(self.decide(proposal, expected=409), terminal)
            self.assertEqual(self.decide(expires, expected=409)['status'], 'expired')
        self.assertEqual(self.call('GET', f'/api/proposals/{proposal["id"]}').json(), terminal)
        self.assertEqual(self.call('GET', self.revision_path(draft)).json(), draft.json())
        self.assertEqual(self.call('GET', PLANS).headers['ETag'], active.headers['ETag'])
        self.assertEqual(self.call('GET', PLANS).json(), active.json())
        self.assertEqual([audit[0] for audit in self.activation_audits()], [baseline.json()['id']])

    def test_two_concurrent_approvals_have_one_winner_and_one_terminal_conflict(self):
        first = self.propose(self.draft())
        second = self.propose(self.draft())
        barrier = Barrier(2, timeout=10)

        def approve(proposal):
            barrier.wait()
            return self.client.post(f'/api/proposals/{proposal["id"]}/approve')

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, (first, second)))
        self.assertEqual(sorted(response.status_code for response in results), [200, 409])
        results_by_status = {response.status_code: response.json() for response in results}
        winner, loser = results_by_status[200], results_by_status[409]
        self.assertEqual((winner['status'], loser['status']), ('approved', 'conflict'))
        self.assertEqual(self.decide(winner), winner)
        self.assertEqual(self.decide(loser, expected=409), loser)
        self.assertEqual(self.call('GET', PLANS).json()['id'], winner['result']['plan_id'])
        self.assertEqual(self.count(DailyPlan, DailyPlan.status == 'active'), 1)
        self.assertEqual(len(self.activation_audits()), 1)

    def test_expired_review_is_terminal_and_seal_prevents_extending_the_window(self):
        class Earlier(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) - timedelta(minutes=11)

        draft = self.draft()
        with patch('app.approvals.service.datetime', Earlier):
            expired = self.propose(draft)
            altered = self.propose(draft)
            rejected_late = self.propose(draft)
        self.assertEqual(self.call('GET', f'/api/proposals/{expired["id"]}').json()['status'], 'expired')
        with Session(self.engine) as db, db.begin():
            db.get(Proposal, UUID(altered['id'])).expires_at = datetime.now(UTC) + timedelta(minutes=1)
        self.assertEqual(self.decide(altered, expected=409)['status'], 'conflict')
        terminal = self.decide(expired, expected=409)
        self.assertEqual((terminal['status'], terminal['result']), ('expired', None))
        self.assertEqual(self.decide(expired, expected=409), terminal)
        self.assertEqual(self.decide(rejected_late, decision='reject', expected=409)['status'], 'expired')
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_expiry_at_live_snapshot_validation_cannot_promote_a_plan(self):
        proposal = self.propose(self.draft())
        expiry = datetime.fromisoformat(proposal['expires_at'])
        check_times = iter((expiry - timedelta(seconds=1), expiry))

        class CrossingExpiry(datetime):
            @classmethod
            def now(cls, tz=None):
                return next(check_times, expiry).astimezone(tz)

        with patch('app.approvals.service.datetime', CrossingExpiry):
            self.assertEqual(self.decide(proposal, expected=409)['status'], 'expired')
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_changed_draft_proposal_snapshot_or_receipt_conflicts(self):
        draft = self.draft()
        edited = self.propose(draft)
        self.edit(self.revision_path(draft), {'items': []})
        self.assertEqual(self.decide(edited, expected=409)['status'], 'conflict')

        fresh = self.draft()
        for alteration in ('payload', 'expected_versions', 'actor', 'receipt_digest', 'missing_receipt'):
            with self.subTest(alteration=alteration):
                pending = self.propose(fresh)
                with Session(self.engine) as db, db.begin():
                    row = db.get(Proposal, UUID(pending['id']))
                    receipt = db.get(WorkflowReceipt, (row.origin, row.request_id))
                    if alteration == 'payload':
                        row.payload = {**row.payload, 'dependency_digest': '0' * 64}
                    elif alteration == 'expected_versions':
                        row.expected_versions = {'fixture': 'changed'}
                    elif alteration == 'actor':
                        row.actor = 'different-owner'
                    elif alteration == 'receipt_digest':
                        receipt.digest = '0' * 64
                    else:
                        db.delete(receipt)
                self.assertEqual(self.decide(pending, expected=409)['status'], 'conflict')
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_live_calendar_task_and_area_changes_make_pending_proposals_stale(self):
        availability = self.free()
        area = self.call('POST', '/api/categories', expected=201,
                         json={'title': 'Linked area', 'autonomy_level': 'L2'}).json()
        task = self.task(category_id=area['id'], estimated_minutes=30)
        initial = self.propose(self.draft())
        event = self.call('POST', '/api/events', expected=201, json=EVENT).json()
        self.assertEqual(self.decide(initial, expected=409)['status'], 'conflict')

        changes = (
            lambda: self.edit(f'/api/events/{event["id"]}', {'title': 'New event title'}),
            lambda: self.call('POST', '/api/availability', expected=201, json={'entries': [
                {'state': 'busy', 'start_at': '2035-01-02T13:15:00Z', 'end_at': '2035-01-02T13:30:00Z'},
            ]}),
            lambda: self.edit(f'/api/availability/{availability["id"]}', {'end_at': '2035-01-02T12:00:00Z'}),
            lambda: self.edit(SETTINGS, {'reserve_minutes': 5}),
            lambda: self.edit(f'/api/tasks/{task["id"]}', {'estimated_minutes': 45}),
            lambda: self.edit(f'/api/categories/{area["id"]}', {'autonomy_level': 'L0'}),
        )
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                draft = self.draft()
                pending = self.propose(draft)
                change()
                self.call('POST', f'{self.revision_path(draft)}/proposal', expected=409, json=REASON,
                          headers={'If-Match': draft.headers['ETag']})
                self.assertEqual(self.decide(pending, expected=409)['status'], 'conflict')
        self.call('GET', PLANS, expected=404)
        self.assertEqual(self.activation_audits(), [])

    def test_postgres_failure_rolls_back_promotion_supersession_audit_and_decision(self):
        baseline = self.draft()
        self.decide(self.propose(baseline))
        before = self.call('GET', PLANS).json()
        proposal = self.adapt()
        candidate_id = proposal['target_id']
        for table, condition in (
            ('daily_plans', f"id <> {candidate_id} OR status <> 'active'"),
            ('operation_audit', "operation <> 'plan_activate'"),
            ('proposals', "operation <> 'plan_activate' OR status <> 'approved'"),
        ):
            with self.subTest(table=table), self.rejected_write(table, condition):
                self.call('POST', f'/api/proposals/{proposal["id"]}/approve', expected=500)
                self.assertEqual(self.call('GET', PLANS).json(), before)
                revisions = self.call('GET', f'{PLANS}/revisions').json()
                self.assertEqual([(row['id'], row['status']) for row in revisions],
                                 [(candidate_id, 'draft'), (before['id'], 'active')])
                self.assertEqual(self.call('GET', f'/api/proposals/{proposal["id"]}').json(), proposal)
                self.assertEqual([audit[0] for audit in self.activation_audits()], [before['id']])
        self.assertEqual(self.decide(proposal)['result'], {'plan_id': candidate_id})

    def test_failed_adaptation_receipt_write_rolls_back_new_revision_and_proposal(self):
        baseline = self.draft()
        self.decide(self.propose(baseline))
        before = self.call('GET', PLANS).json()
        with self.rejected_write('workflow_receipts', "origin <> 'owner_http'"):
            self.call('POST', f'{PLANS}/adaptation', expected=500, json=REASON)
        self.assertEqual(self.call('GET', PLANS).json(), before)
        self.assertEqual(self.count(DailyPlan), 1)
        self.assertEqual(self.count(Proposal), 1)
        self.assertEqual(self.count(WorkflowReceipt), 1)
        self.assertEqual(self.adapt()['payload']['revision'], 2)

    def test_backend_owner_receipt_reuses_exact_request_and_rejects_substitutions(self):
        draft = self.draft()
        context = _issue_owner_context()
        day = date.fromisoformat(DAY)
        revision = draft.json()['revision']
        tag = draft.headers['ETag']
        with Session(self.engine) as db:
            proposal = ProposalService(db).propose_plan(day, revision, context=context, if_match=tag, reason='Review')
        approved = self.decide({'id': str(proposal.id)})
        with Session(self.engine) as db:
            service = ProposalService(db)
            replay = service.propose_plan(day, revision, context=context, if_match=tag, reason='Review')
            self.assertEqual(replay.model_dump(mode='json'), approved)
            with self.assertRaises(HTTPException) as rejection:
                service.propose_adaptation(day, context=context, reason='Review')
            self.assertEqual(rejection.exception.status_code, 409)
        self.assertEqual(self.count(WorkflowReceipt), 1)
        self.assertEqual(self.count(DailyPlan), 1)

    def test_task_approval_keeps_the_exact_phase_two_result_beside_a_plan_proposal(self):
        self.propose(self.draft())
        area = self.call('POST', '/api/categories', expected=201,
                         json={'title': 'Review tasks', 'autonomy_level': 'L1'}).json()
        scoped = issue_scoped_context(origin=Origin.AGENT, actor='task-fixture', allowed_actions=[Action.TASK_CREATE],
                                      allowed_area_ids=[area['id']])
        with Session(self.engine) as db:
            task_submission = ProposalService(db).submit(Action.TASK_CREATE, context=scoped, reason='Create task',
                                                         values={'title': 'Legacy task', 'category_id': area['id']})
        task_proposal = {'id': str(task_submission.proposal_id)}
        approved = self.decide(task_proposal)
        task_id = self.call('GET', '/api/tasks').json()[0]['id']
        self.assertEqual(approved['result'], {'task_id': task_id})
        self.assertEqual((approved['origin'], approved['operation'], approved['area_id']),
                         ('agent', 'task_create', area['id']))
        self.assertEqual(self.decide(task_proposal), approved)
        self.assertCountEqual([row['operation'] for row in self.call('GET', '/api/proposals').json()],
                              ['plan_activate', 'task_create'])
