from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from inspect import signature
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, literal_column, select, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.approvals.service import ProposalService, _proposal_digest, _request_digest
from app.db import models
from app.db.database import Base, make_engine
from app.db.records import InvalidReference
from app.knowledge.service import CoreService, Operation
from app.main import app
from app.policy import Action, Origin, _issue_owner_context, issue_approved_context, issue_scoped_context
from http_helpers import owner_headers


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.schema = "approval_test_" + uuid4().hex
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

    def create(self, kind, **fields):
        response = self.client.post(f"/api/{kind}", json={"title": "Fixture", **fields})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def patch(self, kind, record_id, **fields):
        path = f"/api/{kind}/{record_id}"
        etag = self.client.get(path).headers["ETag"]
        result = self.client.patch(path, json=fields, headers={"If-Match": etag})
        self.assertEqual(result.status_code, 200, result.text)

    def scoped(self, area_id, *, origin=Origin.AGENT, actions=None, actor="backend-fixture", request_id=None):
        return issue_scoped_context(
            origin=origin, actor=actor,
            allowed_actions=tuple(actions) if actions is not None else (
                Action.TASK_CREATE, Action.TASK_UPDATE, Action.TASK_DELETE,
            ),
            allowed_area_ids=[area_id], request_id=request_id,
        )

    def submit(self, context, action=Action.TASK_CREATE, *, target_id=None,
               reason="Review the proposed task change", **values):
        with Session(self.engine) as db:
            return ProposalService(db).submit(
                action, context=context, target_id=target_id, values=values, reason=reason,
            )

    def decision(self, proposal_id, decision="approve"):
        return self.client.post(f"/api/proposals/{proposal_id}/{decision}")

    def proposal(self, proposal_id):
        response = self.client.get(f"/api/proposals/{proposal_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def task(self, task_id):
        response = self.client.get(f"/api/tasks/{task_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_decision_if_match_binds_the_reviewed_proposal_and_replays(self):
        area = self.create("categories", autonomy_level="L1")
        first = self.submit(self.scoped(area), title="First", category_id=area)
        second = self.submit(self.scoped(area), title="Second", category_id=area)
        path = f"/api/proposals/{first.proposal_id}"
        tag = self.client.get(path).headers["ETag"]
        second_tag = self.client.get(f"/api/proposals/{second.proposal_id}").headers["ETag"]
        self.assertRegex(tag, r'^"[0-9a-f]{64}"$')
        for headers in ([("If-Match", bad)] for bad in (second_tag, "*", "W/" + tag, tag + ", " + tag)):
            self.assertEqual(self.client.post(path + "/reject", headers=headers).status_code, 412)
        self.assertEqual(self.client.post(
            path + "/reject", headers=[("If-Match", tag), ("If-Match", tag)],
        ).status_code, 412)
        self.assertEqual(self.proposal(first.proposal_id)["status"], "pending")
        approved = self.client.post(path + "/approve", headers={"If-Match": tag})
        self.assertEqual(approved.status_code, 200, approved.text)
        terminal = self.client.get(path)
        self.assertNotEqual(terminal.headers["ETag"], tag)
        self.assertEqual(terminal.headers["ETag"], self.client.get(path).headers["ETag"])
        self.assertEqual(terminal.json(), approved.json())
        replay = self.client.post(path + "/approve", headers={"If-Match": tag})
        self.assertEqual(replay.json(), approved.json())
        self.assertEqual(self.client.post(path + "/reject", headers={"If-Match": tag}).status_code, 409)
        self.assertEqual(self.count(models.Task), 1)

    def test_naturally_expired_proposal_has_its_own_tag_and_never_executes_old_intent(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit(self.scoped(area), title="Review before expiry", category_id=area)
        path = f"/api/proposals/{pending.proposal_id}"
        fresh = self.client.get(path)
        after_expiry = datetime.fromisoformat(fresh.json()["expires_at"]) + timedelta(seconds=1)
        with patch("app.approvals.service.datetime", wraps=datetime) as clock:
            clock.now.return_value = after_expiry
            expired = self.client.get(path)
            self.assertEqual(expired.json()["status"], "expired")
            self.assertNotEqual(expired.headers["ETag"], fresh.headers["ETag"])
            for tag in (fresh.headers["ETag"], expired.headers["ETag"]):
                result = self.client.post(path + "/approve", headers={"If-Match": tag})
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(result.json(), expired.json())
            self.assertEqual(self.client.get(path).headers["ETag"], expired.headers["ETag"])
        self.assertEqual(self.count(models.Task), 0)
        with Session(self.engine) as db:
            row = db.get(models.Proposal, pending.proposal_id)
            self.assertEqual(row.status, "pending")
            self.assertIsNone(row.decided_at)

    def test_reviewed_proposal_keeps_dependency_conflict_on_approval(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit(self.scoped(area), title="Review", category_id=area)
        path = f"/api/proposals/{pending.proposal_id}"
        tag = self.client.get(path).headers["ETag"]
        self.patch("categories", area, title="Changed dependency")
        conflict = self.client.post(path + "/approve", headers={"If-Match": tag})
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.count(models.Task), 0)

    def test_reviewed_proposal_refuses_substituted_dependency_snapshot(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit(self.scoped(area), title="Review", category_id=area)
        path = f"/api/proposals/{pending.proposal_id}"
        tag = self.client.get(path).headers["ETag"]
        with Session(self.engine) as db, db.begin():
            db.get(models.Proposal, pending.proposal_id).expected_versions = {}
        self.assertEqual(self.client.post(path + "/reject", headers={"If-Match": tag}).status_code, 412)
        self.assertEqual(self.count(models.Task), 0)

    def count(self, model, *filters):
        with Session(self.engine) as db:
            return db.scalar(select(func.count()).select_from(model).where(*filters))

    def test_scoped_agent_and_scheduled_create_resolve_inherited_area(self):
        area = self.create("categories", autonomy_level="L2")
        goal = self.create("goals", category_id=area)
        project = self.create("projects", goal_id=goal)
        for origin, status in ((Origin.AGENT, "inbox"), (Origin.SCHEDULED, "todo")):
            with self.subTest(origin=origin):
                result = self.submit(self.scoped(area, origin=origin), title="Read chapter",
                                     status=status, project_id=project, reason="")
                self.assertEqual(result.status, "applied")
                self.assertIsNone(result.proposal_id)
                task = self.task(result.task_id)
                self.assertEqual((task["status"], task["source"], task["project_id"]),
                                 (status, origin.value, project))
        self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.object_type == "task"), 2)

    def test_denial_creates_neither_task_nor_proposal(self):
        l0 = self.create("categories", autonomy_level="L0", strategic_priority=5)
        l2 = self.create("categories", autonomy_level="L2")
        inactive = self.create("categories", autonomy_level="L2", active=False)
        other = self.create("categories", autonomy_level="L2")
        for context, fields in (
            (self.scoped(l0), {"category_id": l0}),
            (self.scoped(inactive), {"category_id": inactive}),
            (self.scoped(other), {"category_id": l2}),
            (self.scoped(l2, actions=[]), {"category_id": l2}),
            (self.scoped(l2), {}),
            (self.scoped(l2), {"category_id": l2, "status": "in_progress"}),
            (_issue_owner_context(), {"category_id": l2}),
            ({"origin": "agent", "actor": "fixture"}, {"category_id": l2}),
        ):
            with self.subTest(fields=fields, context=context):
                with self.assertRaises(HTTPException) as rejection:
                    self.submit(context, title="Unapproved task", **fields)
                self.assertEqual(rejection.exception.status_code, 403)
        self.assertEqual(self.count(models.Task), 0)
        self.assertEqual(self.client.get("/api/proposals").json(), [])
        self.assertEqual(self.count(models.WorkflowReceipt), 0)

    def test_conflicting_or_missing_references_are_refused(self):
        area = self.create("categories", autonomy_level="L2")
        other = self.create("categories", autonomy_level="L2")
        goal = self.create("goals", category_id=other)
        with self.assertRaises(HTTPException) as rejection:
            self.submit(self.scoped(area), title="Conflicting links", goal_id=goal, category_id=area)
        self.assertEqual(rejection.exception.status_code, 422)
        with self.assertRaises(InvalidReference):
            self.submit(self.scoped(area), title="Missing reference", category_id=area, project_id=10001)
        self.assertEqual(self.count(models.Task), 0)
        self.assertEqual(self.client.get("/api/proposals").json(), [])

    def test_l1_proposal_is_separate_and_reject_replays_without_mutation(self):
        area = self.create("categories", autonomy_level="L1")
        context = self.scoped(area)
        first = self.submit(context, title=" Prepare notes ", category_id=area, reason="Weekly practice")
        self.assertEqual(first.status, "pending")
        self.assertIsNone(first.task_id)
        self.assertEqual(self.count(models.Task), 0)
        saved = self.proposal(first.proposal_id)
        self.assertEqual((saved["status"], saved["operation"], saved["area_id"], saved["target_id"]),
                         ("pending", "task_create", area, None))
        self.assertEqual((saved["payload"]["title"], saved["reason"], saved["origin"]),
                         ("Prepare notes", "Weekly practice", "agent"))
        self.assertEqual(datetime.fromisoformat(saved["expires_at"]) - datetime.fromisoformat(saved["created_at"]),
                         timedelta(minutes=10))
        self.assertEqual(self.client.get("/api/proposals").json(), [saved])
        rejected = self.decision(first.proposal_id, "reject")
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "rejected")
        self.assertIsNotNone(rejected.json()["decided_at"])
        self.assertEqual(self.decision(first.proposal_id, "reject").json(), rejected.json())
        self.assertEqual(self.decision(first.proposal_id).status_code, 409)
        self.assertEqual(self.submit(context, title="Prepare notes", category_id=area,
                                     reason="Weekly practice"), first)
        self.assertEqual(self.count(models.Task), 0)

    def test_owner_application_accepts_no_proposal_id_argument(self):
        # Check the public call boundary without running an unauthorized write.
        with self.assertRaises(TypeError):
            signature(CoreService.apply).bind(None, None, None, proposal_id=uuid4())

    def test_approval_contexts_cannot_apply_outside_owner_decisions(self):
        area = self.create("categories", autonomy_level="L1")
        context = self.scoped(area)
        values = {"title": "Review the material", "category_id": area}
        pending = self.submit(context, **values)

        def verify_denial(proposal_id, title):
            with Session(self.engine) as db:
                core = CoreService(db, models.Task)
                command = core.prepare(Operation.CREATE, values={**values, "title": title})
                policy = core.assess(command, context)
                executor = issue_approved_context(
                    approver=_issue_owner_context(), original=context, proposal_id=proposal_id,
                    action=policy.action, area=policy.area, sensitive=policy.sensitive,
                )
                with self.assertRaises(HTTPException) as rejection:
                    core.apply(command, executor)
                self.assertEqual(rejection.exception.status_code, 403)

        unknown = uuid4()
        verify_denial(unknown, values["title"])
        self.assertEqual(self.decision(unknown).status_code, 404)
        verify_denial(pending.proposal_id, "Substituted task")
        self.assertEqual(self.proposal(pending.proposal_id)["status"], "pending")
        self.assertEqual(self.count(models.Task), 0)

        approved = self.decision(pending.proposal_id)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(self.task(approved.json()["result"]["task_id"])["title"], values["title"])
        verify_denial(pending.proposal_id, "Second task after approval")
        self.assertEqual(self.decision(pending.proposal_id).json(), approved.json())
        self.assertEqual(self.count(models.Task), 1)
        self.assertEqual(self.count(models.WorkflowReceipt), 1)
        self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.object_type == "task"), 1)

    def test_new_proposal_requires_nonblank_reason(self):
        area = self.create("categories", autonomy_level="L1")
        context = self.scoped(area)
        values = {"title": "Review the material", "category_id": area}
        with Session(self.engine) as db:
            service = ProposalService(db)
            for arguments in ({}, {"reason": " \t \n"}):
                with self.subTest(arguments=arguments):
                    with self.assertRaises(HTTPException) as rejection:
                        service.submit(Action.TASK_CREATE, context=context, values=values, **arguments)
                    self.assertEqual(rejection.exception.status_code, 422)
        self.assertEqual(self.count(models.Task), 0)
        self.assertEqual(self.count(models.Proposal), 0)
        self.assertEqual(self.count(models.WorkflowReceipt), 0)
        pending = self.submit(context, **values, reason="   Prepare for next week's review   ")
        self.assertEqual(self.proposal(pending.proposal_id)["reason"], "Prepare for next week's review")

    def test_existing_blank_reason_proposal_can_replay_and_be_approved(self):
        area = self.create("categories", autonomy_level="L1")
        context = self.scoped(area)
        values = {"title": "Review the material", "category_id": area}
        pending = self.submit(context, **values)
        with Session(self.engine) as db, db.begin():
            # Fixture for an intact proposal stored before the reason requirement.
            row = db.get(models.Proposal, pending.proposal_id)
            row.reason = ""
            receipt = db.get(models.WorkflowReceipt, (context.origin.value, context.request_id))
            command = CoreService(db, models.Task).prepare(Operation.CREATE, values=values)
            receipt.digest = _request_digest(context, command, row.payload, row.reason)
            receipt.proposal_digest = _proposal_digest(row)

        self.assertEqual(self.submit(context, **values, reason=""), pending)
        approved = self.decision(pending.proposal_id)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual((approved.json()["status"], approved.json()["reason"]), ("approved", ""))
        self.assertEqual(self.submit(context, **values, reason=""), pending)

    def test_scope_and_schedule_changes_require_owner_approval(self):
        area = self.create("categories", autonomy_level="L2")
        other = self.create("categories", autonomy_level="L2")
        task_id = self.create("tasks", category_id=area)
        for category_id in (other, None):
            with self.subTest(category_id=category_id):
                # Grant both areas so denial comes from reassignment, not a missing grant.
                context = issue_scoped_context(origin=Origin.SCHEDULED, actor="fixture",
                                               allowed_actions=[Action.TASK_UPDATE],
                                               allowed_area_ids=[area, other])
                with self.assertRaises(HTTPException) as rejection:
                    self.submit(context, Action.TASK_UPDATE, target_id=task_id, category_id=category_id)
                self.assertEqual(rejection.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            self.submit(self.scoped(area, actions=[Action.CORE_UPDATE]), Action.CORE_UPDATE,
                        target_id=task_id, title="Not a registered operation")
        timed_create = self.submit(self.scoped(area), title="Timed backlog", category_id=area, due_date="2026-12-30")
        update = self.submit(self.scoped(area), Action.TASK_UPDATE, target_id=task_id,
                             due_at="2026-12-30T16:30:00+07:00")
        deletion = self.submit(self.scoped(area), Action.TASK_DELETE, target_id=task_id)
        self.assertEqual([timed_create.status, update.status, deletion.status], ["pending"] * 3)
        self.assertEqual(self.count(models.Task), 1)
        self.assertIsNone(self.task(task_id)["due_at"])
        applied = self.decision(update.proposal_id)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["result"]["task_id"], task_id)
        self.assertEqual(datetime.fromisoformat(self.task(task_id)["due_at"]).hour, 9)
        self.assertEqual(self.decision(deletion.proposal_id).status_code, 409)
        fresh = self.submit(self.scoped(area), Action.TASK_DELETE, target_id=task_id)
        deleted = self.decision(fresh.proposal_id)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["result"]["task_id"], task_id)
        self.assertEqual(self.decision(fresh.proposal_id).json(), deleted.json())
        self.assertEqual(self.client.get(f"/api/tasks/{task_id}").status_code, 404)

    def test_concurrent_submission_replays_and_conflicting_reuse(self):
        area = self.create("categories", autonomy_level="L2")
        context = self.scoped(area)
        start = Barrier(2)

        def create_task():
            start.wait(timeout=5)
            return self.submit(context, title="Same request", category_id=area)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result(timeout=10) for future in (
                pool.submit(create_task), pool.submit(create_task),
            )]
        self.assertEqual(first, second)
        self.assertEqual(self.count(models.Task), 1)
        with self.assertRaises(HTTPException) as rejection:
            self.submit(context, title="Different request", category_id=area)
        self.assertEqual(rejection.exception.status_code, 409)
        changed_grant = self.scoped(area, actions=[Action.TASK_CREATE], request_id=context.request_id)
        with self.assertRaises(HTTPException) as rejection:
            self.submit(changed_grant, title="Same request", category_id=area)
        self.assertEqual(rejection.exception.status_code, 409)
        self.assertEqual(self.count(models.WorkflowReceipt), 1)

    def test_normalized_scenario_dedup_only_reuses_active_scoped_tasks(self):
        area = self.create("categories", autonomy_level="L2")
        first = self.submit(self.scoped(area), title="Ｐractice   SQL", category_id=area)
        second_context = self.scoped(area)
        second = self.submit(second_context, title="practice sql", category_id=area, description="Duplicate")
        self.assertEqual(second.task_id, first.task_id)
        self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.object_type == "task"), 1)
        owner = self.create("tasks", title="practice sql", category_id=area)
        self.assertNotEqual(owner, first.task_id)
        self.patch("tasks", first.task_id, status="done")
        third = self.submit(self.scoped(area), title="Practice sql", category_id=area)
        self.assertNotIn(third.task_id, {first.task_id, owner})
        self.assertEqual(self.submit(second_context, title="practice sql", category_id=area,
                                     description="Duplicate"), second)
        other = self.create("categories", autonomy_level="L2")
        self.patch("tasks", third.task_id, category_id=other)
        scoped = self.submit(self.scoped(area), title="Practice sql", category_id=area)
        self.assertNotIn(scoped.task_id, {first.task_id, owner, third.task_id})

    def test_concurrent_approval_applies_once_and_saves_result(self):
        area = self.create("categories", autonomy_level="L1")
        result = self.submit(self.scoped(area), title="Single approval", category_id=area)
        start = Barrier(2)

        def decide():
            start.wait(timeout=5)
            return self.decision(result.proposal_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result(timeout=10) for future in (pool.submit(decide), pool.submit(decide))]
        for response in (first, second):
            self.assertEqual(response.status_code, 200, response.text)
        outcome = first.json()
        self.assertEqual(second.json(), outcome)
        self.assertEqual(outcome["status"], "approved")
        self.assertEqual(self.task(outcome["result"]["task_id"])["source"], "approved_proposal")
        self.assertEqual(self.decision(result.proposal_id, "reject").status_code, 409)
        self.assertEqual(self.count(models.Task), 1)
        self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.origin == "approval"), 1)
        self.patch("tasks", outcome["result"]["task_id"], title="Owner edit after approval")
        self.assertEqual(self.decision(result.proposal_id).json(), outcome)

    def test_two_proposals_cannot_create_duplicate_tasks_in_same_scenario(self):
        area = self.create("categories", autonomy_level="L1")
        first = self.submit(self.scoped(area), title="Single approval", category_id=area)
        second = self.submit(self.scoped(area), title="Single  approval", category_id=area)
        self.assertNotEqual(first.proposal_id, second.proposal_id)
        start = Barrier(2)

        def decide(proposal_id):
            start.wait(timeout=5)
            return self.decision(proposal_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [future.result(timeout=10) for future in (
                pool.submit(decide, first.proposal_id), pool.submit(decide, second.proposal_id),
            )]
        success, duplicate = sorted(outcomes, key=lambda response: response.status_code)
        self.assertEqual(success.status_code, 200, success.text)
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        self.assertEqual(duplicate.json()["status"], "conflict")
        self.assertEqual(self.count(models.Task), 1)

    def test_stale_policy_task_and_ancestor_versions_become_terminal_conflicts(self):
        area = self.create("categories", autonomy_level="L1")
        goal = self.create("goals", category_id=area)
        project = self.create("projects", goal_id=goal)
        task_id = self.create("tasks", project_id=project)
        for kind, record_id, new_fields in (
            ("categories", area, {"autonomy_level": "L2"}),
            ("tasks", task_id, {"description": "Owner changed task"}),
            ("projects", project, {"description": "Owner changed project"}),
            ("goals", goal, {"success_criteria": "Owner changed inherited goal"}),
            ("categories", area, {"active": False}),
        ):
            with self.subTest(kind=kind, fields=new_fields):
                pending = self.submit(self.scoped(area), Action.TASK_UPDATE, target_id=task_id, status="done")
                self.patch(kind, record_id, **new_fields)
                original = self.task(task_id)
                conflict = self.decision(pending.proposal_id)
                self.assertEqual(conflict.status_code, 409, conflict.text)
                self.assertEqual(conflict.json()["status"], "conflict")
                self.assertIsNotNone(conflict.json()["decided_at"])
                self.assertEqual(self.decision(pending.proposal_id).json(), conflict.json())
                self.assertEqual(self.task(task_id), original)
        self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.origin == "approval"), 0)

    def test_stale_new_ancestor_is_checked_and_deleted_target_conflicts(self):
        area = self.create("categories", autonomy_level="L1")
        goal = self.create("goals", category_id=area)
        project = self.create("projects", goal_id=goal)
        task_id = self.create("tasks", category_id=area)
        update = self.submit(self.scoped(area), Action.TASK_UPDATE, target_id=task_id, project_id=project)
        self.patch("goals", goal, title="Edited prospective ancestor")
        self.assertEqual(self.decision(update.proposal_id).json()["status"], "conflict")
        self.assertIsNone(self.task(task_id)["project_id"])

        deletion = self.submit(self.scoped(area), Action.TASK_DELETE, target_id=task_id)
        path = f"/api/tasks/{task_id}"
        self.assertEqual(self.client.delete(path, headers={"If-Match": self.client.get(path).headers["ETag"]}).status_code,
                         204)
        self.assertEqual(self.decision(deletion.proposal_id).json()["status"], "conflict")

    def submit_expired(self, area):
        class PastClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) - timedelta(minutes=11)

        with patch("app.approvals.service.datetime", PastClock):
            return self.submit(self.scoped(area), title="Expired task", category_id=area)

    def test_expired_reads_and_decisions_leave_target_unchanged(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit_expired(area)
        self.assertEqual(self.proposal(pending.proposal_id)["status"], "expired")
        with Session(self.engine) as db:
            self.assertEqual(db.get(models.Proposal, pending.proposal_id).status, "pending")
        expired = self.decision(pending.proposal_id)
        self.assertEqual(expired.status_code, 409, expired.text)
        self.assertEqual(expired.json()["status"], "expired")
        self.assertIsNotNone(expired.json()["decided_at"])
        self.assertEqual(self.decision(pending.proposal_id, "reject").json(), expired.json())
        self.assertEqual(self.count(models.Task), 0)

    def test_changed_dependency_snapshot_cannot_authorize_stale_action(self):
        area = self.create("categories", autonomy_level="L1")
        task_id = self.create("tasks", category_id=area)
        pending = self.submit(self.scoped(area), Action.TASK_UPDATE, target_id=task_id, status="done")
        self.patch("tasks", task_id, description="Owner edit after submission")
        with Session(self.engine) as db:
            current_version = db.scalar(select(literal_column("xmin::text")).select_from(models.Task)
                                        .where(models.Task.id == task_id))
            row = db.get(models.Proposal, pending.proposal_id)
            row.expected_versions = {**row.expected_versions, f"tasks/{task_id}": current_version}
            db.commit()

        conflict = self.decision(pending.proposal_id)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.task(task_id)["status"], "todo")

    def test_changed_expiry_cannot_extend_the_approval_window(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit_expired(area)
        with Session(self.engine) as db:
            db.get(models.Proposal, pending.proposal_id).expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
            db.commit()

        conflict = self.decision(pending.proposal_id)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.count(models.Task), 0)

    def test_changed_creation_time_invalidates_the_snapshot(self):
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit(self.scoped(area), title="Created ordering", category_id=area)
        with Session(self.engine) as db:
            db.get(models.Proposal, pending.proposal_id).created_at -= timedelta(minutes=1)
            db.commit()

        conflict = self.decision(pending.proposal_id)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.count(models.Task), 0)

    def test_invalid_or_changed_saved_payload_becomes_conflict(self):
        area = self.create("categories", autonomy_level="L1")
        for revision in ({"source": "owner_direct"}, {"title": "Changed pending task", "category_id": area}):
            with self.subTest(revision=revision):
                pending = self.submit(self.scoped(area), title="Original pending task", category_id=area)
                with Session(self.engine) as db:
                    db.get(models.Proposal, pending.proposal_id).payload = revision
                    db.commit()
                conflict = self.decision(pending.proposal_id)
                self.assertEqual(conflict.status_code, 409, conflict.text)
                self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.count(models.Task), 0)

    def test_unsealed_preview_proposal_fails_closed_but_terminal_replay_survives(self):
        area = self.create("categories", autonomy_level="L1")
        pending_context = self.scoped(area)
        approved_context = self.scoped(area)
        pending = self.submit(pending_context, title="Unsealed pending preview", category_id=area)
        approved = self.submit(approved_context, title="Unsealed approved preview", category_id=area)
        saved = self.decision(approved.proposal_id)
        self.assertEqual(saved.status_code, 200, saved.text)
        with Session(self.engine) as db:
            for context in (pending_context, approved_context):
                receipt = db.get(models.WorkflowReceipt, (context.origin.value, context.request_id))
                receipt.proposal_digest = None
            db.commit()

        conflict = self.decision(pending.proposal_id)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["status"], "conflict")
        self.assertEqual(self.decision(approved.proposal_id).json(), saved.json())
        self.assertEqual(self.count(models.Task), 1)

    def test_unexpected_postgres_failures_roll_back_target_audit_and_decision(self):
        area = self.create("categories", autonomy_level="L1")
        task_id = self.create("tasks", category_id=area)
        pending = self.submit(self.scoped(area), Action.TASK_UPDATE, target_id=task_id, status="done")
        original = self.task(task_id)
        for table, expression in (("tasks", "status <> 'done'"), ("operation_audit", "origin <> 'approval'")):
            with self.subTest(table=table):
                with self.engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "{self.schema}".{table} '
                                      f'ADD CONSTRAINT fixture_failure CHECK ({expression}) NOT VALID'))
                try:
                    self.assertEqual(self.decision(pending.proposal_id).status_code, 500)
                    self.assertEqual(self.task(task_id), original)
                    self.assertEqual(self.proposal(pending.proposal_id)["status"], "pending")
                    self.assertEqual(self.count(models.TaskStatusHistory), 0)
                    self.assertEqual(self.count(models.OperationAudit, models.OperationAudit.origin == "approval"), 0)
                finally:
                    with self.engine.begin() as conn:
                        conn.execute(text(f'ALTER TABLE "{self.schema}".{table} DROP CONSTRAINT fixture_failure'))
        self.assertEqual(self.decision(pending.proposal_id).status_code, 200)
        self.assertEqual(self.task(task_id)["status"], "done")
        self.assertEqual(self.count(models.TaskStatusHistory), 1)

    def test_owner_only_routes_and_no_external_proposal_creation(self):
        proposal_id = uuid4()
        unauthenticated = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(unauthenticated.close)
        for method, path in (("get", "/api/proposals"), ("get", f"/api/proposals/{proposal_id}"),
                             ("post", f"/api/proposals/{proposal_id}/approve"),
                             ("post", f"/api/proposals/{proposal_id}/reject")):
            self.assertEqual(getattr(unauthenticated, method)(path).status_code, 401)
        self.assertEqual(self.client.get("/api/proposals").status_code, 200)
        self.assertEqual(self.client.post("/api/proposals", json={"title": "Unauthorized submit"}).status_code, 405)
        self.assertEqual(self.client.get(f"/api/proposals/{proposal_id}").status_code, 404)
        area = self.create("categories", autonomy_level="L1")
        pending = self.submit(self.scoped(area), title="Owner test", category_id=area)
        action_path = f"/api/proposals/{pending.proposal_id}/approve"
        for field in ("actor", "approval", "principal", "request_id", "source", "origin", "allowed_area_ids"):
            with self.subTest(field=field):
                self.assertEqual(self.client.post(action_path, json={field: "owner"}).status_code, 422)
                with self.assertRaises(ValidationError):
                    self.submit(self.scoped(area), title="Metadata payload", category_id=area, **{field: "owner"})
        self.assertEqual(self.proposal(pending.proposal_id)["status"], "pending")
        self.assertEqual(self.count(models.Task), 0)
