from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import Response
import httpx

from app import latency
from app.agent import routes
from app.agent.service import agent_events
from app.agent.tools import Tool
from app.rag.providers import ProviderError
from app.telegram.client import BackendClient, BackendUnavailable
from test_agent_runtime import Script, EmptyArgs, call


class AgentLatencyTests(unittest.IsolatedAsyncioTestCase):
    def test_retry_tool_and_final_answer(self):
        for args, expected in [('{}', (3, 1)), ('{"unknown":1}', (2, 0))]:
            model = Script(ProviderError("busy", code="rate_limit", retryable=True),
                           {"tool_calls": [call("get_tasks", args)]}, {"content": "ok"})
            tools = {"get_tasks": Tool("read", EmptyArgs, lambda args, budget: [])}
            with latency.capture(0) as timing:
                list(agent_events("secret", model, tools, [], mode="auto", clean=lambda value, **kw: value))
            row = timing.summary(1)
            self.assertEqual((row["llm_count"], row["tool_count"]), expected)

    def test_route_scope_and_legacy(self):
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        data = routes.AgentRunRequest(message="secret", mode="auto")

        def turn(*args, **kwargs):
            latency.record('llm', 123)
            yield "result", {"status": "error"}

        with patch.object(routes, 'advanced_turn', side_effect=turn):
            response = Response()
            self.assertEqual(routes.run(data, request, response, None), {"status": "error"})
            self.assertEqual(response.headers['X-LifeOS-Timing'], '1,123,1,0,0')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with patch.object(routes, 'advanced_turn', return_value=iter([])):
            response = Response()
            routes.run(data, request, response, None)
            self.assertEqual(response.headers['X-LifeOS-Timing'], '1,0,0,0,0')
        request.app.state.ai = SimpleNamespace(embeddings=None, tool_caller=None)
        request.app.state.engine = None
        with patch.object(routes, 'registry'), patch.object(routes, 'run_agent'):
            response = Response()
            routes.run(routes.AgentRunRequest(message="secret"), request, response, None)
            self.assertNotIn('X-LifeOS-Timing', response.headers)

    async def test_optional_header_and_lost_response(self):
        def reply(request):
            if value == 'lost':
                raise httpx.ReadTimeout("secret")
            headers = {} if value is None else {'X-LifeOS-Timing': value}
            return httpx.Response(200, headers=headers, json={'status': 'answer'})

        client = BackendClient('http://api', 'fixture', transport=httpx.MockTransport(reply))
        self.addAsyncCleanup(client.close)
        for value in (None, 'secret', '2,0,0,0,0', '1,-2,3,4,0', '1,' + '1'*19 + ',0,0,0', 'lost', '1,2000000,2,0,0'):
            with latency.capture(0) as timing:
                if value == 'lost':
                    with self.assertRaises(BackendUnavailable):
                        await client.assistant('secret', mode='auto')
                else:
                    response = await client.assistant('secret', mode='auto')
                    self.assertEqual(response.json(), {'status': 'answer'})
            row = timing.summary(1)
            expected = (2, 2, 0) if value == '1,2000000,2,0,0' else (None, None, None)
            self.assertEqual((row['llm_ms'], row['llm_count'], row['tool_count']), expected)
