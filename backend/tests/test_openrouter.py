import asyncio
import json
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
        class StalledStream(httpx.SyncByteStream, httpx.AsyncByteStream):
            closed = False

            def __iter__(self):
                sleep(0.5)
                yield b"data: [DONE]\n\n"

            async def __aiter__(self):
                await asyncio.sleep(0.5)
                yield b"data: [DONE]\n\n"

            def close(self):
                self.closed = True

            async def aclose(self):
                self.closed = True

        stream = StalledStream()
        self.transport(lambda request: httpx.Response(200, stream=stream,
                       headers={"Content-Type": "text/event-stream"}))
        started = monotonic()
        with self.assertRaises(ProviderError) as failure:
            next(self.ai.stream_tool_turn([], [], timeout=0.075))
        self.assertEqual(failure.exception.code, "timeout")
        self.assertTrue(stream.closed)
        self.assertLess(monotonic() - started, 0.35)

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

    def test_overlong_provider_response_stops_before_reading_tail(self):
        class LongStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * (600 * 1024)
                raise AssertionError("overlong response consumed more bytes")

        self.transport(lambda request: httpx.Response(200, stream=LongStream(),
                       headers={"Content-Type": "text/event-stream"}))
        for streaming in (False, True):
            with self.subTest(streaming=streaming), self.assertRaises(ProviderError) as failure:
                if streaming:
                    next(self.ai.stream_tool_turn([], []))
                else:
                    self.ai.tool_turn([], [])
            self.assertEqual(failure.exception.code, "context_limit")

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
