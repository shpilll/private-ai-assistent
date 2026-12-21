import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.agent.limits import AgentLimits
from app.db.database import Base, make_engine
from app.db.models import Task, TaskStatusHistory
from app.main import app
from app.rag.wiring import open_providers
from app.telegram.client import BackendClient
from app.telegram.ingress import Ingress, OwnerIdentity, Update
from app.telegram.menu import Menu
from app.telegram.state import Store


class BotNoKeyTests(IsolatedAsyncioTestCase):
    async def test_real_owner_api_manual_workflow_remains_usable_after_no_key(self):
        schema = 'telegram_bot_test_' + uuid4().hex
        engine = make_engine().execution_options(schema_translate_map={None: schema})
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
            Base.metadata.create_all(conn)

        def drop():
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))

        self.addCleanup(drop)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        token = 'synthetic-telegram-bot-owner-test'
        with patch.dict('os.environ', {'LIFEOS_OWNER_TOKEN': token, 'OPENROUTER_API_KEY': ''}), open_providers() as ai, \
             patch.object(app.state, 'engine', engine, create=True), patch.object(app.state, 'ai', ai, create=True), \
             patch.object(app.state, 'agent_limits', AgentLimits(), create=True):
            backend = BackendClient('http://lifeos.test', token, transport=httpx.ASGITransport(app=app))
            self.addAsyncCleanup(backend.close)
            store_path = Path(temporary.name) / 'state.sqlite3'
            ingress = Ingress(OwnerIdentity(7, 7), Store(store_path), backend)
            send, upload = AsyncMock(return_value=100), AsyncMock()
            menu = Menu(send, upload)

            async def handle(update_id, text):
                return await ingress.handle(Update(update_id, 7, 7, 'private', message_id=update_id),
                                            lambda session: menu.text(text, session))

            await handle(1, '/ai query Что сегодня?')
            self.assertIn('Ручные команды', send.await_args.args[0])
            await handle(2, '/add Подготовиться к собеседованию')
            self.assertIn('#1', send.await_args.args[0])
            ingress = Ingress(OwnerIdentity(7, 7), Store(store_path), backend)
            duplicate = await handle(2, '/add Подготовиться к собеседованию')
            self.assertEqual(duplicate.status, 'duplicate')
            await handle(3, '/timer start 1')
            await handle(4, '/timer stop')
            await handle(5, '/status 1 done')
            await handle(6, '/export tasks')
            path, raw = upload.await_args.args
            self.assertEqual(path, 'lifeos-tasks.json')
            task, = json.loads(raw)['rows']
            self.assertEqual((task['title'], task['status']), ('Подготовиться к собеседованию', 'done'))
            with Session(engine) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(Task)), 1)
                self.assertEqual(db.scalar(select(func.count()).select_from(TaskStatusHistory)), 1)
                self.assertEqual(db.scalar(select(func.count()).select_from(Activity)), 1)
