import asyncio
import json
from pathlib import Path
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

        def backend(request):
            self.requests.append(request)
            payload = json.loads(request.content)
            self.calls.append(payload)
            if self.drop_response:
                self.drop_response = False
                raise httpx.ReadError("sensitive provider context", request=request)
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
