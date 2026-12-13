"""Exercise Alembic against uniquely named disposable PostgreSQL databases."""
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.db.database import database_url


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
            snapshots = {table: conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all() for table in tables}

        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            for table, rows in snapshots.items():
                with self.subTest(table=table):
                    self.assertEqual(conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all(), rows)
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
