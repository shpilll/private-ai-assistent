from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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
from app.agent.tools import registry
from app.db.database import Base, make_engine
from app.db.models import Chunk, Note, OperationAudit
from app.db.search import IndexStore
from app.knowledge.service import acquire_core_lock
from app.main import app
from app.policy import _issue_owner_context
from app.rag.chunks import index_profile
from app.rag.routes import SearchQuery
from app.rag.service import index_source, retrieve
from test_rag import FixtureEmbeddings


TOKEN = "fixture-explicit-memory"
FACT = {"operation": "save_memory", "data": {"kind": "fact", "title": "Synthetic fact", "content": "Fixture value"}}
NOTE = {"operation": "save_memory", "data": {"kind": "note", "title": "Index fixture", "body": "синий"}}


class ExplicitMemoryTests(unittest.TestCase):
    def setUp(self):
        self.schema = "explicit_memory_" + uuid4().hex
        engine = make_engine()
        self.addCleanup(engine.dispose)
        self.engine = engine.execution_options(schema_translate_map={None: self.schema})
        with self.engine.begin() as conn:
            conn.execute(CreateSchema(self.schema))
            Base.metadata.create_all(conn)
        self.addCleanup(self.drop_schema)
        token = patch.dict("os.environ", {"LIFEOS_OWNER_TOKEN": TOKEN})
        token.start()
        self.addCleanup(token.stop)
        engine = patch.object(app.state, "engine", self.engine, create=True)
        engine.start()
        self.addCleanup(engine.stop)
        self.client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
        self.addCleanup(self.client.close)

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True))

    def command(self, *actions, request_id=None, status=200):
        response = self.client.post("/api/memory/commands", json={
            "request_id": str(request_id or uuid4()), "actions": actions,
        })
        self.assertEqual(response.status_code, status, response.text)
        if status == 200:
            return response.json()["results"]

    def save(self, action):
        return self.command(action)[0]["objects"][0]["object_id"]

    def get(self, identifier):
        response = self.client.get(f"/api/memory/{identifier}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json(), response.headers["etag"]

    def test_owner_only_and_bounded_list(self):
        anonymous = TestClient(app)
        self.addCleanup(anonymous.close)
        self.assertEqual(anonymous.get("/api/memory").status_code, 401)
        self.assertEqual(anonymous.delete("/api/memory/1").status_code, 401)
        self.assertEqual(anonymous.post("/api/memory/commands", json={}).status_code, 401)
        self.save(FACT)
        self.save(NOTE)
        response = self.client.get("/api/memory", params={"kind": "note", "limit": 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["kind"] for item in response.json()], ["note"])
        self.assertNotIn("body", response.json()[0])
        self.assertEqual(self.client.get("/api/memory?limit=201").status_code, 422)

    def test_owner_command_replay_preserves_metadata_and_audits(self):
        request_id = uuid4()
        before = datetime.now(timezone.utc)
        saved = self.command(FACT, request_id=request_id)
        identifier = saved[0]["objects"][0]["object_id"]
        self.assertEqual(saved, [{
            "operation": "save_memory", "object_type": "memory", "objects": [{"object_id": identifier, "version": 1}],
        }])
        row, tag = self.get(identifier)
        self.assertEqual((row["kind"], row["source"], row["content"], row["version"]),
                         ("fact", "owner_direct", "Fixture value", 1))
        created = datetime.fromisoformat(row["created_at"])
        self.assertLessEqual(before, created)
        self.assertLessEqual(created, datetime.now(timezone.utc))
        self.assertEqual(row["created_at"], row["updated_at"])
        update = {"operation": "update_memory", "target_id": identifier, "if_match": tag,
                  "data": {"kind": "fact", "content": "Changed fixture value"}}
        self.command(update)
        updated, new_tag = self.get(identifier)
        self.assertNotEqual(new_tag, tag)
        self.assertEqual(updated["content"], "Changed fixture value")
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["created_at"], row["created_at"])
        self.assertGreater(updated["updated_at"], row["updated_at"])
        self.command(update, status=412)
        self.assertEqual(self.command(FACT, request_id=request_id), saved)
        self.command(NOTE, request_id=request_id, status=409)
        with Session(self.engine) as db:
            self.assertEqual(db.execute(select(OperationAudit.operation, OperationAudit.object_id)
                                        .order_by(OperationAudit.id)).all(),
                             [("save_memory", identifier), ("update_memory", identifier)])
            self.assertEqual(db.scalar(select(func.count()).select_from(Note)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(Chunk)), 0)

    def test_kind_fields_and_linkage_are_validated(self):
        for kind in ("preference", "observation"):
            identifier = self.save({**FACT, "data": {**FACT["data"], "kind": kind}})
            self.assertEqual(self.get(identifier)[0]["kind"], kind)
        url = "https://example.invalid/saved?format=article"
        identifier = self.save({"operation": "save_memory", "data": {"kind": "reference", "title": "Link", "url": url}})
        row, tag = self.get(identifier)
        self.assertEqual(row["url"], url)
        self.assertNotIn("content", row)
        self.command({"operation": "update_memory", "target_id": identifier, "if_match": tag,
                      "data": {"kind": "fact", "content": "Wrong kind"}}, status=422)
        for data in (
            {**FACT["data"], "source": "agent"}, {**FACT["data"], "body": "wrong kind"},
            {**FACT["data"], "note_id": 1}, {**FACT["data"], "category_id": "1"},
            {**FACT["data"], "content": "x" * 8001}, {**FACT["data"], "project_id": 400},
            {"kind": "reference", "title": "File", "url": "file:///untrusted"},
            {**NOTE["data"], "category_id": 400},
        ):
            with self.subTest(data_keys=data.keys()):
                self.command({"operation": "save_memory", "data": data}, status=422)
        category = self.client.post("/api/categories", json={"title": "Fixture category"}).json()["id"]
        project = self.client.post("/api/projects", json={"title": "Fixture project", "category_id": category}).json()["id"]
        linked = self.save({**FACT, "data": {**FACT["data"], "category_id": category, "project_id": project}})
        self.assertEqual((self.get(linked)[0]["category_id"], self.get(linked)[0]["project_id"]), (category, project))

    def test_note_body_uses_existing_index_revision_and_cascade(self):
        identifier = self.save(NOTE)
        memory, etag = self.get(identifier)
        note_id = memory["note_id"]
        self.assertEqual(self.client.get(f"/api/notes/{note_id}").json()["body"], "синий")
        store = IndexStore(self.engine)
        embedder = FixtureEmbeddings()
        profile = index_profile(embedder)
        query = SearchQuery(question="синий", kind="notes")
        first = store.candidate("notes", profile)
        self.assertEqual(retrieve(store, embedder, query), [])
        index_source(store, first, embedder)
        self.assertEqual(retrieve(store, embedder, query)[0]["text"], "синий")
        self.command({"operation": "update_memory", "target_id": identifier, "if_match": etag,
                      "data": {"kind": "note", "body": "Обновление"}})
        index_source(store, first, embedder)
        self.assertEqual(retrieve(store, embedder, query), [])
        index_source(store, store.candidate("notes", profile), embedder)
        self.assertEqual(retrieve(store, embedder, query)[0]["text"], "Обновление")
        path = f"/api/memory/{identifier}"
        self.assertEqual(self.client.delete(path).status_code, 412)
        self.assertEqual(self.client.delete(path, headers={"If-Match": etag}).status_code, 412)
        _, current = self.get(identifier)
        duplicated = [("If-Match", current), ("If-Match", current)]
        self.assertEqual(self.client.delete(path, headers=duplicated).status_code, 412)
        self.assertEqual(self.client.delete(path, headers={"If-Match": current}).status_code, 204)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get(f"/api/notes/{note_id}").status_code, 404)
        self.assertEqual(retrieve(store, embedder, query), [])
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Chunk)), 0)
            self.assertEqual(db.execute(select(OperationAudit.operation, OperationAudit.object_id)
                                        .order_by(OperationAudit.id)).all(),
                             [("save_memory", identifier), ("update_memory", identifier),
                              ("delete_memory", identifier)])

    def test_legacy_note_edits_make_memory_etags_stale_and_delete_metadata(self):
        identifier = self.save(NOTE)
        memory, before = self.get(identifier)
        path = f"/api/notes/{memory['note_id']}"
        self.assertEqual(self.client.patch(path, json={"title": "Directly edited"}).status_code, 200)
        self.assertEqual(self.client.patch(path, json={"title": "Index fixture"}).status_code, 200)
        current, etag = self.get(identifier)
        self.assertNotEqual(etag, before)
        self.assertGreater(current["version"], memory["version"])
        self.assertGreater(current["updated_at"], memory["updated_at"])
        self.command({"operation": "update_memory", "target_id": identifier, "if_match": before,
                      "data": {"kind": "note", "body": "Stale edit"}}, status=412)
        self.assertEqual(self.client.delete(f"/api/memory/{identifier}", headers={"If-Match": before}).status_code, 412)
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.get(f"/api/memory/{identifier}").status_code, 404)

    def test_standalone_note_commands_preserve_legacy_shape_and_need_exact_cas(self):
        action = {"operation": "save_note", "data": {"title": "Knowledge fixture", "body": "Owner note"}}
        result = self.command(action)[0]
        self.assertEqual(result["object_type"], "note")
        identifier = result["objects"][0]["object_id"]
        self.assertEqual(self.client.get("/api/memory").json(), [])
        expected = {"id": identifier, "body": "Owner note", "title": "Knowledge fixture",
                    "category_id": None, "project_id": None}
        self.assertEqual(self.client.get(f"/api/notes/{identifier}").json(), expected)
        response = self.client.get(f"/api/memory/notes/{identifier}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {**expected, "revision": 1, "version": 1})
        update = {"operation": "update_note", "target_id": identifier, "if_match": response.headers["etag"],
                  "data": {"body": "Updated"}}
        self.assertEqual(self.command(update)[0]["objects"][0],
                         {"object_id": identifier, "version": 2, "revision": 2})
        self.command(update, status=412)
        self.assertEqual(self.client.get(f"/api/notes/{identifier}").json()["body"], "Updated")

    def test_legacy_note_edit_takes_core_lock_before_note_lock(self):
        memory, _ = self.get(self.save(NOTE))
        path = f"/api/notes/{memory['note_id']}"
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(self.engine) as db, db.begin():
                acquire_core_lock(db)
                pending = pool.submit(self.client.patch, path, json={"body": "Concurrent edit"})
                deadline = monotonic() + 5
                while not db.scalar(text("""
                    SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'
                      AND classid = 1731186511 AND objid = 1 AND NOT granted
                """)):
                    self.assertFalse(pending.done(), "Legacy Note edit bypassed the core lock")
                    self.assertLess(monotonic(), deadline, "Legacy Note edit never reached the core lock")
                    sleep(0.01)
                locked = db.get(Note, memory["note_id"], with_for_update={"nowait": True})
                self.assertEqual(locked.body, "синий")
            self.assertEqual(pending.result(timeout=5).status_code, 200)

    def test_receipt_failure_rolls_back_note_memory_chunks_state_and_audit(self):
        identifier = self.save(NOTE)
        memory, etag = self.get(identifier)
        store = IndexStore(self.engine)
        embedder = FixtureEmbeddings()
        profile = index_profile(embedder)
        index_source(store, store.candidate("notes", profile), embedder)
        request_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{self.schema}".agent_command_receipts '
                              f"ADD CONSTRAINT fixture_failure CHECK (request_id <> '{request_id}')"))
        request = CommandRequest.model_validate({"request_id": request_id, "actions": [
            {"operation": "update_memory", "target_id": identifier, "if_match": etag,
             "data": {"kind": "note", "body": "Rejected update"}}, NOTE, FACT,
        ]})
        with Session(self.engine) as db, self.assertRaises(HTTPException) as raised:
            CommandService(db).execute(request, context=_issue_owner_context())
        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(self.get(identifier), (memory, etag))
        self.assertEqual(len(self.client.get("/api/memory").json()), 1)
        self.assertEqual(retrieve(store, embedder, SearchQuery(question="синий", kind="notes"))[0]["text"], "синий")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Note)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(OperationAudit)), 1)
            self.assertEqual(db.execute(text(f'SELECT count(*) FROM "{self.schema}".agent_command_receipts')).scalar(), 1)

    def test_owner_mutations_are_typed_and_unavailable_to_model(self):
        action_names = ("save_note", "update_note", "save_memory", "update_memory")
        with self.assertRaises(ValidationError):
            CommandRequest.model_validate({"request_id": uuid4(), "actions": [{**FACT, "origin": "owner_http"}]})
        for operation in action_names:
            self.assertNotIn(operation, registry(None, None))
        result = self.command(FACT)
        self.assertEqual(result[0]["operation"], "save_memory")
