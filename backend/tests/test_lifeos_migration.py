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

    def test_existing_confirmations_survive_and_receipts_enforce_unique_requests(self):
        command.upgrade(self.config, "0007_operation_audit")
        confirmation_id = uuid4()
        request_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO pending_deletions(id, task_id, version, expires_at)
                VALUES (:id, 42, '101', now() + interval '10 minutes')
            """), {"id": confirmation_id})
        command.upgrade(self.config, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT id, task_id, version FROM pending_deletions")).one(),
                             (confirmation_id, 42, "101"))
            self.assertEqual(conn.execute(text("SELECT count(*) FROM proposals")).scalar_one(), 0)
        insert_receipt = text("""
            INSERT INTO workflow_receipts(origin, request_id, digest, task_id)
            VALUES ('agent', :request, repeat('a', 64), 42)
        """)
        with self.engine.begin() as conn:
            conn.execute(insert_receipt, {"request": request_id})
        with self.assertRaises(IntegrityError), self.engine.begin() as conn:
            conn.execute(insert_receipt, {"request": request_id})
