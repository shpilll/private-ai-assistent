from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from time import monotonic, sleep
import unittest
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.agent.tools import registry
from app.approvals.schemas import Decision
from app.approvals.service import ProposalService
from app.db.database import Base, make_engine
from app.db.models import Goal, OperationAudit, Project, Task, TaskStatusHistory
from app.knowledge.service import CoreService, Operation, acquire_core_lock, resource_etag
from app.planning.models import DailyPlan
from app.planning.service import PlanService
from app.policy import Action, Origin, _issue_owner_context, issue_approved_context, issue_scoped_context
from app.scheduling.models import Availability, Event
from app.scheduling.service import ScheduleService


DAY = '2037-01-03'
CREATE = {'operation': 'create_task', 'data': {'title': '  Private fixture task  '}}
EVENT = {'operation': 'create_event', 'data': {
    'title': 'Private fixture event', 'start_at': f'{DAY}T10:00:00Z', 'end_at': f'{DAY}T11:00:00Z',
}}
FREE = {'operation': 'set_availability', 'data': {'entries': [{'local_date': DAY, 'state': 'free'}]}}
PLAN = {'operation': 'generate_daily_plan', 'local_date': DAY}
TAG = '"' + '0' * 64 + '"'
CORE_WAITERS = text("""
    SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'
    AND classid = 1731186511 AND objid = 1 AND NOT granted
""")


def command_request(*actions, request_id=None, **extra):
    from app.agent import commands

    return commands.CommandRequest.model_validate({
        'request_id': str(request_id or uuid4()), 'actions': actions, **extra,
    })


class CommandSchemaTests(unittest.TestCase):
    def test_json_round_trip_preserves_patch_presence_and_order(self):
        from app.agent.commands import CommandRequest

        request = command_request(CREATE, {
            'operation': 'update_task', 'target_id': 1, 'if_match': TAG,
            'data': {'due_at': f'{DAY}T11:00:00+01:00', 'goal_id': None},
        })
        encoded = request.model_dump(mode='json', warnings='error')
        self.assertEqual(encoded['actions'][1]['data'], {'due_at': f'{DAY}T10:00:00Z', 'goal_id': None})
        self.assertEqual(CommandRequest.model_validate_json(request.model_dump_json()), request)

    def test_rejects_unregistered_fields_actions_and_spellings(self):
        action = {'operation': 'update_task', 'target_id': 1, 'if_match': TAG, 'data': {'title': 'ok'}}
        for request in (
            {'actions': ()}, {'actions': (CREATE,) * 9}, {'request_id': 'invalid', 'actions': (CREATE,)},
            {'context': 'owner', 'actions': (CREATE,)},
            {'actions': ({**CREATE, 'origin': 'owner_http'},)},
            {'actions': ({**CREATE, 'data': {'title': 'x', 'source': 'owner_direct'}},)},
            {'actions': ({**action, 'target_id': True},)}, {'actions': ({**action, 'target_id': '1'},)},
            {'actions': ({**action, 'data': {'project_id': '2'}},)},
            {'actions': ({**action, 'data': {'due_date': '2037-01-03T00:00:00Z'}},)},
            {'actions': ({**action, 'data': {'due_at': f'{DAY}T10:00:00'}},)},
            {'actions': ({**action, 'data': {'title': 'x', 'id': 42}},)},
            {'actions': ({**action, 'if_match': 'W/' + TAG},)},
            {'actions': ({**action, 'if_match': '*'},)},
            {'actions': ({**action, 'if_match': TAG + ', ' + TAG},)},
            {'actions': ({k: v for k, v in action.items() if k != 'if_match'},)},
            {'actions': ({'operation': 'update_goal', 'target_id': 1, 'if_match': TAG, 'data': {}},)},
            {'actions': ({'operation': 'delete_task', 'target_id': 1, 'if_match': TAG},)},
            {'actions': ({'operation': 'propose_plan_revision', 'target_id': 1, 'if_match': TAG},)},
        ):
            with self.subTest(request=request), self.assertRaises(ValidationError):
                command_request(
                    *request['actions'], **{k: v for k, v in request.items() if k != 'actions'},
                )
        from app.agent.commands import CommandRequest

        with self.assertRaises(ValidationError):
            CommandRequest.model_validate({'actions': [CREATE]})

    def test_no_mutating_actions_in_model_registry(self):
        from app.agent.actions import DIRECT_ACTIONS, OWNER_PROPOSAL_ACTIONS
        from app.agent.commands import CommandRequest

        discriminator = CommandRequest.model_json_schema()['properties']['actions']['items']['discriminator']
        actions = DIRECT_ACTIONS.keys() | OWNER_PROPOSAL_ACTIONS.keys() | {'propose_plan_revision'}
        self.assertEqual(set(discriminator['mapping']), actions)
        self.assertTrue(actions.isdisjoint(registry(None, None)))

    def test_request_data_is_frozen(self):
        action, patch, availability = command_request(
            CREATE, {'operation': 'update_task', 'target_id': 1, 'if_match': TAG, 'data': {'title': 'ok'}}, FREE,
        ).actions
        with self.assertRaises(ValidationError):
            action.data.title = 'changed'
        with self.assertRaises(TypeError):
            patch.data['title'] = 'changed'
        with self.assertRaises(ValidationError):
            availability.data.entries[0].state = 'busy'


