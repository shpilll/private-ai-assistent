import asyncio
import json
import socket
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx

from app.rag.openrouter import DEFAULT_EMBEDDER, OpenRouterProvider
from app.rag.providers import ProviderError


class OpenRouterTests(unittest.TestCase):
    def setUp(self):
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test"}, clear=True):
            self.ai = OpenRouterProvider()
        self.assertEqual(str(self.ai.client.base_url), "https://openrouter.ai/api/v1/")
        self.ai.client.close()

    def transport(self, handler):
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test"}, clear=True):
            self.ai = OpenRouterProvider(http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                                         agent_transport=httpx.MockTransport(handler))
        self.addCleanup(self.ai.close)

    def test_embeddings(self):
        def handler(request):
            self.assertEqual(request.url.path, "/api/v1/embeddings")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], DEFAULT_EMBEDDER)
            self.assertEqual(payload["input_type"], "document")
            self.assertEqual(payload["encoding_format"], "float")
            return httpx.Response(200, json={"data": [
                {"index": i, "embedding": [float(i + 1)] * 2048} for i in (1, 0)
            ]})

        self.transport(handler)
        self.assertEqual(self.ai.embed(["one", "two"], input_type="document"),
                         [[1.0] * 1536, [2.0] * 1536])

    def test_bad_dimensions(self):
        self.transport(lambda request: httpx.Response(200, json={
            "data": [{"index": 0, "embedding": [0.2, 0.3]}]
        }))
        with self.assertRaises(ProviderError):
            self.ai.embed(["question"], input_type="query")

    def test_free_chat(self):
        def handler(request):
            self.assertEqual(request.url.path, "/api/v1/chat/completions")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "openrouter/free")
            context = json.loads(payload["messages"][1]["content"])
            self.assertEqual(context["passages"], [{"number": 1, "text": "text"}])
            return httpx.Response(200, json={"choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "ok [1]"}}
            ]})

        self.transport(handler)
        self.assertEqual(self.ai.answer("question", ["text"]), "ok [1]")

    def test_tool_call_uses_remaining_timeout_without_sdk_retries_or_fallback(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(429, json={"error": {"message": "private provider message"}})

        self.transport(handler)
        with self.assertRaises(ProviderError) as failure:
            self.ai.tool_turn([], [], timeout=0.25)
        self.assertEqual(failure.exception.code, "rate_limit")
        self.assertTrue(failure.exception.retryable)
        self.assertNotIn("private", str(failure.exception))
        request, = requests
        self.assertTrue(all(0 < value <= 0.25 for value in request.extensions["timeout"].values()))
        self.assertEqual(json.loads(request.content)["model"], "openrouter/free")

    def test_transport_timeout_is_safe_and_retryable(self):
        def handler(request):
            raise httpx.ReadTimeout("sensitive transport details", request=request)

        self.transport(handler)
        with self.assertRaises(ProviderError) as failure:
            self.ai.tool_turn([], [])
        self.assertEqual(failure.exception.code, "timeout")
        self.assertTrue(failure.exception.retryable)
        self.assertNotIn("sensitive", str(failure.exception))

    def test_deadline_cancels_stalled_response_and_closes_it(self):
        closed = Event()

        class StalledStream(httpx.SyncByteStream, httpx.AsyncByteStream):
            def __iter__(self):
                sleep(0.5)
                yield b"data: [DONE]\n\n"

            async def __aiter__(self):
                await asyncio.sleep(0.5)
                yield b"data: [DONE]\n\n"

            def close(self):
                closed.set()

            async def aclose(self):
                closed.set()

        stream = StalledStream()
        self.transport(lambda request: httpx.Response(200, stream=stream,
                       headers={"Content-Type": "text/event-stream"}))
        started = monotonic()
        with self.assertRaises(ProviderError) as failure:
            next(self.ai.stream_tool_turn([], [], timeout=0.075))
        self.assertEqual(failure.exception.code, "timeout")
        self.assertLess(monotonic() - started, 0.35)
        self.assertTrue(closed.wait(1))

    def test_deadline_includes_slow_response_cleanup(self):
        closed = Event()

        class SlowClose(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

            async def aclose(self):
                try:
                    await asyncio.sleep(0.5)
                finally:
                    closed.set()

        self.transport(lambda request: httpx.Response(200, stream=SlowClose()))
        started = monotonic()
        events = self.ai.stream_tool_turn([], [], timeout=0.075)
        self.assertEqual(next(events), ("delta", "ok"))
        with self.assertRaises(ProviderError) as failure:
            next(events)
        self.assertEqual(failure.exception.code, "timeout")
        self.assertLess(monotonic() - started, 0.35)
        self.assertTrue(closed.wait(1))

    def test_deadline_blocks_late_delta_buffered_in_the_same_chunk(self):
        body = (b'data: {"choices":[{"delta":{"content":"first"},"finish_reason":null}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"second"},"finish_reason":"stop"}]}\n\n'
                b'data: [DONE]\n\n')
        self.transport(lambda request: httpx.Response(200, content=body))
        now = 100.0
        with patch("app.rag.openrouter.monotonic", new=lambda: now):
            events = self.ai.stream_tool_turn([], [], timeout=0.1)
            self.addCleanup(events.close)
            self.assertEqual(next(events), ("delta", "first"))
            now += 0.2
            with self.assertRaises(ProviderError) as failure:
                next(events)
        self.assertEqual(failure.exception.code, "timeout")

    def test_stream_done_requires_successful_response_cleanup(self):
        class BrokenClose(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

            async def aclose(self):
                raise httpx.ReadError("private cleanup details")

        self.transport(lambda request: httpx.Response(200, stream=BrokenClose()))
        events = self.ai.stream_tool_turn([], [], timeout=1)
        self.assertEqual(next(events), ("delta", "ok"))
        with self.assertRaises(ProviderError) as failure:
            next(events)
        self.assertEqual(failure.exception.code, "transport")
        self.assertNotIn("private", str(failure.exception))

    def test_response_cleanup_cannot_replace_the_original_parse_failure(self):
        closed = Event()

        class BrokenFrame(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: {\n\n"

            async def aclose(self):
                closed.set()
                raise httpx.ReadError("private cleanup details")

        self.transport(lambda request: httpx.Response(200, stream=BrokenFrame()))
        with self.assertRaises(ProviderError) as failure:
            next(self.ai.stream_tool_turn([], [], timeout=1))
        self.assertEqual(failure.exception.code, "invalid_frame")
        self.assertTrue(closed.wait(1))

    def test_response_cleanup_cannot_replace_the_original_read_failure(self):
        class BrokenRead(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise httpx.ReadError("private read details")
                yield

            async def aclose(self):
                raise httpx.ReadTimeout("private cleanup details")

        self.transport(lambda request: httpx.Response(200, stream=BrokenRead()))
        with self.assertRaises(ProviderError) as failure:
            next(self.ai.stream_tool_turn([], [], timeout=1))
        self.assertEqual(failure.exception.code, "transport")
        self.assertNotIn("private", str(failure.exception))

    def test_timed_out_host_lookups_use_bounded_capacity_and_recover(self):
        release = Event()
        self.addCleanup(release.set)
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test"}, clear=True):
            ai = OpenRouterProvider()
        self.addCleanup(ai.close)

        def resolver(*args, **kwargs):
            release.wait(3)
            raise socket.gaierror(socket.EAI_NONAME, "synthetic offline failure")

        with patch("socket.getaddrinfo", side_effect=resolver) as getaddrinfo:
            for _ in range(6):
                started = monotonic()
                with self.assertRaises(ProviderError) as failure:
                    ai.tool_turn([], [], timeout=0.12)
                self.assertEqual(failure.exception.code, "timeout")
                self.assertLess(monotonic() - started, 0.35)
            self.assertLessEqual(getaddrinfo.call_count, 4)
            self.assertGreater(getaddrinfo.call_count, 0)
            release.set()
            with self.assertRaises(ProviderError) as failure:
                ai.tool_turn([], [], timeout=1)
            self.assertEqual(failure.exception.code, "transport")

    def test_transport_error_after_stream_headers_is_classified(self):
        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise httpx.ReadError("private transport details")
                yield

        self.transport(lambda request: httpx.Response(200, stream=BrokenStream(),
                       headers={"Content-Type": "text/event-stream"}))
        with self.assertRaises(ProviderError) as failure:
            next(self.ai.stream_tool_turn([], []))
        self.assertEqual(failure.exception.code, "transport")
        self.assertNotIn("private", str(failure.exception))

    def test_unavailable_model_and_missing_key_have_distinct_codes(self):
        self.transport(lambda request: httpx.Response(404, json={"error": {"message": "private name"}}))
        with self.assertRaises(ProviderError) as failure:
            self.ai.tool_turn([], [])
        self.assertEqual(failure.exception.code, "model_unavailable")
        self.assertFalse(failure.exception.retryable)
        with patch.dict("os.environ", {}, clear=True):
            no_key = OpenRouterProvider()
        self.addCleanup(no_key.close)
        with self.assertRaises(ProviderError) as failure:
            no_key.tool_turn([], [])
        self.assertEqual(failure.exception.code, "no_key")

    def test_structured_bad_request_identifies_unavailable_model_without_leaking_details(self):
        for code in ("model_not_found", "unsupported_tools"):
            self.transport(lambda request: httpx.Response(400, json={
                "error": {"code": code, "message": "private provider details"}
            }))
            for streaming in (False, True):
                with self.subTest(code=code, streaming=streaming):
                    with self.assertRaises(ProviderError) as failure:
                        if streaming:
                            next(self.ai.stream_tool_turn([], []))
                        else:
                            self.ai.tool_turn([], [])
                    self.assertEqual(failure.exception.code, "model_unavailable")
                    self.assertFalse(failure.exception.retryable)
                    self.assertNotIn("private", str(failure.exception))

    def test_oversized_bad_request_body_stops_without_reading_tail(self):
        reached_tail = []

        class LongError(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * (32 * 1024)
                reached_tail.append(True)

        self.transport(lambda request: httpx.Response(400, stream=LongError()))
        with self.assertRaises(ProviderError) as failure:
            self.ai.tool_turn([], [])
        self.assertEqual(failure.exception.code, "provider_error")
        self.assertEqual(reached_tail, [])

    def test_non_streaming_and_streaming_replies_share_semantic_byte_limit(self):
        text = "я" * 512
        for streaming in (False, True):
            if streaming:
                frame = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
                self.transport(lambda request: httpx.Response(200, text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n"))
            else:
                self.transport(lambda request: httpx.Response(200, json={"choices": [
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": text}}
                ]}))
            with self.subTest(streaming=streaming):
                with self.assertRaises(ProviderError) as failure:
                    if streaming:
                        next(self.ai.stream_tool_turn([], [], max_response_bytes=64))
                    else:
                        self.ai.tool_turn([], [], max_response_bytes=64)
                self.assertEqual(failure.exception.code, "context_limit")

    def test_overlong_provider_response_stops_before_reading_tail(self):
        reached_tail = []

        class LongStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * (600 * 1024)
                reached_tail.append(True)

        self.transport(lambda request: httpx.Response(200, stream=LongStream(),
                       headers={"Content-Type": "text/event-stream"}))
        for streaming in (False, True):
            with self.subTest(streaming=streaming), self.assertRaises(ProviderError) as failure:
                if streaming:
                    next(self.ai.stream_tool_turn([], []))
                else:
                    self.ai.tool_turn([], [])
            self.assertEqual(failure.exception.code, "context_limit")
        self.assertEqual(reached_tail, [])

    def test_invalid_provider_json_is_classified(self):
        self.transport(lambda request: httpx.Response(200, text="{", headers={"Content-Type": "application/json"}))
        with self.assertRaises(ProviderError) as failure:
            self.ai.tool_turn([], [])
        self.assertEqual(failure.exception.code, "invalid_frame")

    def test_embedding_budget_disables_hidden_retries_only_for_bounded_call(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(429, json={"error": {"message": "private"}})

        self.transport(handler)
        with self.assertRaises(ProviderError) as failure:
            self.ai.embed(["query"], input_type="query", timeout=0.5)
        self.assertEqual(failure.exception.code, "rate_limit")
        request, = requests
        self.assertTrue(all(0 < value <= 0.5 for value in request.extensions["timeout"].values()))

    def test_truncated_answer_is_not_returned_as_complete(self):
        self.transport(lambda request: httpx.Response(200, json={"choices": [
            {"finish_reason": "length", "message": {"role": "assistant", "content": "Only half an answer"}}
        ]}))
        with self.assertRaisesRegex(ProviderError, "did not finish"):
            self.ai.answer("question", ["text"])

    def test_repeated_stream_role_can_be_sent_back_after_tool_call(self):
        def handler(request):
            chunks = []
            for delta, reason in [
                ({"role": "assistant", "tool_calls": [{"index": 0, "id": "t1", "type": "function",
                    "function": {"name": "get_tasks", "arguments": "{"}}]}, None),
                ({"role": "assistant", "tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}, None),
                ({}, "tool_calls"),
            ]:
                chunk = {"id": "stream1", "model": "test", "created": 1, "object": "chat.completion.chunk",
                         "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                chunks.append("data: " + json.dumps(chunk))
            content = "\n\n".join([*chunks, "data: [DONE]", ""])
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=content)

        self.transport(handler)
        with self.assertRaises(StopIteration) as end:
            next(self.ai.stream_tool_turn([], []))
        reply = end.exception.value
        self.assertEqual(reply["role"], "assistant")
        self.assertEqual(reply["tool_calls"], [{"id": "t1", "type": "function",
                                                "function": {"name": "get_tasks", "arguments": "{}"}}])
