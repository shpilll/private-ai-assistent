"""Exercise Alembic against uniquely named disposable PostgreSQL databases."""
from datetime import date
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.approvals.schemas import Decision
from app.approvals.service import ProposalService
from app.db.database import database_url
from app.policy import Action, Origin, _issue_owner_context, issue_scoped_context


SEEDS = {
    "Поиск работы": (5, "L2"), "Python Core": (4, "L2"),
    "AI Engineering": (4, "L2"), "Университет": (5, "L1"),
    "Магистратура": (2, "L1"), "Собственные проекты": (3, "L1"),
    "Личная жизнь": (2, "L0"),
}


class MigrationTests(unittest.TestCase):
    def setUp(self):
        name = "lifeos_fixture_" + uuid4().hex
        url = database_url()
        admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        self.addCleanup(admin.dispose)
        with admin.connect() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE {name}")
        def remove_fixture():
            with admin.connect() as conn:
                conn.exec_driver_sql(f"DROP DATABASE {name}")
        self.addCleanup(remove_fixture)
        self.engine = create_engine(url.set(database=name))
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.dict(os.environ, POSTGRES_DB=name))
        self.config = Config("alembic.ini")

    def test_fresh_seed_constraints_and_repeat_upgrade(self):
        command.upgrade(self.config, "head")
        with self.engine.begin() as conn:
            rows = conn.execute(text("SELECT title, strategic_priority, autonomy_level, active FROM categories"))
            self.assertEqual({title: (priority, level, active) for title, priority, level, active in rows},
                             {title: (*policy, True) for title, policy in SEEDS.items()})
            conn.exec_driver_sql("UPDATE categories SET title='renamed', active=false WHERE title='Python Core'")
            conn.exec_driver_sql("INSERT INTO tasks(title) VALUES ('direct')")
            self.assertEqual(conn.exec_driver_sql(
                "SELECT source, version, created_at IS NOT NULL, updated_at IS NOT NULL FROM tasks"
            ).one(), ("owner_direct", 1, True, True))
        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM categories").scalar(), 7)
            self.assertFalse(conn.exec_driver_sql("SELECT active FROM categories WHERE title='renamed'").scalar_one())
        for sql in ("UPDATE categories SET strategic_priority=6", "UPDATE categories SET autonomy_level='L3'",
                    "UPDATE tasks SET status='later'", "UPDATE tasks SET priority='medium'",
                    "UPDATE tasks SET estimated_minutes=0", "UPDATE tasks SET version=0",
                    "INSERT INTO projects(title,status) VALUES ('p','invalid')",
                    "INSERT INTO goals(title,status) VALUES ('g','invalid')"):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError), self.engine.begin() as conn:
                conn.exec_driver_sql(sql)
        with self.assertRaisesRegex(RuntimeError, "restore"):
            command.downgrade(self.config, "0005_chat")

    def test_fresh_phase2_constraints(self):
        command.upgrade(self.config, "head")
        request_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO operation_audit(request_id, origin, actor_class, operation, object_type, object_id, result)
                VALUES (:request, 'agent', 'agent', 'task_create', 'task', 1, 'applied')
            """), {"request": request_id})
            conn.execute(text("""
                INSERT INTO workflow_receipts(origin, request_id, digest, task_id)
                VALUES ('agent', :request, repeat('a', 64), 1)
            """), {"request": request_id})
        invalid_writes = (
            ("task_source", "INSERT INTO tasks(title, source) VALUES ('invalid', 'model')"),
            ("receipt_proposal_digest", "UPDATE workflow_receipts SET proposal_digest=repeat('a', 64)"),
            ("audit_append_only", "DELETE FROM operation_audit"),
        )
        for constraint, sql in invalid_writes:
            with self.subTest(constraint=constraint):
                with self.assertRaises(IntegrityError) as raised, self.engine.begin() as conn:
                    conn.exec_driver_sql(sql)
                if constraint == "audit_append_only":
                    self.assertIn("Operation audit is append-only", str(raised.exception))
                else:
                    self.assertEqual(raised.exception.orig.diag.constraint_name, constraint)

    def test_explicit_memory_migration_preserves_notes_documents_chunks_and_receipts(self):
        command.upgrade(self.config, "0013_agent_commands")
        with self.engine.begin() as conn:
            conn.exec_driver_sql("""
                INSERT INTO notes(title, body, revision, index_state, profile)
                VALUES ('Historical note', 'Original note', 3, 'ready', 'fixture-profile');
                INSERT INTO documents(title, body, revision, index_state, profile)
                VALUES ('Historical document', 'Original document', 2, 'ready', 'fixture-profile');
                INSERT INTO chunks(note_id, document_id, start, text, embedding) VALUES
                    (1, NULL, 0, 'Original note', array_fill(0.25::real, ARRAY[1536])::vector),
                    (NULL, 1, 0, 'Original document', array_fill(-0.25::real, ARRAY[1536])::vector);
                INSERT INTO agent_command_receipts(request_id, digest, result)
                VALUES (gen_random_uuid(), repeat('a', 64), '[{"operation":"save-old"}]')
            """)
            tables = ("notes", "documents", "chunks", "agent_command_receipts")
            before = {table: conn.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t").scalars().all()
                      for table in tables}
        command.upgrade(self.config, "head")
        self.assertIn("explicit_memory", inspect(self.engine).get_table_names())
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM explicit_memory").scalar_one(), 0)
            for table, rows in before.items():
                with self.subTest(table=table):
                    record = "to_jsonb(t) - 'version' - 'updated_at'" if table == "notes" else "to_jsonb(t)"
                    self.assertCountEqual(conn.exec_driver_sql(f"SELECT {record} FROM {table} t").scalars(), rows)
            self.assertEqual(conn.exec_driver_sql("SELECT version, updated_at FROM notes").one(), (1, None))
        with self.assertRaisesRegex(RuntimeError, "restore a verified pre-upgrade backup"):
            command.downgrade(self.config, "0013_agent_commands")

        from app.agent.commands import CommandRequest, CommandService
        from app.memory.service import MemoryService

        owner = _issue_owner_context()
        request = CommandRequest.model_validate({
            "request_id": uuid4(), "actions": [
                {"operation": "save_memory", "data": {"kind": "note", "title": "New note", "body": "New body"}},
            ],
        })
        with Session(self.engine) as session:
            receipt = CommandService(session).execute(request, context=owner)
            identifier = receipt.results[0].objects[0].object_id
            saved, _ = MemoryService(session).get(identifier, context=owner)
            self.assertEqual((saved.note_id, saved.body, saved.version), (2, "New body", 1))
        with self.engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM notes WHERE id = 2")
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM explicit_memory").scalar_one(), 0)
            self.assertEqual(conn.exec_driver_sql("SELECT body FROM notes").scalar_one(), "Original note")
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM chunks").scalar_one(), 2)


    def test_owner_command_migration_preserves_existing_records_and_applies_real_commands(self):
        command.upgrade(self.config, "0012_plan_proposals")
        with self.engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO tasks(title) VALUES ('Existing task')")
            conn.exec_driver_sql("""
                INSERT INTO workflow_receipts(origin, request_id, digest, task_id)
                VALUES ('agent', gen_random_uuid(), repeat('a', 64), 1)
            """)
            before = conn.exec_driver_sql("SELECT * FROM workflow_receipts").all()
        self.assertFalse(inspect(self.engine).has_table("agent_command_receipts"))
        command.upgrade(self.config, "0013_agent_commands")
        self.assertTrue(inspect(self.engine).has_table("agent_command_receipts"))
        from app.agent.commands import CommandRequest, CommandService

        request = CommandRequest.model_validate({
            "request_id": str(uuid4()), "actions": [{"operation": "create_task", "data": {"title": "New task"}}],
        })
        with Session(self.engine) as session:
            receipt = CommandService(session).execute(request, context=_issue_owner_context())
        with self.assertRaisesRegex(RuntimeError, "restore a verified pre-upgrade backup"):
            command.downgrade(self.config, "0012_plan_proposals")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                             "0013_agent_commands")
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM workflow_receipts").all(), before)
            self.assertEqual(conn.exec_driver_sql("SELECT title FROM tasks ORDER BY id").scalars().all(),
                             ["Existing task", "New task"])
            self.assertEqual(conn.exec_driver_sql("SELECT request_id FROM agent_command_receipts").scalar_one(),
                             receipt.request_id)

    def test_phase3_upgrade_preserves_original_plan_seal_and_replays(self):
        command.upgrade(self.config, "0012_plan_proposals")
        # Proposal and receipt captured from the running 0012 image after an approval.
        proposal_id = UUID("2a13378f-1168-4598-8530-d8939030a2ee")
        request_id = UUID("0e242853-0454-4a4a-b1ef-d368b7803c65")
        etag = '"b53814b9a4bd825515483a709cc64dc2915ae9de2cc083291b61063820474a1c"'
        reason = "Synthetic historical Phase 3 approval"
        digest = "62ca3f585674d7cf0a88ff92c1a34903f9b1aea8895dfe146878eb7495259039"
        seal = "daa77d7ae359e3ff97de0f87a4f6f410a9188dfa2315cf5dd83df29a6fdb498b"
        with self.engine.begin() as conn:
            conn.exec_driver_sql("""
                UPDATE categories SET autonomy_level = 'L0', strategic_priority = 1, active = false WHERE id = 2;
                INSERT INTO daily_plans (local_date, timezone, revision, status, captured_context, content, approved_at)
                VALUES ('2035-02-13', 'UTC', 1, 'active', '{"mode":"automatic"}',
                        '{"items":[{"task_id":1,"title":"Saved task"}]}', '2026-12-15T11:26:46.808846Z'),
                       ('2035-02-13', 'UTC', 2, 'draft', '{}', '{}', NULL)
            """)
            conn.execute(text("""
                INSERT INTO proposals (id, request_id, origin, actor, allowed_actions, allowed_area_ids, operation,
                                       target_id, payload, reason, expected_versions, status, created_at, expires_at,
                                       decided_at, result_plan_id)
                VALUES (:id, :request, 'owner_http', 'owner', '[]', '[]', 'plan_activate',
                        1, jsonb_build_object('etag', CAST(:etag AS text), 'plan_id', 1, 'revision', 1,
                                             'local_date', '2035-02-13', 'active_base', NULL,
                                             'dependency_digest',
                                             'accc4d2fb2397cc8619f2771d8c0f7535b2551b7a1c4d3f5b0326affb863dfdf'),
                        :reason, '{}', 'approved', '2026-12-15T11:26:46.770252Z', '2026-12-15T11:36:46.770252Z',
                        '2026-12-15T11:26:46.809112Z', 1)
            """), {"id": proposal_id, "request": request_id, "etag": etag, "reason": reason})
            conn.execute(text("""
                INSERT INTO workflow_receipts (origin, request_id, digest, proposal_id, proposal_digest)
                VALUES ('owner_http', :request, :digest, :id, :seal)
            """), {"id": proposal_id, "request": request_id, "digest": digest, "seal": seal})
            before = conn.exec_driver_sql("SELECT to_jsonb(p) FROM proposals p").scalar_one()
            receipts = conn.exec_driver_sql("SELECT * FROM workflow_receipts").all()
            plans = conn.exec_driver_sql("SELECT * FROM daily_plans ORDER BY id").all()
            areas = conn.exec_driver_sql("SELECT * FROM categories ORDER BY id").all()

        command.upgrade(self.config, "head")
        with Session(self.engine) as session:
            service = ProposalService(session)
            with patch('app.policy.uuid4', return_value=request_id):
                submission_context = _issue_owner_context()
            replay = service.propose_plan(date(2035, 2, 13), 1, context=submission_context,
                                          if_match=etag, reason=reason)
            decided = service.decide(proposal_id, Decision.APPROVE, context=_issue_owner_context())
            self.assertEqual(replay.model_dump(mode="json"), decided.model_dump(mode="json"))
            self.assertEqual((decided.id, decided.status), (proposal_id, "approved"))
            self.assertEqual(decided.model_dump(mode="json")["result"], {"plan_id": 1})
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                             ScriptDirectory.from_config(self.config).get_current_head())
            self.assertEqual(conn.exec_driver_sql(
                "SELECT to_jsonb(p) - 'result_object_id' - 'result_object_type' FROM proposals p"
            ).scalar_one(), before)
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM workflow_receipts").all(), receipts)
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM daily_plans ORDER BY id").all(), plans)
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM categories ORDER BY id").all(), areas)
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM operation_audit").scalar_one(), 0)
        with self.assertRaises(IntegrityError) as raised, self.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE daily_plans SET status = 'active', approved_at = now() WHERE id = 2")
        self.assertEqual(raised.exception.orig.diag.constraint_name, "daily_plans_one_active")
        with self.assertRaisesRegex(RuntimeError, "restore a verified pre-upgrade backup"):
            command.downgrade(self.config, "0012_plan_proposals")

    def test_existing_database_preserves_content_and_collisions(self):
        command.upgrade(self.config, "0005_chat")
        with self.engine.begin() as conn:
            for sql in (
                "INSERT INTO categories(title) VALUES ('Python Core'),('Python Core'),('Custom')",
                "INSERT INTO goals(title,category_id) VALUES ('goal',2)",
                "INSERT INTO projects(title,category_id) VALUES ('project',1)",
                """INSERT INTO tasks(title,category_id,project_id,goal_id,status,priority,due_date)
                   VALUES ('a',2,1,1,'done','high','2026-03-01'),('b',1,1,1,'todo','low',NULL),
                          ('c',3,1,1,'in_progress','normal',NULL)""",
                "INSERT INTO notes(title,body,project_id) VALUES ('n','text',1)",
                "INSERT INTO documents(title,body,category_id) VALUES ('d','body',2)",
                """INSERT INTO chunks(document_id,start,text,embedding)
                   VALUES (1,0,'body',array_fill(0.25::real,ARRAY[1536])::vector)""",
                "INSERT INTO conversations(id,title) VALUES (gen_random_uuid(),'chat')",
                """INSERT INTO chat_turns(conversation_id,request_id,prompt,result)
                   SELECT id,gen_random_uuid(),'hello','{}' FROM conversations""",
            ):
                conn.exec_driver_sql(sql)
            snapshots = {}
            for table in ("categories","tasks","projects","goals","notes","documents","chunks","conversations","chat_turns"):
                result = conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id")
                snapshots[table] = (list(result.keys()), result.all())
        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            for table, (columns, rows) in snapshots.items():
                query = f"SELECT {','.join(columns)} FROM {table} ORDER BY id LIMIT {len(rows)}"
                self.assertEqual(conn.exec_driver_sql(query).all(), rows)
            self.assertEqual(conn.exec_driver_sql(
                "SELECT strategic_priority,autonomy_level,active FROM categories WHERE title='Python Core'"
            ).all(), [(3,"L0",True)] * 2)
            self.assertEqual(conn.exec_driver_sql(
                "SELECT DISTINCT source,created_at,updated_at,completed_at,due_at FROM tasks"
            ).all(), [("legacy_unknown",None,None,None,None)])
            self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM task_status_history").scalar(), 0)

    def test_phase1_database_preserves_records_and_pending_version(self):
        command.upgrade(self.config, "0006_lifeos_core")
        with self.engine.begin() as conn:
            for sql in (
                "UPDATE categories SET title='Edited area', autonomy_level='L1', strategic_priority=5, active=false WHERE id=1",
                "INSERT INTO goals(title, category_id, success_criteria) VALUES ('goal', 1, 'A saved outcome')",
                "INSERT INTO projects(title, category_id, goal_id) VALUES ('project', 1, 1)",
                """INSERT INTO tasks(title, category_id, project_id, goal_id, due_date, source, created_at, updated_at)
                   VALUES ('legacy task', 1, 1, 1, '2026-03-01', 'legacy_unknown', NULL, NULL)""",
                """INSERT INTO tasks(title, project_id, status, due_at, estimated_minutes, version)
                   VALUES ('owner task', 1, 'in_progress', '2026-05-01T10:00:00+07:00', 45, 2)""",
                "INSERT INTO task_status_history(task_id, from_status, to_status) VALUES (2, 'todo', 'in_progress')",
                """INSERT INTO pending_deletions(id, task_id, version, expires_at)
                   SELECT gen_random_uuid(), id, xmin::text, now() + interval '10 minutes' FROM tasks WHERE id=1""",
                """INSERT INTO notes(title, body, project_id, revision, index_state, profile)
                   VALUES ('note', 'Note body', 1, 2, 'ready', 'fixture-profile')""",
                """INSERT INTO documents(title, body, category_id, revision, index_state, profile)
                   VALUES ('document', 'Document body', 1, 3, 'ready', 'fixture-profile')""",
                """INSERT INTO chunks(note_id, document_id, start, text, embedding) VALUES
                   (1, NULL, 0, 'Note body', array_fill(0.25::real, ARRAY[1536])::vector),
                   (NULL, 1, 0, 'Document body', array_fill(-0.25::real, ARRAY[1536])::vector)""",
                "INSERT INTO conversations(id, title) VALUES (gen_random_uuid(), 'Saved chat')",
                """INSERT INTO chat_turns(conversation_id, request_id, prompt, result)
                   SELECT id, gen_random_uuid(), 'hello', '{"reply":"Saved reply"}' FROM conversations""",
            ):
                conn.exec_driver_sql(sql)
            tables = (
                "categories", "goals", "projects", "tasks", "task_status_history", "pending_deletions",
                "notes", "documents", "chunks", "conversations", "chat_turns",
            )
            snapshots = {}
            for table in tables:
                result = conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id")
                snapshots[table] = (list(result.keys()), result.all())

        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            for table, (columns, rows) in snapshots.items():
                with self.subTest(table=table):
                    self.assertEqual(conn.exec_driver_sql(f"SELECT {','.join(columns)} FROM {table} ORDER BY id").all(),
                                     rows)
            self.assertTrue(conn.exec_driver_sql("""
                SELECT p.version = t.xmin::text FROM pending_deletions p JOIN tasks t ON t.id = p.task_id
            """).scalar_one())
            self.assertEqual(conn.exec_driver_sql("""
                SELECT note_id, document_id, vector_dims(embedding) FROM chunks
                ORDER BY embedding <=> array_fill(0.25::real, ARRAY[1536])::vector
            """).all(), [(1, None, 1536), (None, 1, 1536)])
            for table in ("operation_audit", "proposals", "workflow_receipts"):
                with self.subTest(table=table):
                    self.assertEqual(conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one(), 0)
        with self.assertRaisesRegex(RuntimeError, "restore"):
            command.downgrade(self.config, "0006_lifeos_core")

    def test_preview_upgrade_preserves_receipts_and_leaves_existing_snapshot_unverified(self):
        command.upgrade(self.config, "0008_proposals")
        proposal_id, proposal_request_id, applied_request_id = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO proposals(id, request_id, origin, actor, allowed_actions, allowed_area_ids, operation,
                                      area_id, payload, reason, expected_versions, status, created_at, expires_at)
                VALUES (:proposal, :request, 'agent', 'fixture', '["task_create"]', '[1]', 'task_create',
                        1, '{"title":"Proposed task"}', '', '{}', 'pending', now(), now() + interval '10 minutes')
            """), {"proposal": proposal_id, "request": proposal_request_id})
            conn.execute(text("""
                INSERT INTO workflow_receipts(origin, request_id, digest, proposal_id)
                VALUES ('agent', :request, repeat('b', 64), :proposal)
            """), {"proposal": proposal_id, "request": proposal_request_id})
            conn.execute(text("""
                INSERT INTO workflow_receipts(origin, request_id, digest, task_id)
                VALUES ('agent', :request, repeat('a', 64), 42)
            """), {"request": applied_request_id})
        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT id, status FROM proposals").one(), (proposal_id, "pending"))
            self.assertEqual(set(conn.exec_driver_sql("""
                SELECT request_id, digest, proposal_id, task_id, proposal_digest FROM workflow_receipts
            """)), {
                (proposal_request_id, "b" * 64, proposal_id, None, None),
                (applied_request_id, "a" * 64, None, 42, None),
            })
        insert_receipt = text("""
            INSERT INTO workflow_receipts(origin, request_id, digest, task_id)
            VALUES ('agent', :request, repeat('a', 64), 42)
        """)
        with self.assertRaises(IntegrityError) as raised, self.engine.begin() as conn:
            conn.execute(insert_receipt, {"request": applied_request_id})
        self.assertEqual(raised.exception.orig.diag.constraint_name, "workflow_receipts_pkey")

    def test_fresh_phase3_schema_enforces_calendar_and_plan_invariants(self):
        command.upgrade(self.config, "0012_plan_proposals")
        indexes = {
            "scheduling_events": {"ix_scheduling_events_start_at": ["start_at"],
                                  "ix_scheduling_events_end_at": ["end_at"]},
            "scheduling_availability": {"ix_scheduling_availability_start_at": ["start_at"],
                                        "ix_scheduling_availability_end_at": ["end_at"]},
        }
        for table, expected in indexes.items():
            with self.subTest(table=table):
                actual = {index["name"]: index["column_names"] for index in inspect(self.engine).get_indexes(table)}
                self.assertEqual(actual, expected)

        with self.engine.begin() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM scheduling_settings").one(),
                             (1, None, None, None, 1))
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                             "0012_plan_proposals")
            conn.exec_driver_sql("""
                INSERT INTO scheduling_events (title, start_at) VALUES ('Open end', '2027-01-03T10:00:00Z');
                INSERT INTO scheduling_availability (state, start_at, end_at) VALUES
                    ('free', '2027-01-03T09:00:00Z', '2027-01-03T11:00:00Z');
                INSERT INTO daily_plans (local_date, timezone, revision, status, captured_context, content, approved_at)
                VALUES ('2027-01-03', 'UTC', 1, 'active', '{}', '{}', now()),
                       ('2027-01-03', 'UTC', 2, 'draft', '{}', '{}', NULL),
                       ('2027-01-04', 'UTC', 1, 'active', '{}', '{}', now());
                INSERT INTO proposals (id, request_id, origin, actor, allowed_actions, allowed_area_ids, operation,
                                       target_id, payload, reason, expected_versions, status, created_at, expires_at,
                                       decided_at, result_plan_id)
                VALUES (gen_random_uuid(), gen_random_uuid(), 'owner_http', 'owner', '[]', '[]', 'plan_activate',
                        1, '{}', 'review', '{}', 'approved', now(), now() + interval '10 minutes', now(), 1);
                INSERT INTO workflow_receipts (origin, request_id, digest, proposal_digest, proposal_id)
                SELECT origin, request_id, repeat('a', 64), repeat('b', 64), id FROM proposals
            """)

        invalid_writes = (
            ("scheduling_settings_singleton", "INSERT INTO scheduling_settings (id) VALUES (2)"),
            ("scheduling_settings_daily_limit", "UPDATE scheduling_settings SET daily_limit_minutes = 0"),
            ("scheduling_settings_reserve", "UPDATE scheduling_settings SET reserve_minutes = -1"),
            ("scheduling_event_interval", "UPDATE scheduling_events SET end_at = start_at"),
            ("scheduling_availability_interval", "UPDATE scheduling_availability SET start_at = end_at"),
            ("scheduling_availability_date_zone", "UPDATE scheduling_availability SET local_date = '2027-01-03'"),
            ("daily_plans_one_active", "UPDATE daily_plans SET status = 'active', approved_at = now() WHERE id = 2"),
            ("daily_plans_date_revision", "UPDATE daily_plans SET revision = 1 WHERE id = 2"),
            ("daily_plans_approval_time", "UPDATE daily_plans SET approved_at = NULL WHERE id = 1"),
            ("daily_plans_close_time", "UPDATE daily_plans SET status = 'closed' WHERE id = 1"),
            ("proposal_origin", "UPDATE proposals SET origin = 'agent'"),
            ("proposal_area", "UPDATE proposals SET area_id = 1"),
            ("proposal_result", "UPDATE proposals SET result_plan_id = 2"),
            ("receipt_origin", "UPDATE workflow_receipts SET proposal_digest = NULL"),
        )
        for constraint, sql in invalid_writes:
            with self.subTest(constraint=constraint):
                with self.assertRaises(IntegrityError) as raised, self.engine.begin() as conn:
                    conn.exec_driver_sql(sql)
                self.assertEqual(raised.exception.orig.diag.constraint_name, constraint)

        with self.assertRaisesRegex(RuntimeError, "restore a verified pre-upgrade backup"):
            command.downgrade(self.config, "0009_proposal_snapshot")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                             "0012_plan_proposals")
            self.assertEqual(conn.exec_driver_sql(
                "SELECT local_date::text, revision FROM daily_plans WHERE status = 'active' ORDER BY local_date"
            ).all(), [("2027-01-03", 1), ("2027-01-04", 1)])
            self.assertEqual(conn.exec_driver_sql("SELECT result_plan_id FROM proposals").scalar_one(), 1)

    def test_phase2_upgrade_preserves_prior_rows_and_exact_sealed_approval_replays(self):
        command.upgrade(self.config, "0009_proposal_snapshot")
        # Captured after submit and approve in the original Phase 2 API at 0009.
        # The dependency xmins are historical parts of the already approved seal.
        proposal_id = UUID("e7e19a3c-33b6-434c-92b8-691c354947c2")
        request_id = UUID("10000000-0000-4000-8000-000000000001")
        digest = "6b1b75d4fe8ee487055162b32788f54f149299758c37bfc930e76d69b6a5d786"
        seal = "b33be626959a4687ff1a049d62cb161326320e97cb58b2d2c328d51056ba0b18"
        reason = "Fixture owner review"
        with self.engine.begin() as conn:
            conn.exec_driver_sql("""
                UPDATE categories SET title = 'Edited area', strategic_priority = 2, autonomy_level = 'L0', active = false
                WHERE id = 4;
                INSERT INTO categories (title, strategic_priority, autonomy_level) VALUES ('Owner area', 1, 'L1');
                INSERT INTO goals (title, category_id, success_criteria) VALUES ('Goal', 4, 'Saved outcome');
                INSERT INTO projects (title, category_id, goal_id) VALUES ('Project', 4, 1);
                INSERT INTO tasks (title, category_id, project_id, goal_id, due_date, estimated_minutes,
                                   source, status, version)
                VALUES ('Approved task', 4, 1, 1, '2027-01-03', 45, 'approved_proposal', 'in_progress', 2);
                INSERT INTO tasks (title, category_id, due_at, status, completed_at)
                VALUES ('Other task', 2, '2027-01-04T10:00:00+07:00', 'done', '2027-01-04T09:30:00+07:00');
                INSERT INTO task_status_history (task_id, from_status, to_status) VALUES (1, 'todo', 'in_progress');
                INSERT INTO pending_deletions (id, task_id, version, expires_at)
                SELECT gen_random_uuid(), id, xmin::text, now() + interval '10 minutes' FROM tasks WHERE id = 1;
                INSERT INTO notes (title, body, project_id, revision, index_state, profile)
                VALUES ('Note', 'Note body', 1, 2, 'ready', 'fixture-profile');
                INSERT INTO documents (title, body, category_id, revision, index_state, profile)
                VALUES ('Document', 'Document body', 4, 3, 'ready', 'fixture-profile');
                INSERT INTO chunks (note_id, document_id, start, text, embedding) VALUES
                    (1, NULL, 0, 'Note body', array_fill(0.25::real, ARRAY[1536])::vector),
                    (NULL, 1, 0, 'Document body', array_fill(-0.25::real, ARRAY[1536])::vector);
                INSERT INTO conversations (id, title) VALUES (gen_random_uuid(), 'Saved chat');
                INSERT INTO chat_turns (conversation_id, request_id, prompt, result)
                SELECT id, gen_random_uuid(), 'hello', '{"reply":"Saved reply"}' FROM conversations;
                INSERT INTO operation_audit (request_id, origin, actor_class, operation, object_type, object_id,
                                             result, occurred_at)
                VALUES ('81226481-4a3f-4d5c-810b-e91f9924153e', 'approval', 'approval_executor', 'task_create',
                        'task', 1, 'applied', '2026-12-14T19:02:26.777670Z')
            """)
            payload = """{"title":"Approved task","due_at":null,"status":"todo","goal_id":1,"due_date":"2027-01-03",
                          "priority":"normal","project_id":1,"category_id":4,"description":"","deferred_until":null,
                          "waiting_reason":null,"estimated_minutes":45}"""
            conn.execute(text("""
                INSERT INTO proposals (id, request_id, origin, actor, allowed_actions, allowed_area_ids, operation,
                                       area_id, payload, reason, expected_versions, status, created_at, expires_at,
                                       decided_at, result_task_id)
                VALUES (:id, :request, 'agent', 'migration-fixture', '["task_create"]', '[4]', 'task_create', 4,
                        CAST(:payload AS jsonb),
                        :reason, '{"goals/1":"11274","projects/1":"11274","categories/4":"11274"}', 'approved',
                        '2026-12-14T19:02:26.765465Z', '2026-12-14T19:12:26.765465Z',
                        '2026-12-14T19:02:26.809217Z', 1)
            """), {"id": proposal_id, "request": request_id, "reason": reason, "payload": payload})
            conn.execute(text("""
                INSERT INTO workflow_receipts (origin, request_id, digest, scenario_key, proposal_id, proposal_digest)
                VALUES ('agent', :request, :digest, 'd391e13b59fe600d46be99218566be616a7adecab1441110b9fd3825685b7da0',
                        :id, :seal)
            """), {"id": proposal_id, "request": request_id, "digest": digest, "seal": seal})
            tables = (
                "categories", "goals", "projects", "tasks", "task_status_history", "pending_deletions", "notes",
                "documents", "chunks", "conversations", "chat_turns", "operation_audit", "proposals",
            )
            snapshots = {
                table: conn.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id").scalars().all()
                for table in tables
            }
            receipts = conn.exec_driver_sql("SELECT * FROM workflow_receipts").all()

        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                             ScriptDirectory.from_config(self.config).get_current_head())
            self.assertIsNone(conn.exec_driver_sql("SELECT result_plan_id FROM proposals").scalar_one())
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM workflow_receipts").all(), receipts)
            self.assertTrue(conn.exec_driver_sql("""
                SELECT p.version = t.xmin::text FROM pending_deletions p JOIN tasks t ON t.id = p.task_id
            """).scalar_one())
            self.assertEqual(conn.exec_driver_sql("""
                SELECT note_id, document_id, vector_dims(embedding) FROM chunks
                ORDER BY embedding <=> array_fill(0.25::real, ARRAY[1536])::vector
            """).all(), [(1, None, 1536), (None, 1, 1536)])

        context = issue_scoped_context(origin=Origin.AGENT, actor="migration-fixture", request_id=request_id,
                                       allowed_actions=[Action.TASK_CREATE], allowed_area_ids=[4])
        values = {"title": "Approved task", "category_id": 4, "project_id": 1, "goal_id": 1,
                  "due_date": "2027-01-03", "estimated_minutes": 45}
        with Session(self.engine) as session:
            service = ProposalService(session)
            replay = service.submit(Action.TASK_CREATE, context=context, values=values, reason=reason)
            self.assertEqual((replay.status, replay.proposal_id, replay.task_id), ("pending", proposal_id, None))
            saved = service.decide(proposal_id, Decision.APPROVE, context=_issue_owner_context())
            self.assertEqual(saved.status, "approved")
            self.assertEqual(saved.model_dump(mode="json")["result"], {"task_id": 1})

        with self.engine.connect() as conn:
            for table, rows in snapshots.items():
                with self.subTest(table=table):
                    record = ("to_jsonb(t) - 'result_plan_id' - 'result_object_id' - 'result_object_type'"
                              if table == "proposals" else "to_jsonb(t)")
                    if table == "notes":
                        record += " - 'version' - 'updated_at'"
                    self.assertEqual(conn.exec_driver_sql(
                        f"SELECT {record} FROM {table} t ORDER BY id"
                    ).scalars().all(), rows)
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM workflow_receipts").all(), receipts)
