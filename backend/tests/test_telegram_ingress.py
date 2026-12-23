import asyncio
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID, uuid4

import httpx


class IngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.telegram.client import BackendClient
        from app.telegram.ingress import Ingress, OwnerIdentity, Update
        from app.telegram.state import Store

        self.Update = Update
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "bot.sqlite"
        self.clock = 100.0
        self.calls = []
        self.requests = []
        self.drop_response = False
        self.interrupt_response = False

        def backend(request):
            self.requests.append(request)
            payload = json.loads(request.content)
            self.calls.append(payload)
            if self.drop_response:
                self.drop_response = False
                raise httpx.ReadError("sensitive provider context", request=request)
            if self.interrupt_response:
                raise asyncio.CancelledError()
            return httpx.Response(200, json={"accepted": True})

        self.client = BackendClient("http://api:8000", "synthetic-token", transport=httpx.MockTransport(backend))
        self.addAsyncCleanup(self.client.close)
        self.owner = OwnerIdentity.from_config("13", "19")

        def open_ingress():
            return Ingress(self.owner, Store(self.path, clock=lambda: self.clock), self.client)

        self.open_ingress = open_ingress
        self.ingress = open_ingress()

    def update(self, update_id, **kwargs):
        return self.Update(**{"update_id": update_id, "user_id": 13, "chat_id": 19,
                              "chat_type": "private", **kwargs})

    async def test_untrusted_update_never_opens_store_or_calls_handler(self):
        async def handler(session):
            self.fail("untrusted handler invoked")

        for fields in ({"user_id": 14}, {"chat_id": 13}, {"chat_type": "group"},
                       {"user_id": "13"}, {"callback_data": "abc", "message_id": 1},
                       {"callback_data": "abc", "callback_bot_message": True}):
            outcome = await self.ingress.handle(self.update(1, **fields), handler)
            self.assertEqual(outcome.status, "unauthorized")
        self.assertFalse(self.path.exists())

    async def test_button_is_bound_to_message_and_consumed_once(self):
        from app.telegram.ingress import Intent

        async def issue(session):
            token = session.issue(Intent.proposal(uuid4(), "approve", '"' + "a" * 64 + '"'))
            session.bind(token, 7)
            with self.assertRaises(ValueError):
                session.bind(token, 8)
            return token

        token = (await self.ingress.handle(self.update(1), issue)).value
        self.assertLessEqual(len(token.encode()), 64)
        for update_id, data, message in [(2, token, 8), (3, token + "a", 7)]:
            outcome = await self.ingress.handle(self.update(update_id, callback_data=data, message_id=message,
                                                            callback_bot_message=True))
            self.assertEqual(outcome.status, "stale")
        event = self.update(4, callback_data=token, message_id=7, callback_bot_message=True)
        self.assertEqual((await self.ingress.handle(event)).status, "handled")
        self.assertEqual((await self.ingress.handle(event)).status, "duplicate")
        self.assertEqual((await self.ingress.handle(self.update(
            5, callback_data=token, message_id=7, callback_bot_message=True,
        ))).status, "stale")
        self.assertEqual(len(self.calls), 1)

    async def test_unused_expired_button_and_duplicate_message_skip_handler(self):
        from app.telegram.ingress import Intent

        async def issue(session):
            token = session.issue(Intent.command([{"operation": "create_task", "data": {"title": "Review"}}]))
            session.bind(token, 7)
            return token

        event = self.update(1)
        token = (await self.ingress.handle(event, issue)).value
        self.assertEqual((await self.open_ingress().handle(event, issue)).status, "duplicate")
        self.clock += 601
        self.assertEqual((await self.ingress.handle(self.update(
            2, callback_data=token, message_id=7, callback_bot_message=True,
        ))).status, "stale")
        self.assertEqual(self.calls, [])

    async def test_edit_button_redeems_group_only_from_bound_owner_message(self):
        from app.telegram.ingress import Intent, UiAction

        async def issue(session):
            confirm = session.issue(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]), group="card")
            edit = session.issue_ui(UiAction("edit_confirmation"), group="card")
            other = session.issue_ui(UiAction("menu"), group="other")
            for token in (confirm, edit, other):
                session.bind(token, 7)
            return confirm, edit, other

        confirm, edit, other = (await self.ingress.handle(self.update(1), issue)).value
        restarted = self.open_ingress()

        async def edit_preview(session, action):
            return (action.kind, action.payload)

        for update_id, fields, status in (
            (2, {"user_id": 14, "message_id": 7}, "unauthorized"),
            (3, {"message_id": 8}, "stale"),
        ):
            event = self.update(update_id, callback_data=edit, callback_bot_message=True, **fields)
            self.assertEqual((await restarted.handle(event, ui_handler=edit_preview)).status, status)
        event = self.update(4, callback_data=edit, callback_bot_message=True, message_id=7)
        outcome = await restarted.handle(event, ui_handler=edit_preview)
        self.assertEqual((outcome.status, outcome.value), ("handled", ("edit_confirmation", None)))
        self.assertEqual((await restarted.handle(event, ui_handler=edit_preview)).status, "duplicate")
        for update_id, token, status in ((5, confirm, "stale"), (6, other, "handled")):
            event = self.update(update_id, callback_data=token, callback_bot_message=True, message_id=7)
            self.assertEqual((await restarted.handle(event, ui_handler=edit_preview)).status, status)
        self.assertEqual(self.calls, [])

    async def test_explicit_invalidation_rejects_all_group_siblings(self):
        from app.telegram.ingress import Intent, UiAction

        async def issue(session):
            confirm = session.issue(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]), group="card")
            cancel = session.issue_ui(UiAction("cancel"), group="card")
            for token in (confirm, cancel):
                session.bind(token, 7)
            return confirm, cancel

        tokens = (await self.ingress.handle(self.update(1), issue)).value

        async def edit_by_message(session):
            session.invalidate("card")

        await self.open_ingress().handle(self.update(2), edit_by_message)
        for update_id, token in enumerate(tokens, 3):
            event = self.update(update_id, callback_data=token, callback_bot_message=True, message_id=7)
            self.assertEqual((await self.ingress.handle(event)).status, "stale")
        self.assertEqual(self.calls, [])

    async def test_ui_callback_can_record_a_command_for_exact_retry(self):
        from app.telegram.client import BackendUnavailable
        from app.telegram.ingress import Intent, UiAction

        actions = [{"operation": "complete_task", "target_id": 5, "if_match": '"' + "a" * 64 + '"'}]

        async def issue(session):
            token = session.issue_ui(UiAction("task_complete", "5"))
            session.bind(token, 7)
            return token

        async def apply(session, action):
            self.assertEqual((action.kind, action.payload), ("task_complete", "5"))
            return await session.execute(Intent.command(actions))

        token = (await self.ingress.handle(self.update(1), issue)).value
        event = self.update(2, callback_data=token, callback_bot_message=True, message_id=7)
        self.drop_response = True
        with self.assertRaises(BackendUnavailable):
            await self.ingress.handle(event, ui_handler=apply)
        result = await self.open_ingress().handle(event)
        self.assertEqual(result.status, "handled")
        self.assertEqual(result.command_actions, tuple(actions))
        self.assertEqual(self.calls, [self.calls[0]] * 2)

    async def test_confirm_retires_group_before_waiting_for_backend_response(self):
        from app.telegram.ingress import Intent, UiAction

        async def issue(session):
            confirm = session.issue(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]), group="card")
            cancel = session.issue_ui(UiAction("cancel"), group="card")
            for token in (confirm, cancel):
                session.bind(token, 7)
            return confirm, cancel

        entered = asyncio.Event()
        respond = asyncio.Event()
        original_apply = self.client.apply

        async def slow_apply(**request):
            entered.set()
            await respond.wait()
            return await original_apply(**request)

        async def cancelled(session, action):
            self.fail("competing cancellation was dispatched")

        confirm, cancel = (await self.ingress.handle(self.update(1), issue)).value
        self.client.apply = slow_apply
        saving = asyncio.create_task(self.ingress.handle(self.update(
            2, callback_data=confirm, callback_bot_message=True, message_id=7,
        )))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            competing = await self.open_ingress().handle(self.update(
                3, callback_data=cancel, callback_bot_message=True, message_id=7,
            ), ui_handler=cancelled)
            self.assertEqual(competing.status, "stale")
        finally:
            respond.set()
            result = await saving
        self.assertEqual(result.status, "handled")
        self.assertEqual(len(self.calls), 1)

    async def test_ui_button_expires_without_dispatching_handler(self):
        from app.telegram.ingress import UiAction

        async def issue(session):
            token = session.issue_ui(UiAction("task_add"), group="wizard")
            session.bind(token, 7)
            return token

        async def expired(session, action):
            self.fail("expired action was dispatched")

        token = (await self.ingress.handle(self.update(1), issue)).value
        self.clock += 601
        event = self.update(2, callback_data=token, callback_bot_message=True, message_id=7)
        self.assertEqual((await self.open_ingress().handle(event, ui_handler=expired)).status, "stale")

    async def test_existing_sqlite_button_survives_group_schema_upgrade(self):
        with sqlite3.connect(self.path) as db:
            db.execute("""
                CREATE TABLE buttons (token TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
                    issued_by INTEGER NOT NULL, message_id INTEGER, expires REAL NOT NULL, intent TEXT NOT NULL)
            """)
            token = "a" * 32
            db.execute("INSERT INTO buttons VALUES (?, 13, 19, 1, 7, 700.0, ?)", (token, json.dumps({
                "method": "POST", "path": "/api/agent/commands", "if_match": None,
                "body": {"request_id": str(uuid4()), "actions": [
                    {"operation": "create_task", "data": {"title": "Legacy"}},
                ]},
            })))
        event = self.update(2, callback_data=token, callback_bot_message=True, message_id=7)
        result = await self.open_ingress().handle(event)
        self.assertEqual(result.status, "handled")
        self.assertEqual(result.command_actions, ({"operation": "create_task", "data": {"title": "Legacy"}},))
        self.assertEqual(len(self.calls), 1)

    def test_ui_actions_accept_only_supported_kinds_and_ascii_identifiers(self):
        from app.telegram.ingress import UiAction

        for kind, payload in (("execute", None), ("task_add", "free text"), ("tasks", "1" * 65),
                              ("tasks", "٢"), ("task_open", 4)):
            with self.subTest(kind=kind, payload=payload), self.assertRaises(ValueError):
                UiAction(kind, payload)

    async def test_restart_reuses_exact_command_after_a_lost_response(self):
        from app.telegram.client import BackendUnavailable
        from app.telegram.ingress import Intent

        async def send(session):
            return await session.execute(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]))

        self.drop_response = True
        with self.assertRaisesRegex(BackendUnavailable, "^LifeOS is unavailable$"):
            await self.ingress.handle(self.update(1), send)
        recovered = await self.open_ingress().handle(self.update(1))
        self.assertEqual(recovered.value.json(), {"accepted": True})
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0], self.calls[1])
        UUID(self.calls[0]["request_id"])
        self.assertEqual(self.calls[0]["actions"], [
            {"operation": "create_task", "data": {"title": "Original wording"}},
        ])
        self.assertEqual((await self.open_ingress().handle(self.update(1))).status, "duplicate")
        self.assertNotIn(b"Original wording", self.path.read_bytes())

    async def test_retry_exhaustion_survives_restart_and_allows_later_updates(self):
        from app.telegram.client import BackendUnavailable
        from app.telegram.ingress import Intent

        async def send(session):
            return await session.execute(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]))

        event = self.update(1, message_id=456)
        for _ in range(2):
            self.drop_response = True
            with self.assertRaises(BackendUnavailable):
                await self.open_ingress().handle(event, send)

        self.assertEqual((await self.open_ingress().handle(self.update(1, message_id=457))).status, "stale")
        self.drop_response = True
        self.assertEqual((await self.open_ingress().handle(event, send)).status, "uncertain")
        self.assertEqual((await self.open_ingress().handle(event, send)).status, "duplicate")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[1:], [self.calls[0]] * 2)
        self.assertNotIn(b"Original wording", self.path.read_bytes())

        async def local_preference(session):
            return "delivery turned off"

        next_update = await self.open_ingress().handle(self.update(2), local_preference)
        self.assertEqual((next_update.status, next_update.value), ("handled", "delivery turned off"))

    async def test_settings_lost_response_is_success_only_when_complete_state_matches(self):
        from app.automation.schemas import AutomationConfig
        from app.telegram.client import BackendClient, BackendUnavailable
        from app.telegram.ingress import Ingress, Intent
        from app.telegram.state import Store

        tag = '"' + "a" * 64 + '"'
        for scenario, expected in enumerate((200, 412, None), start=10):
            current = AutomationConfig().model_dump()
            effects = []
            calls = []

            def backend(request):
                calls.append(request)
                if request.method == "GET":
                    if expected is None:
                        return httpx.Response(503)
                    return httpx.Response(200, json={**current, "version": 2})
                if not effects:
                    current.update(json.loads(request.content))
                    effects.append(current.copy())
                    if expected == 412:
                        current["weekly_weekday"] = 4
                    raise httpx.ReadError("lost PUT response", request=request)
                return httpx.Response(412)

            client = BackendClient("http://api:8000", "synthetic-token", transport=httpx.MockTransport(backend))
            self.addAsyncCleanup(client.close)

            async def save(session):
                return await session.execute(Intent.settings({"enabled": True}, tag))

            update = self.update(scenario)
            with self.assertRaises(BackendUnavailable):
                await Ingress(self.owner, Store(self.path), client).handle(update, save)
            restarted = Ingress(self.owner, Store(self.path), client)
            if expected is None:
                with self.assertRaises(BackendUnavailable):
                    await restarted.handle(update)
                self.assertEqual((await restarted.handle(update)).status, "uncertain")
                self.assertEqual([request.method for request in calls], ["PUT", "PUT", "GET", "PUT", "GET"])
            else:
                result = await restarted.handle(update)
                self.assertEqual((result.status, result.value.status_code), ("handled", expected))
                self.assertEqual([request.method for request in calls], ["PUT", "PUT", "GET"])
            self.assertEqual([request.headers["If-Match"] for request in calls[:2]], [tag, tag])
            self.assertEqual(len(effects), 1)

    async def test_interrupted_final_attempt_is_not_resent_on_restart(self):
        from app.telegram.client import BackendUnavailable
        from app.telegram.ingress import Intent

        async def send(session):
            return await session.execute(Intent.command([
                {"operation": "create_task", "data": {"title": "Original wording"}},
            ]))

        event = self.update(1)
        for _ in range(2):
            self.drop_response = True
            with self.assertRaises(BackendUnavailable):
                await self.ingress.handle(event, send)
        self.interrupt_response = True
        with self.assertRaises(asyncio.CancelledError):
            await self.ingress.handle(event, send)

        self.assertEqual((await self.open_ingress().handle(event)).status, "uncertain")
        self.assertEqual((await self.open_ingress().handle(event)).status, "duplicate")
        self.assertEqual(len(self.calls), 3)

    async def test_concurrent_duplicate_messages_call_handler_once(self):
        invoked = []

        async def handler(session):
            invoked.append(True)
            await asyncio.sleep(0)

        outcomes = await asyncio.gather(*(self.ingress.handle(self.update(1), handler) for _ in range(2)))
        self.assertEqual({outcome.status for outcome in outcomes}, {"duplicate", "handled"})
        self.assertEqual(invoked, [True])

    async def test_callback_recovers_after_restart_and_keeps_original_precondition(self):
        from app.telegram.client import BackendUnavailable
        from app.telegram.ingress import Intent

        proposal_id = uuid4()
        etag = '"' + "a" * 64 + '"'

        async def issue(session):
            token = session.issue(Intent.proposal(proposal_id, "reject", etag))
            session.bind(token, 7)
            return token

        token = (await self.ingress.handle(self.update(1), issue)).value
        callback = self.update(2, message_id=7, callback_bot_message=True, callback_data=token)
        self.drop_response = True
        with self.assertRaises(BackendUnavailable):
            await self.ingress.handle(callback)

        self.clock += 601
        restarted = self.open_ingress()
        wrong_message = self.update(2, message_id=8, callback_bot_message=True, callback_data=token)
        self.assertEqual((await restarted.handle(wrong_message)).status, "stale")
        self.assertEqual((await restarted.handle(callback)).status, "handled")
        self.assertEqual((await restarted.handle(callback)).status, "duplicate")
        self.assertEqual([(request.method, request.url.path, request.headers["If-Match"])
                          for request in self.requests], [("POST", f"/api/proposals/{proposal_id}/reject", etag)] * 2)

    async def test_ordinary_chat_does_not_leave_content_in_adapter_database(self):
        async def assistant(session):
            return await session.assistant("Transient private message", mode="conversation")

        result = await self.ingress.handle(self.update(1), assistant)
        self.assertEqual(result.status, "handled")
        self.assertEqual(self.calls, [{"message": "Transient private message", "mode": "conversation"}])
        self.assertNotIn(b"Transient private message", self.path.read_bytes())

    async def test_assistant_continuation_is_forwarded_without_persisting_conversation(self):
        async def continue_request(session):
            return await session.assistant("At eight", mode="auto", continuation={
                "request": "Transient private request",
                "question": "At what time?",
            })

        result = await self.ingress.handle(self.update(1), continue_request)
        self.assertEqual(result.status, "handled")
        self.assertEqual(self.calls, [{"message": "At eight", "mode": "auto", "continuation": {
            "request": "Transient private request", "question": "At what time?",
        }}])
        content = self.path.read_bytes()
        for text in (b"At eight", b"Transient private request", b"At what time?"):
            self.assertNotIn(text, content)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_restricts_origin_never_follows_redirects_and_preserves_etag(self):
        from app.telegram.client import BackendClient, BackendUnavailable

        requests = []

        def backend(request):
            requests.append(request)
            if request.url.path == "/api/redirect":
                return httpx.Response(307, headers={"Location": "https://other.invalid"})
            return httpx.Response(200, content=b"export", headers={"ETag": '"review"'})

        client = BackendClient("http://api:8000", "synthetic-token", transport=httpx.MockTransport(backend))
        self.addAsyncCleanup(client.close)
        with self.assertRaises(ValueError):
            await client.read("//other.invalid/api/export")
        with self.assertRaises(BackendUnavailable):
            await client.read("/api/redirect")
        response = await client.read("/api/export")
        self.assertEqual((response.content, response.headers["etag"]), (b"export", '"review"'))
        self.assertEqual([request.url.host for request in requests], ["api", "api"])
        self.assertEqual(requests[0].headers["Authorization"], "Bearer synthetic-token")

    def test_owner_ids_must_be_ascii_positive_integers(self):
        from app.telegram.ingress import OwnerIdentity

        for value in (" 13", "13.0", "١٣", "-13", "0", "1e2", True, "999999999999999999999"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                OwnerIdentity.from_config(value, "19")

    async def test_client_bounds_response_content_and_discards_validation_details(self):
        from app.telegram.client import BackendClient, BackendUnavailable

        class Export(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(9):
                    yield b"s" * (1024 * 1024)

        def backend(request):
            if request.url.path == "/api/export":
                return httpx.Response(200, stream=Export())
            return httpx.Response(422, json={"detail": "Echoed input"})

        client = BackendClient("http://api:8000", "synthetic-token", transport=httpx.MockTransport(backend))
        self.addAsyncCleanup(client.close)
        with self.assertRaises(BackendUnavailable):
            await client.read("/api/export")
        error = await client.read("/api/unknown")
        self.assertEqual((error.status_code, error.content), (422, b""))
