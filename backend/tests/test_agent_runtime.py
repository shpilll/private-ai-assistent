import json
import unittest

from pydantic import BaseModel, ConfigDict

from app.agent.service import agent_events, run_agent
from app.agent.tools import Tool
from app.rag.providers import ProviderError


def limits(**kwargs):
    from app.agent.limits import AgentLimits

    return AgentLimits(**kwargs)


def store(**kwargs):
    from app.agent.context import ContextStore

    return ContextStore(**kwargs)


def call(name, arguments="{}", call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class Script:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def tool_turn(self, messages, tools):
        self.requests.append((list(messages), tools))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return step

    def stream_tool_turn(self, messages, tools):
        step = self.tool_turn(messages, tools)
        for event in step.get("events", []):
            if isinstance(event, Exception):
                raise event
            yield event
        return {key: value for key, value in step.items() if key != "events"}


class EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuntimeTests(unittest.TestCase):
    def test_environment_settings_validate_and_default(self):
        config = type(limits()).from_env({"LIFEOS_AGENT_RETRIES": "0", "LIFEOS_AGENT_TIMEOUT_SECONDS": "2.5"})
        self.assertEqual((config.chat_calls, config.tool_calls, config.timeout_seconds, config.context_bytes,
                          config.tool_records, config.rag_bytes, config.message_chars, config.retries,
                          config.context_messages, config.context_ttl_seconds, config.context_sessions),
                         (6, 12, 2.5, 65_536, 50, 6_000, 8_000, 0, 16, 1_800, 64))
        for key, value in (("CHAT_CALLS", "0"), ("TOOL_RECORDS", "51"), ("RETRIES", "-1"),
                           ("TIMEOUT_SECONDS", "nan"), ("CONTEXT_SESSIONS", "1.5")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "LIFEOS_AGENT_" + key):
                type(config).from_env({"LIFEOS_AGENT_" + key: value})

    def test_retry_uses_the_same_call_budget_and_provider(self):
        first = ProviderError("retryable", code="rate_limit", retryable=True)
        model = Script(first, {"content": "ok"})
        self.assertEqual(run_agent("prompt", model, {}, limits=limits(chat_calls=2))["answer"], "ok")
        self.assertEqual(len(model.requests), 2)

        model = Script(first, {"content": "ok"})
        with self.assertRaises(ProviderError) as failure:
            run_agent("prompt", model, {}, limits=limits(chat_calls=1))
        self.assertEqual(failure.exception.code, "call_limit")
        self.assertEqual(len(model.requests), 1)

    def test_retry_is_shared_across_rounds(self):
        transient = ProviderError("retryable", code="transport", retryable=True)
        model = Script(transient, {"tool_calls": [call("missing")]}, transient, {"content": "ok"})
        with self.assertRaises(ProviderError) as failure:
            run_agent("prompt", model, {}, limits=limits(retries=1))
        self.assertEqual(failure.exception.code, "transport")
        self.assertEqual(len(model.requests), 3)

    def test_stream_retries_only_before_output_and_closes_partial_stream(self):
        transient = ProviderError("retryable", code="transport", retryable=True)
        before = Script(transient, {"content": "done", "events": [("delta", "done")]})
        self.assertEqual([kind for kind, _ in agent_events("ask", before, {}, [], stream=True)], ["delta", "result"])

        class Partial:
            calls = 0
            closed = False

            def stream_tool_turn(self, messages, tools):
                self.calls += 1
                try:
                    yield "delta", "first"
                    raise transient
                finally:
                    self.closed = True

        after = Partial()
        events = agent_events("ask", after, {}, [], stream=True)
        self.assertEqual(next(events), ("delta", "first"))
        with self.assertRaises(ProviderError):
            next(events)
        self.assertEqual(after.calls, 1)
        self.assertTrue(after.closed)

    def test_deadline_is_monotonic_and_shared_with_callbacks(self):
        clock = Clock()
        times = []

        class Model:
            def tool_turn(self, messages, tools, *, timeout):
                times.append(timeout)
                clock.now += 2
                return {"tool_calls": [call("lookup")]} if len(times) == 1 else {"content": "late"}

        def lookup(args, *, budget):
            self.assertEqual(budget.remaining_timeout(), 1)
            self.assertEqual(budget.max_tool_records, 50)
            self.assertGreater(budget.remaining_context_bytes, 0)
            return []

        with self.assertRaises(ProviderError) as failure:
            run_agent("prompt", Model(), {"lookup": Tool("Look up", EmptyArgs, lookup)},
                      limits=limits(timeout_seconds=3), clock=clock)
        self.assertEqual(failure.exception.code, "timeout")
        self.assertEqual(times, [3, 1])

    def test_tool_batch_over_budget_is_rejected_before_execution(self):
        ran = []
        model = Script({"tool_calls": [call("lookup"), call("lookup", call_id="call-2")]})
        with self.assertRaises(ProviderError) as failure:
            run_agent("prompt", model, {"lookup": Tool("Look up", EmptyArgs, ran.append)},
                      limits=limits(tool_calls=1))
        self.assertEqual(failure.exception.code, "tool_limit")
        self.assertEqual(ran, [])

    def test_invalid_provider_frames_are_rejected_without_tool_execution(self):
        ran = []
        tools = {"lookup": Tool("Look up", EmptyArgs, ran.append)}
        for frame in (None, {"role": "system", "content": "yes"}, {"content": ""},
                      {"tool_calls": [call("lookup"), call("lookup")]},
                      {"tool_calls": [call("lookup"), {"function": "wrong"}]},
                      {"tool_calls": "wrong"}, {"content": "\ud800"}):
            with self.subTest(frame=frame), self.assertRaises(ProviderError) as failure:
                run_agent("prompt", Script(frame), tools)
            self.assertEqual(failure.exception.code, "invalid_frame")
        self.assertEqual(ran, [])

    def test_context_limit_includes_schema_history_and_assistant_output(self):
        for model, tools, history in (
            (Script({"content": "ok"}), {"tool": Tool("x" * 2_000, EmptyArgs, list)}, []),
            (Script({"content": "ok"}), {}, [{"role": "user", "content": "я" * 1_000}]),
            (Script({"content": "я" * 1_000}), {}, []),
            (Script({"tool_calls": [call("lookup", "[" * 2_000)]}), {}, []),
        ):
            with self.subTest(tools=bool(tools), history=bool(history)), self.assertRaises(ProviderError) as failure:
                list(agent_events("prompt", model, tools, history, limits=limits(context_bytes=1_500)))
            self.assertEqual(failure.exception.code, "context_limit")
            if tools or history:
                self.assertEqual(model.requests, [])

    def test_stream_rejects_oversized_delta_before_emitting_it(self):
        model = Script({"content": "large", "events": [("delta", "я" * 1_000)]})
        with self.assertRaises(ProviderError) as failure:
            next(agent_events("ask", model, {}, [], stream=True, limits=limits(context_bytes=1_500)))
        self.assertEqual(failure.exception.code, "context_limit")

    def test_streamed_bytes_not_in_final_frames_are_charged_across_rounds(self):
        model = Script({"tool_calls": [call("missing")], "events": [("delta", "я" * 1500)]},
                       {"content": "small", "events": [("delta", "ы" * 1500)]})
        events = agent_events("ask", model, {}, [], stream=True, limits=limits(context_bytes=4096))
        self.assertEqual(next(events), ("delta", "я" * 1500))
        with self.assertRaises(ProviderError) as failure:
            next(events)
        self.assertEqual(failure.exception.code, "context_limit")
        self.assertEqual(len(model.requests), 2)

    def test_stream_and_final_text_share_the_same_byte_charge(self):
        for content, deltas in (("ёж" * 800, ["ёж" * 800]),
                                ("wide gap " * 350, ["wide", "gap"] * 350),
                                ('x"' * 1000, ['x"' * 1000])):
            with self.subTest(deltas=len(deltas)):
                model = Script({"content": content, "events": [("delta", delta) for delta in deltas]})
                events = list(agent_events("ask", model, {}, [], stream=True, limits=limits(context_bytes=4096),
                                           system="short"))
                self.assertEqual(events[-1], ("result", {"answer": content, "tools": [], "confirmations": []}))

    def test_message_limit_fails_before_request(self):
        model = Script({"content": "ok"})
        with self.assertRaises(ProviderError) as failure:
            run_agent("abcd", model, {}, limits=limits(message_chars=3))
        self.assertEqual(failure.exception.code, "message_limit")
        self.assertEqual(model.requests, [])

    def test_result_records_and_rag_utf8_bytes_are_bounded_across_calls(self):
        budgets = []

        def retrieve(args, *, budget):
            budgets.append(budget.remaining_rag_bytes)
            return [{"text": "ёж"}, {"text": "сад"}, {"text": "third"}]

        model = Script({"tool_calls": [call("search_knowledge"), call("search_knowledge", call_id="call-2")]},
                       {"content": "done"})
        result = run_agent("ask", model, {"search_knowledge": Tool("Search", EmptyArgs, retrieve)},
                           limits=limits(tool_records=1, rag_bytes=6))
        self.assertEqual(result["tools"], [{"name": "search_knowledge", "result": [{"text": "ёж"}]},
                                           {"name": "search_knowledge", "result": [{"text": "ё"}]}])
        self.assertEqual(budgets, [6, 2])
        self.assertEqual([json.loads(m["content"])["result"] for m in model.requests[-1][0] if m["role"] == "tool"],
                         [[{"text": "ёж"}], [{"text": "ё"}]])

    def test_safe_metrics_exclude_inputs_and_provider_errors(self):
        model = Script(ProviderError("secret provider payload", code="provider_error"))
        with self.assertLogs("app.agent.service", level="INFO") as logs, self.assertRaises(ProviderError):
            run_agent("secret prompt", model, {})
        entry = logs.records[0]
        self.assertEqual((entry.outcome, entry.chat_calls, entry.tool_calls), ("provider_error", 1, 0))
        self.assertGreaterEqual(entry.elapsed_seconds, 0)
        self.assertNotIn("secret", logs.output[0])


class TemporaryContextTests(unittest.TestCase):
    def test_successful_text_pairs_are_isolated_and_snapshots_cannot_mutate_store(self):
        context = store()
        snapshot = context.begin("chat-a")
        self.assertTrue(context.append(snapshot, "ask", "reply"))
        messages = context.begin("chat-a").messages
        self.assertEqual(messages, [{"role": "user", "content": "ask"}, {"role": "assistant", "content": "reply"}])
        messages[0]["content"] = "tampered"
        self.assertEqual(context.begin("chat-a").messages[0]["content"], "ask")
        self.assertEqual(context.begin("chat-b").messages, [])
        self.assertEqual(store().begin("chat-a").messages, [])
        self.assertFalse(store().append(snapshot, "ask", "reply"))
        self.assertFalse(context.append(snapshot, "ask", " "))

    def test_clear_invalidates_in_flight_snapshot_even_after_new_begin(self):
        context = store()
        before = context.begin("chat")
        self.assertTrue(context.clear("chat"))
        after = context.begin("chat")
        self.assertFalse(context.append(before, "old", "late"))
        self.assertTrue(context.append(after, "new", "fresh"))
        self.assertEqual([m["content"] for m in context.begin("chat").messages], ["new", "fresh"])

    def test_expiry_invalidates_in_flight_snapshot_at_ttl_boundary(self):
        clock = Clock()
        context = store(limits=limits(context_ttl_seconds=3), clock=clock)
        before = context.begin("chat")
        clock.now = 3
        self.assertFalse(context.append(before, "ask", "late"))
        self.assertEqual(context.begin("chat").messages, [])

    def test_eviction_is_lru_and_invalidates_evicted_generation(self):
        context = store(limits=limits(context_sessions=2))
        first = context.begin("first")
        second = context.begin("second")
        context.begin("first")
        context.begin("third")
        self.assertTrue(context.append(first, "ask", "kept"))
        self.assertFalse(context.append(second, "ask", "evicted"))

    def test_context_caps_keep_whole_pairs_and_valid_utf8(self):
        context = store(limits=limits(context_messages=3, context_bytes=12))
        snapshot = context.begin("chat")
        self.assertTrue(context.append(snapshot, "hi", "yes"))
        self.assertTrue(context.append(snapshot, "ёжёжёж", "🦔🦔🦔"))
        messages = context.begin("chat").messages
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertTrue(all(m["content"] for m in messages))
        self.assertLessEqual(sum(len(m["content"].encode()) for m in messages), 12)

    def test_message_and_byte_caps_independently_evict_oldest_whole_turn(self):
        for config in (limits(context_messages=2), limits(context_bytes=10)):
            with self.subTest(config=config):
                context = store(limits=config)
                token = context.begin("chat")
                self.assertTrue(context.append(token, "first", "reply"))
                self.assertTrue(context.append(token, "last", "answer"))
                self.assertEqual([m["content"] for m in context.begin("chat").messages], ["last", "answer"])