class CommandServiceTests(unittest.TestCase):
    def setUp(self):
        self.schema = 'agent_command_' + uuid4().hex
        self.engine = make_engine().execution_options(schema_translate_map={None: self.schema})
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as conn:
            conn.execute(CreateSchema(self.schema))
            Base.metadata.create_all(conn)
        self.addCleanup(self.drop_schema)
        self.owner = _issue_owner_context()

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def execute(self, *actions, context=None, request_id=None):
        return self.execute_request(command_request(*actions, request_id=request_id), context or self.owner)

    def execute_request(self, request, context):
        from app.agent.commands import CommandService

        with Session(self.engine) as db:
            return CommandService(db).execute(request, context=context)

    def configure_schedule(self):
        with Session(self.engine) as db:
            schedule = ScheduleService(db)
            _, tag = schedule.get_settings(context=self.owner)
            schedule.update_settings({'timezone': 'UTC'}, if_match=tag, context=self.owner)

    def expect_failure(self, status_code, *actions, **options):
        with self.assertRaises(HTTPException) as raised:
            self.execute(*actions, **options)
        self.assertEqual(raised.exception.status_code, status_code)
        return raised.exception

    def await_core_waiters(self, holder, *commands):
        deadline = monotonic() + 5
        while holder.scalar(CORE_WAITERS) < len(commands):
            self.assertFalse(any(command.done() for command in commands), 'Command passed the held core lock')
            if monotonic() >= deadline:
                self.fail('Commands did not wait for the core lock')
            sleep(0.01)

    def test_batches_share_committed_effects_and_receipt_contains_only_metadata(self):
        from app.agent.models import AgentCommandReceipt

        self.configure_schedule()
        request = command_request(
            CREATE, {'operation': 'create_goal', 'data': {'title': 'Private fixture goal'}},
            {'operation': 'create_project', 'data': {'title': 'Private fixture project'}}, EVENT, FREE, PLAN,
        )
        receipt = self.execute_request(request, self.owner)
        self.assertEqual(receipt.request_id, request.request_id)
        self.assertEqual([(i.operation, i.object_type) for i in receipt.results], [
            ('create_task', 'task'), ('create_goal', 'goal'), ('create_project', 'project'),
            ('create_event', 'event'), ('set_availability', 'availability'), ('generate_daily_plan', 'daily_plan'),
        ])
        task, goal, project, event, free, plan = [i.objects[0].object_id for i in receipt.results]
        with Session(self.engine) as db:
            self.assertEqual((db.get(Task, task).title, db.get(Task, task).source),
                             ('Private fixture task', 'owner_direct'))
            self.assertEqual(db.get(Goal, goal).title, 'Private fixture goal')
            self.assertEqual(db.get(Project, project).title, 'Private fixture project')
            self.assertEqual(db.get(Event, event).source, 'owner_direct')
            self.assertEqual(db.get(Availability, free).local_date, date.fromisoformat(DAY))
            draft = db.get(DailyPlan, plan)
            self.assertEqual((draft.status, draft.revision), ('draft', receipt.results[-1].objects[0].revision))
            dependencies = draft.captured_context['dependencies']
            self.assertEqual(dependencies['events'], {str(event): 1})
            self.assertEqual(dependencies['availability'], {str(free): 1})
            self.assertIn(str(task), dependencies['tasks'])
            stored = db.get(AgentCommandReceipt, request.request_id)
            self.assertEqual(stored.result, receipt.model_dump(mode='json', exclude_none=True)['results'])
            self.assertNotIn('Private fixture', str(stored.result))
            audits = db.scalars(select(OperationAudit).order_by(OperationAudit.id)).all()
            self.assertEqual([(i.object_type, i.object_id) for i in audits],
                             [(i.object_type, i.objects[0].object_id) for i in receipt.results])
            self.assertEqual({(i.origin, i.actor_class, i.result, i.request_id) for i in audits},
                             {('owner_http', 'owner', 'applied', self.owner.request_id)})

    def test_updates_check_exact_target_and_current_etag_under_lock(self):
        self.configure_schedule()
        project = {'operation': 'create_project', 'data': {'title': 'project'}}
        receipt = self.execute(CREATE, project, EVENT, FREE, PLAN, CREATE)
        task, project_id, event_id, free, plan, planned_task = [i.objects[0].object_id for i in receipt.results]
        with Session(self.engine) as db:
            plan_view, plan_tag = PlanService(db).get_revision(date.fromisoformat(DAY), 1, context=self.owner)
            updates = [
                ('update_task', Task, task, {'data': {'priority': 'high'}}),
                ('complete_task', Task, task, {}),
                ('update_project', Project, project_id, {'data': {'title': 'renamed'}}),
                ('update_event', Event, event_id, {'data': {'status': 'cancelled'}}),
                ('update_availability', Availability, free, {'data': {'state': 'busy'}}),
                ('update_draft_plan', DailyPlan, plan, {'data': {'items': [{'task_id': planned_task}]},
                                                        'local_date': DAY, 'revision': plan_view.revision}),
            ]
            actions = [{
                'operation': operation, 'target_id': object_id,
                'if_match': plan_tag if model is DailyPlan else resource_etag(db.get(model, object_id)), **data,
            } for operation, model, object_id, data in updates]
        for action in actions:
            with self.subTest(action=action['operation']):
                self.expect_failure(404, {**action, 'target_id': 2147483647})
                self.expect_failure(412, {**action, 'if_match': TAG})
        self.execute(actions[0])
        self.expect_failure(412, actions[1])
        with Session(self.engine) as db:
            complete = {**actions[1], 'if_match': resource_etag(db.get(Task, task))}
        # A draft tag also covers its displayed task statuses. Completing a
        # listed task makes that tag stale in the same transaction.
        self.expect_failure(412, complete, *actions[2:])
        self.execute(complete)
        with Session(self.engine) as db:
            _, fresh_draft_tag = PlanService(db).get_revision(date.fromisoformat(DAY), 1, context=self.owner)
        self.execute(*actions[2:-1], {**actions[-1], 'if_match': fresh_draft_tag})
        with Session(self.engine) as db:
            self.assertEqual((db.get(Task, task).status, db.get(Task, task).version), ('done', 3))
            self.assertIsNotNone(db.get(Task, task).completed_at)
            self.assertEqual(db.scalar(select(TaskStatusHistory.to_status)), 'done')
            self.assertEqual(db.get(Project, project_id).title, 'renamed')
            self.assertEqual(db.get(Event, event_id).status, 'cancelled')
            self.assertEqual(db.get(Availability, free).state, 'busy')
            self.assertEqual(db.get(DailyPlan, plan).content['items'][0]['task_id'], planned_task)

    def test_draft_replacement_rejects_mismatched_address_and_changed_active_baseline(self):
        self.configure_schedule()
        draft = self.execute(PLAN, PLAN)
        first, second = [result.objects[0].object_id for result in draft.results]
        with Session(self.engine) as db:
            plans = PlanService(db)
            _, tag = plans.get_revision(date.fromisoformat(DAY), 1, context=self.owner)
            _, second_tag = plans.get_revision(date.fromisoformat(DAY), 2, context=self.owner)
        replacement = {
            'operation': 'update_draft_plan', 'target_id': first, 'if_match': tag,
            'local_date': DAY, 'revision': 1, 'data': {'items': []},
        }
        self.expect_failure(404, {**replacement, 'target_id': second})
        with Session(self.engine) as db:
            proposals = ProposalService(db)
            proposal = proposals.propose_plan(date.fromisoformat(DAY), 2, if_match=second_tag,
                                              context=self.owner, reason='Fixture review')
            self.assertEqual(proposals.decide(proposal.id, Decision.APPROVE, context=self.owner).status, 'approved')
        error = self.expect_failure(409, replacement)
        self.assertEqual(error.detail['code'], 'active_plan_changed')
        with Session(self.engine) as db:
            self.assertEqual(db.get(DailyPlan, first).version, 1)

    def test_update_reads_etag_after_waiting_for_a_direct_owner_edit(self):
        created = self.execute(CREATE)
        task = created.results[0].objects[0].object_id
        with ThreadPoolExecutor(max_workers=1) as pool, Session(self.engine) as writer:
            acquire_core_lock(writer)
            core = CoreService(writer, Task)
            tag = resource_etag(core.get(task))
            action = {'operation': 'complete_task', 'target_id': task, 'if_match': tag}
            competing = pool.submit(self.execute, action)
            self.await_core_waiters(writer, competing)
            core.apply(core.prepare(Operation.UPDATE, record_id=task, values={'status': 'in_progress'}), self.owner)
            writer.commit()
            with self.assertRaises(HTTPException) as raised:
                competing.result(timeout=5)
        self.assertEqual(raised.exception.status_code, 412)
        with Session(self.engine) as db:
            self.assertEqual(db.get(Task, task).status, 'in_progress')

    def test_replay_preserves_committed_result_across_sessions_and_later_edit(self):
        request = command_request(CREATE)
        first = self.execute_request(request, self.owner)
        task = first.results[0].objects[0].object_id
        with Session(self.engine) as db:
            CoreService(db, Task).update(task, {'status': 'done'}, context=self.owner)
        equivalent = {'data': {'status': 'todo', 'title': 'Private fixture task'}, 'operation': 'create_task'}
        replay = self.execute(equivalent, request_id=request.request_id, context=_issue_owner_context())
        self.assertEqual(replay, first)
        self.assertEqual(replay.results[0].objects[0].version, 1)
        self.expect_failure(409, {**CREATE, 'data': {'title': 'Changed'}}, request_id=request.request_id)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count(Task.id))), 1)
            self.assertEqual(db.get(Task, task).version, 2)
            self.assertEqual(db.scalar(select(func.count(OperationAudit.id))), 2)

    def test_digest_normalizes_aware_instants_and_preserves_order(self):
        request_id = uuid4()
        first = self.execute(EVENT, CREATE, request_id=request_id)
        same_instant = {**EVENT, 'data': {**EVENT['data'], 'start_at': f'{DAY}T17:00:00+07:00'}}
        self.assertEqual(self.execute(same_instant, CREATE, request_id=request_id), first)
        self.expect_failure(409, CREATE, EVENT, request_id=request_id)

    def test_origins_cannot_execute_or_replay_owner_commands(self):
        request = command_request(CREATE)
        first = self.execute_request(request, self.owner)
        origins = [issue_scoped_context(origin=origin, actor='fixture', allowed_actions=[Action.TASK_CREATE],
                                        allowed_area_ids=[1]) for origin in (Origin.AGENT, Origin.SCHEDULED)]
        origins.append(issue_approved_context(approver=self.owner, original=self.owner, proposal_id=uuid4(),
                                              action=Action.TASK_CREATE, area=None))
        for context in origins + [{'origin': 'owner_http'}]:
            with self.subTest(context=context):
                with self.assertRaises(HTTPException) as raised:
                    self.execute_request(request, context)
                self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(self.execute_request(request, self.owner), first)

    def test_same_uuid_race_returns_one_result_or_one_conflict(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                barrier = Barrier(2, timeout=5)

                def concurrent(request):
                    barrier.wait()
                    try:
                        return self.execute_request(request, _issue_owner_context())
                    except HTTPException as error:
                        return error.status_code

                first = command_request(CREATE)
                latter = command_request({'operation': 'create_task', 'data': {'title': 'Other'}},
                                         request_id=first.request_id) if changed else first
                with ThreadPoolExecutor(max_workers=2) as pool, Session(self.engine) as holder:
                    acquire_core_lock(holder)
                    a = pool.submit(concurrent, first)
                    b = pool.submit(concurrent, latter)
                    self.await_core_waiters(holder, a, b)
                    holder.rollback()
                    results = [a.result(timeout=10), b.result(timeout=10)]
                if changed:
                    self.assertEqual(results.count(409), 1)
                else:
                    self.assertEqual(results[0], results[1])
                    self.assertEqual(results[0].request_id, first.request_id)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count(Task.id))), 2)
            self.assertEqual(db.scalar(select(func.count(OperationAudit.id))), 2)

    def test_failed_later_step_undoes_schedule_and_core_effects_and_allows_retry(self):
        self.configure_schedule()
        request_id = uuid4()
        busy = {**FREE, 'data': {'entries': [{'local_date': DAY, 'state': 'busy'}]}}
        self.expect_failure(409, EVENT, CREATE, FREE, busy, request_id=request_id)
        self.assert_empty_transaction(request_id)
        result = self.execute(EVENT, CREATE, FREE, PLAN, request_id=request_id)
        self.assertEqual(len(result.results), 4)

    def test_failed_receipt_insert_undoes_all_effects_without_exposing_sql_values(self):
        self.configure_schedule()
        request_id = uuid4()
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f'ALTER TABLE "{self.schema}".agent_command_receipts '
                                 'ADD CONSTRAINT fixture_injected_failure CHECK (false) NOT VALID')
        error = self.expect_failure(500, EVENT, CREATE, FREE, PLAN, request_id=request_id)
        self.assertNotIn('Private fixture', str(error))
        self.assert_empty_transaction(request_id)

    def assert_empty_transaction(self, request_id):
        from app.agent.models import AgentCommandReceipt

        with Session(self.engine) as db:
            self.assertIsNone(db.get(AgentCommandReceipt, request_id))
            for model in (Task, Event, Availability, DailyPlan, OperationAudit):
                self.assertEqual(db.scalar(select(func.count(model.id))), 0, model.__name__)
