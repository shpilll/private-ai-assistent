from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
import unittest
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import String, bindparam, func, literal_column, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db import models
from app.db.database import Base, make_engine
from app.db.records import Records
from app.knowledge import service
from app.main import app
from app.policy import Action, Origin, Outcome, _issue_owner_context, issue_approved_context, issue_scoped_context
from http_helpers import owner_headers


class CoreCommandTests(unittest.TestCase):
    def setUp(self):
        self.schema = "command_test_" + uuid4().hex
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

    def post(self, kind, **fields):
        response = self.client.post(f"/api/{kind}", json={"title": "Private text", **fields})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def audit(self, kind, object_id):
        model = getattr(models, "OperationAudit", None)
        self.assertIsNotNone(model, "Successful core commands must write an audit row")
        with Session(self.engine) as db:
            return db.scalars(select(model).where(model.object_type == kind, model.object_id == object_id)
                              .order_by(model.id)).all()

    def register_legacy(self, task_id):
        action_id = uuid4()
        with Session(self.engine) as db:
            version = db.scalar(select(literal_column("xmin::text")).select_from(models.Task)
                                .where(models.Task.id == task_id))
            db.add(models.PendingDeletion(id=action_id, task_id=task_id, version=version,
                                          expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
            db.commit()
        return action_id, f"/api/agent/confirmations/{action_id}"

    def reject_audit(self, operation):
        with self.engine.begin() as conn:
            check = text(f'ALTER TABLE "{self.schema}".operation_audit '
                         'ADD CHECK (operation <> :operation) NOT VALID')
            conn.execute(check.bindparams(bindparam("operation", operation, type_=String(), literal_execute=True)))

    def test_context_is_required_and_records_cannot_bypass_core(self):
        task = self.post("tasks")
        task_id = task["id"]
        path = f"/api/tasks/{task_id}"
        with Session(self.engine) as db:
            commands = service.CoreService(db, models.Task)
            tag = service.resource_etag(commands.get(task_id))
            for method, args, kwargs in (
                ("create", ({"title": "Unauthorized"},), {}),
                ("update", (task_id, {"status": "done"}), {}),
                ("delete", (task_id,), {"if_match": tag}),
            ):
                with self.subTest(method=method):
                    with self.assertRaises((TypeError, HTTPException)):
                        getattr(commands, method)(*args, **kwargs)
                    bypass = Records(db, models.Task)
                    with self.assertRaises((TypeError, HTTPException)):
                        getattr(bypass, method)(*args)
                    with self.assertRaises((TypeError, HTTPException)):
                        getattr(Records, method)(commands, *args)
        self.assertEqual(self.client.get(path).json(), task)

    def test_scoped_context_cannot_use_committing_owner_methods(self):
        area = self.post("categories", autonomy_level="L2")
        context = issue_scoped_context(origin=Origin.AGENT, actor="fixture", allowed_actions=[Action.TASK_CREATE],
                                       allowed_area_ids=[area["id"]])
        with Session(self.engine) as db:
            commands = service.CoreService(db, models.Task)
            with self.assertRaises(HTTPException) as failure:
                commands.create({"title": "Unauthorized", "category_id": area["id"]}, context=context)
            self.assertEqual(failure.exception.status_code, 403)
            self.assertEqual(commands.list(0, 10), [])

    def test_owner_l0_commands_audit_success_once_with_minimal_metadata(self):
        area = self.post("categories")
        task = self.post("tasks", category_id=area["id"], description="Sensitive task contents")
        task_id = task["id"]
        path = f"/api/tasks/{task_id}"
        live = self.client.get(path)
        self.assertEqual(task["source"], "owner_direct")
        self.assertEqual(self.client.delete(path).status_code, 428)
        for field in ("actor", "approval", "principal", "request_id", "source", "origin"):
            with self.subTest(field=field):
                self.assertEqual(self.client.patch(path, json={field: "owner"}).status_code, 422)
        revised = self.client.patch(path, json={"status": "done"})
        self.assertEqual(revised.status_code, 200, revised.text)
        self.assertEqual(revised.json()["version"], 2)
        self.assertEqual(self.client.delete(path, headers={"If-Match": live.headers["ETag"]}).status_code, 412)
        fresh = self.client.get(path)
        self.assertEqual(self.client.delete(path, headers={"If-Match": fresh.headers["ETag"]}).status_code, 204)
        events = self.audit("task", task_id)
        self.assertEqual([event.operation for event in events], ["task_create", "task_update", "task_delete"])
        self.assertEqual(len({event.request_id for event in events}), 3)
        for event in events:
            self.assertEqual(set(event.__table__.columns.keys()), {
                "id", "request_id", "origin", "actor_class", "operation", "object_type", "object_id",
                "result", "occurred_at",
            })
            self.assertIsInstance(event.request_id, UUID)
            self.assertEqual((event.origin, event.actor_class, event.result), ("owner_http", "owner", "applied"))
            self.assertIsNotNone(event.occurred_at)

    def test_legacy_rejects_spoofing_and_audits_only_consumed_deletion(self):
        task = self.post("tasks")
        _, cancel_path = self.register_legacy(task["id"])
        pending, decision_path = self.register_legacy(task["id"])
        self.assertEqual(self.client.post(cancel_path, json={"confirm": False}).status_code, 200)
        spoofed = self.client.post(decision_path, json={"confirm": True, "approval": True, "actor": "owner"})
        self.assertEqual(spoofed.status_code, 422, spoofed.text)
        response = self.client.post(decision_path, json={"confirm": True})
        self.assertEqual(response.json(), {"status": "deleted", "task_id": task["id"]})
        self.assertEqual(self.client.post(decision_path, json={"confirm": True}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").status_code, 404)
        with Session(self.engine) as db:
            self.assertIsNone(db.get(models.PendingDeletion, pending))
        rows = self.audit("task", task["id"])
        self.assertEqual([row.operation for row in rows], ["task_create", "task_delete"])

    def test_legacy_waits_on_the_core_lock_before_locking_either_row(self):
        task = self.post("tasks")
        pending, path = self.register_legacy(task["id"])
        with ThreadPoolExecutor(max_workers=1) as pool, Session(self.engine) as holder:
            service.acquire_core_lock(holder)
            decision = pool.submit(self.client.post, path, json={"confirm": True})
            deadline = monotonic() + 5
            waiting = text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
                    AND classid = 1731186511 AND objid = 1 AND NOT granted
                )
            """)
            while not holder.scalar(waiting):
                self.assertFalse(decision.done(), "Legacy decision passed the held core lock")
                if monotonic() >= deadline:
                    self.fail("Legacy decision did not reach the core lock")
                sleep(0.01)
            self.assertIsNotNone(holder.get(models.PendingDeletion, pending, with_for_update={"nowait": True}))
            self.assertIsNotNone(holder.get(models.Task, task["id"], with_for_update={"nowait": True}))
            holder.rollback()
            self.assertEqual(decision.result(timeout=5).status_code, 200)

    def test_failed_audit_rolls_back_task_version_and_history(self):
        task = self.post("tasks")
        self.audit("task", task["id"])
        self.reject_audit("task_update")
        path = f"/api/tasks/{task['id']}"
        before = self.client.get(path)
        self.assertEqual(self.client.patch(path, json={"status": "done"}).status_code, 500)
        after = self.client.get(path)
        self.assertEqual((after.json(), after.headers["ETag"]), (task, before.headers["ETag"]))
        with Session(self.engine) as db:
            history = db.scalar(select(func.count()).select_from(models.TaskStatusHistory)
                                .where(models.TaskStatusHistory.task_id == task["id"]))
            self.assertEqual(history, 0)
        self.assertEqual([row.operation for row in self.audit("task", task["id"])], ["task_create"])

    def test_failed_audit_leaves_legacy_confirmation_and_task_for_retry(self):
        task = self.post("tasks")
        pending, path = self.register_legacy(task["id"])
        self.audit("task", task["id"])
        self.reject_audit("task_delete")
        self.assertEqual(self.client.post(path, json={"confirm": True}).status_code, 500)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").json(), task)
        with Session(self.engine) as db:
            self.assertIsNotNone(db.get(models.PendingDeletion, pending))
        self.assertEqual([row.operation for row in self.audit("task", task["id"])], ["task_create"])

    def test_transactions_share_an_inherited_scope_and_flush_without_committing(self):
        area = self.post("categories", autonomy_level="L2", strategic_priority=1)
        goal = self.post("goals", category_id=area["id"])
        project = self.post("projects", goal_id=goal["id"])
        context = issue_scoped_context(origin=Origin.SCHEDULED, actor="private-scenario-name",
                                       allowed_actions=[Action.TASK_CREATE], allowed_area_ids=[area["id"]])
        operation = getattr(service, "Operation", None)
        self.assertIsNotNone(operation, "The core needs registered operations for internal callers")
        with Session(self.engine) as db:
            commands = service.CoreService(db, models.Task)
            cmd = commands.prepare(operation.CREATE, values={"title": "Backlog", "project_id": project["id"]})
            assessment = commands.assess(cmd, context)
            self.assertEqual((assessment.action, assessment.outcome), (Action.TASK_CREATE, Outcome.ALLOW))
            self.assertEqual(assessment.area.id, area["id"])
            saved = commands.apply(cmd, context)
            saved_id = saved.id
            self.assertEqual((saved.status, saved.source), ("todo", "scheduled"))
            with Session(self.engine) as other:
                self.assertIsNone(other.get(models.Task, saved_id))
            db.commit()
        rows = self.audit("task", saved_id)
        self.assertEqual([(row.request_id, row.origin, row.actor_class) for row in rows],
                         [(context.request_id, "scheduled", "scheduled")])

    def test_scoped_create_cannot_use_an_old_orm_copy_of_area_policy(self):
        area = self.post("categories", autonomy_level="L2")
        context = issue_scoped_context(origin=Origin.AGENT, actor="fixture", allowed_actions=[Action.TASK_CREATE],
                                       allowed_area_ids=[area["id"]])
        path = f"/api/categories/{area['id']}"
        with Session(self.engine) as db:
            cached = db.get(models.Category, area["id"])
            tag = self.client.get(path).headers["ETag"]
            response = self.client.patch(path, json={"active": False}, headers={"If-Match": tag})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(cached.active)
            commands = service.CoreService(db, models.Task)
            cmd = commands.prepare(service.Operation.CREATE, values={"title": "Blocked", "category_id": area["id"]})
            with self.assertRaises(HTTPException) as failure:
                commands.apply(cmd, context)
            self.assertEqual(failure.exception.status_code, 403)
            self.assertEqual(commands.list(0, 10), [])

    def test_scoped_creation_with_deadline_requires_approval(self):
        area = self.post("categories", autonomy_level="L2")
        context = issue_scoped_context(origin=Origin.AGENT, actor="fixture", allowed_actions=[Action.TASK_CREATE],
                                       allowed_area_ids=[area["id"]])
        operation = getattr(service, "Operation", None)
        self.assertIsNotNone(operation, "The core needs registered operations for internal callers")
        with Session(self.engine) as db:
            commands = service.CoreService(db, models.Task)
            cmd = commands.prepare(operation.CREATE, values={"title": "Timed", "category_id": area["id"],
                                                              "due_date": "2027-01-02"})
            assessment = commands.assess(cmd, context)
            self.assertTrue(assessment.sensitive)
            self.assertEqual(assessment.outcome, Outcome.REQUIRE_APPROVAL)
            with self.assertRaises(HTTPException) as failure:
                commands.apply(cmd, context)
            self.assertEqual(failure.exception.status_code, 403)
            self.assertEqual(commands.list(0, 10), [])
            proposal_id = uuid4()
            approved = issue_approved_context(approver=_issue_owner_context(), original=context,
                                               proposal_id=proposal_id, action=assessment.action,
                                               area=assessment.area, sensitive=assessment.sensitive)
            for incorrect_id in (None, uuid4()):
                with self.assertRaises(HTTPException) as blocked:
                    commands.apply(cmd, approved, proposal_id=incorrect_id)
                self.assertEqual(blocked.exception.status_code, 403)
            result = commands.apply(cmd, approved, proposal_id=proposal_id)
            self.assertEqual(result.source, "approved_proposal")

    def test_approved_scoped_context_cannot_move_task_to_another_granted_area(self):
        first = self.post("categories", autonomy_level="L2")
        second = self.post("categories", autonomy_level="L2")
        task = self.post("tasks", category_id=first["id"])
        context = issue_scoped_context(origin=Origin.AGENT, actor="fixture", allowed_actions=[Action.TASK_UPDATE],
                                       allowed_area_ids=[first["id"], second["id"]])
        operation = getattr(service, "Operation", None)
        self.assertIsNotNone(operation, "The core needs registered operations for internal callers")
        with Session(self.engine) as db:
            commands = service.CoreService(db, models.Task)
            cmd = commands.prepare(operation.UPDATE, record_id=task["id"],
                                   values={"category_id": second["id"]})
            assessment = commands.assess(cmd, context)
            self.assertEqual(assessment.outcome, Outcome.DENY)
            allowed = commands.prepare(operation.UPDATE, record_id=task["id"], values={"title": "Same scope"})
            allowed_assessment = commands.assess(allowed, context)
            proposal_id = uuid4()
            approved = issue_approved_context(approver=_issue_owner_context(), original=context, proposal_id=proposal_id,
                                               action=allowed_assessment.action, area=allowed_assessment.area,
                                               sensitive=allowed_assessment.sensitive)
            with self.assertRaises(HTTPException) as failure:
                commands.apply(cmd, approved, proposal_id=proposal_id)
            self.assertEqual(failure.exception.status_code, 403)
            self.assertEqual(commands.get(task["id"]).category_id, first["id"])


class MigratedAuditTests(unittest.TestCase):
    def test_migrated_audit_rejects_rewrites(self):
        engine = make_engine()
        self.addCleanup(engine.dispose)
        with Session(engine) as db:
            self.assertIsNotNone(db.scalar(text("SELECT to_regclass('operation_audit')")),
                                 "Migration must install the append-only audit table")
            for sql in ("UPDATE operation_audit SET result = 'applied' WHERE FALSE",
                        "DELETE FROM operation_audit WHERE FALSE", "TRUNCATE operation_audit"):
                with self.subTest(sql=sql):
                    with self.assertRaises(IntegrityError):
                        db.execute(text(sql))
                    db.rollback()


if __name__ == "__main__":
    unittest.main()
