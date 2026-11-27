import asyncio
import json
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

import httpx

from app.core.errors import AgentError
from app.core.graph import remember_turn
from app.core.model import ToolCallingModel


CALL = {"id": "response-call", "type": "function", "function": {"name": "inspect_table_schema", "arguments": "{}"}}
MESSAGES = [{"role": "user", "content": "synthetic private prompt"}]
TOOLS = [{"type": "function", "function": {"name": "inspect_table_schema"}}]


def completion(message, **choice_fields):
    return httpx.Response(200, json={"choices": [{"message": message, **choice_fields}]})


class ModelClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []

    def client(self, *responses):
        responses = iter(responses)

        def handle(request):
            self.requests.append(request)
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    def model(self, client):
        return ToolCallingModel(client, "https://provider.example.test/v1/", "synthetic-test-key", "fixture-model")

    async def test_rate_limit_retries_identical_payload_after_retry_after(self):
        attempts = []
        async with self.client(httpx.Response(429, headers={"Retry-After": "1"}), completion({"tool_calls": [CALL]})) as client:
            with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock) as pause:
                model = self.model(client)
                model.on_attempt = attempts.append
                result = await model.complete(MESSAGES, TOOLS)
        self.assertEqual(result, {"id": "response-call", "name": "inspect_table_schema", "arguments": "{}"})
        pause.assert_awaited_once_with(1.0)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0].content, self.requests[1].content)
        self.assertEqual(str(self.requests[0].url), "https://provider.example.test/v1/chat/completions")
        self.assertEqual(self.requests[0].headers["authorization"], "Bearer synthetic-test-key")
        self.assertEqual(json.loads(self.requests[0].content), {
            "model": "fixture-model", "messages": MESSAGES, "tools": TOOLS, "stream": False,
        })
        self.assertEqual([(item.attempt, item.http_status, item.outcome, item.scheduled_retry_ms) for item in attempts],
                         [(1, 429, "http_status", 1000), (2, 200, "success", None)])
        self.assertTrue(all(item.elapsed_ms >= 0 for item in attempts))

    async def test_cancelled_request_records_partial_wait_without_retry(self):
        started, waiting = asyncio.Event(), asyncio.Event()
        attempts = []

        async def handle(request):
            started.set()
            await waiting.wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            model = self.model(client)
            model.on_attempt = attempts.append
            task = asyncio.create_task(model.complete(MESSAGES, TOOLS))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        [attempt] = attempts
        self.assertEqual((attempt.attempt, attempt.http_status, attempt.outcome, attempt.scheduled_retry_ms),
                         (1, None, "cancelled", None))

    async def test_ecnu_compatible_tool_call_and_followup_use_only_documented_request_fields(self):
        tool = {
            "type": "function",
            "function": {
                "name": "inspect_table_schema", "description": "Read the disclosed fields of a table.",
                "parameters": {"type": "object", "properties": {"table_name": {"type": "string"}},
                               "required": ["table_name"]},
            },
        }
        messages = [
            {"role": "system", "content": "Use one tool at a time."},
            {"role": "user", "content": "订单有哪些可见字段？"},
        ]
        arguments = '{"table_name":"sales.orders"}'
        call = {"id": "chatcmpl-tool-synthetic-one", "type": "function",
                "function": {"name": "inspect_table_schema", "arguments": arguments}}
        observation = {"columns": ["order_id", "created_at"]}
        transcript = [
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(observation, separators=(",", ":"))},
        ]

        def handle(request):
            self.requests.append(request)
            self.assertEqual(str(request.url), "https://chat.ecnu.edu.cn/open/api/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer campus-test-key")
            self.assertEqual(request.headers["content-type"], "application/json")
            is_first = len(self.requests) == 1
            self.assertEqual(json.loads(request.content), {
                "model": "ecnu-plus", "messages": messages if is_first else [*messages, *transcript],
                "tools": [tool], "stream": False,
            })
            assistant = (
                {"role": "assistant", "content": None, "tool_calls": [call]}
                if is_first else {"role": "assistant", "content": "已读取公开字段。", "tool_calls": []}
            )
            return httpx.Response(200, json={
                "id": "chat-synthetic", "object": "chat.completion", "created": 1_732_677_065, "model": "fixture-backend",
                "choices": [{"index": 0, "message": assistant, "logprobs": None,
                             "finish_reason": "tool_calls" if is_first else "stop", "stop_reason": None}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            model = ToolCallingModel(client, "https://chat.ecnu.edu.cn/open/api/v1", "campus-test-key", "ecnu-plus")
            action = await model.complete(messages, [tool])
            self.assertEqual(action, {"id": call["id"], "name": "inspect_table_schema", "arguments": arguments})
            turn = remember_turn({}, action, observation)[0]["messages"]
            result = await model.complete([*messages, *turn], [tool])
        self.assertEqual(result, {"content": "已读取公开字段。"})
        self.assertEqual(len(self.requests), 2)

    async def test_optional_provider_parameters_are_emitted_only_when_configured(self):
        for options, expected in (
            ({"temperature": 0}, {"temperature": 0}),
            ({"max_tokens": 768}, {"max_tokens": 768}),
            ({"thinking": "disabled"}, {"thinking": {"type": "disabled"}}),
            ({"reasoning_effort": "provider-effort"}, {"reasoning_effort": "provider-effort"}),
        ):
            with self.subTest(options=options):
                async with self.client(completion({"content": "Ready."})) as client:
                    model = ToolCallingModel(client, "https://model-host.example.test/api/openai",
                                             "test-key", "tenant-deployment", **options)
                    await model.complete(MESSAGES, TOOLS)
                request = self.requests[-1]
                self.assertEqual(str(request.url), "https://model-host.example.test/api/openai/chat/completions")
                self.assertEqual(json.loads(request.content), {
                    "model": "tenant-deployment", "messages": MESSAGES, "tools": TOOLS, "stream": False, **expected,
                })

    async def test_configured_thinking_preserves_tool_reasoning_and_drops_final_reasoning(self):
        reasoning = "  合成内容\n" + "x" * 1500 + "  "
        action_message = {"role": "assistant", "content": None, "tool_calls": [CALL], "reasoning_content": reasoning}
        final_message = {"role": "assistant", "content": "Ready.", "reasoning_content": "private final reasoning"}
        async with self.client(completion(action_message), completion(final_message)) as client:
            model = ToolCallingModel(client, "https://chat.ecnu.edu.cn/open/api/v1", "fixture-key", "ecnu-plus",
                                     thinking="enabled", reasoning_effort="xhigh")
            action = await model.complete(MESSAGES, TOOLS)
            self.assertEqual(action, {"id": CALL["id"], "name": "inspect_table_schema", "arguments": "{}",
                                      "reasoning_content": reasoning})
            assistant = {**action_message, "reasoning_content": action["reasoning_content"]}
            tool = {"role": "tool", "tool_call_id": action["id"], "content": "{}"}
            result = await model.complete([*MESSAGES, assistant, tool], TOOLS)
        self.assertEqual(result, {"content": "Ready."})
        first, second = (json.loads(request.content) for request in self.requests)
        self.assertEqual(first["thinking"], {"type": "enabled"})
        self.assertEqual(first["reasoning_effort"], "xhigh")
        self.assertEqual(second, {**first, "messages": [*MESSAGES, assistant, tool]})

    async def test_reasoning_profile_separates_route_model_and_settings(self):
        def config(client, endpoint="https://provider.example.test/v1", key="test-key", model="fixture-model",
                   **options):
            return ToolCallingModel(client, endpoint, key, model, **options).reasoning_profile

        async with self.client() as client:
            self.assertIsNone(config(client))
            self.assertIsNone(config(client, thinking="disabled", reasoning_effort="high"))
            enabled = config(client, thinking="enabled", reasoning_effort="high")
            self.assertIsNotNone(enabled)
            self.assertEqual(enabled, config(client, endpoint="https://provider.example.test/v1/",
                                            key="rotated", thinking="enabled", reasoning_effort="high"))
            variants = {
                config(client, endpoint="https://other.example.test/v1", thinking="enabled", reasoning_effort="high"),
                config(client, model="other-model", thinking="enabled", reasoning_effort="high"),
                config(client, thinking="enabled", reasoning_effort="low"),
                config(client, reasoning_effort="high"),
                config(client, thinking="enabled"),
            }
            self.assertEqual(len(variants), 5)
            self.assertNotIn(None, variants)
            self.assertNotIn(enabled, variants)

    async def test_default_and_disabled_modes_ignore_provider_reasoning(self):
        for options in ({}, {"thinking": "disabled"}, {"thinking": "disabled", "reasoning_effort": "low"}):
            with self.subTest(options=options):
                async with self.client(completion({"tool_calls": [CALL], "reasoning_content": "private"})) as client:
                    model = ToolCallingModel(client, "https://provider.example.test/v1", "test-key", "model", **options)
                    action = await model.complete(MESSAGES, TOOLS)
                    self.assertNotIn("reasoning_content", action)

    async def test_active_tool_reasoning_requires_text_when_present(self):
        invalid = {"tool_calls": [CALL], "reasoning_content": {"private": "private provider detail"}}
        async with self.client(
            completion(invalid), completion(invalid),
            completion({"tool_calls": [CALL]}), completion({"tool_calls": [CALL], "reasoning_content": None}),
            completion({"tool_calls": [CALL], "reasoning_content": ""}),
        ) as client:
            model = ToolCallingModel(client, "https://provider.example.test/v1", "test-key", "model",
                                     reasoning_effort="provider-effort")
            with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock):
                with self.assertLogs("app.core.model", level="WARNING") as logs, self.assertRaises(AgentError) as caught:
                    await model.complete(MESSAGES, TOOLS)
            fallback = await model.complete(MESSAGES, TOOLS)
            nullable = await model.complete(MESSAGES, TOOLS)
            empty = await model.complete(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.code, "MODEL_PROTOCOL")
        self.assertNotIn("private provider detail", str(logs.output) + str(caught.exception))
        self.assertNotIn("reasoning_content", fallback)
        self.assertNotIn("reasoning_content", nullable)
        self.assertEqual(empty["reasoning_content"], "")

    async def test_batched_calls_preserve_order_and_attach_reasoning_once(self):
        second = {"id": "knowledge-call", "type": "function", "function": {
            "name": "read_knowledge_doc", "arguments": '{"asset_ids": ["example"]}',
        }}
        expected = {"calls": [{"id": call["id"], **call["function"]} for call in (CALL, second)]}
        reasoning = "  合成推理\n"
        for thinking in ("enabled", "disabled"):
            with self.subTest(thinking=thinking):
                self.requests.clear()
                message = {"role": "assistant", "content": None, "tool_calls": [CALL, second],
                           "reasoning_content": reasoning}
                async with self.client(completion(message, finish_reason="tool_calls")) as client:
                    model = ToolCallingModel(client, "https://provider.example.test/v1", "test-key", "model",
                                             thinking=thinking)
                    result = await model.complete(MESSAGES, [*TOOLS, {"type": "function", "function": {"name": "read_knowledge_doc"}}])
                expected_reasoning = {"reasoning_content": reasoning} if thinking == "enabled" else {}
                self.assertEqual(result, {**expected, **expected_reasoning})
                self.assertEqual(len(self.requests), 1)

    async def test_accepts_a_batch_of_fourteen_calls(self):
        calls = [{**CALL, "id": f"call-{index}"} for index in range(14)]
        async with self.client(completion({"tool_calls": calls})) as client:
            result = await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(result, {"calls": [{"id": call["id"], **call["function"]} for call in calls]})

    async def test_malformed_choices_or_batches_fail_without_releasing_an_action(self):
        tool_response = {"role": "assistant", "content": None, "tool_calls": [CALL]}
        repeated_prefix = "x" * 160
        oversized = [{**CALL, "id": f"call-{index}"} for index in range(15)]
        for rejected in (
            {"choices": [{"message": tool_response}, {"message": tool_response}]},
            {"choices": [{"message": {**tool_response, "role": "tool"}}]},
            {"choices": [{"message": {**tool_response, "tool_calls": [CALL, CALL]}}]},
            {"choices": [{"message": {**tool_response, "tool_calls": [
                {**CALL, "id": repeated_prefix + suffix} for suffix in ("a", "b")
            ]}}]},
            {"choices": [{"message": {**tool_response, "tool_calls": oversized}}]},
            {"choices": [{"message": {**tool_response, "tool_calls": [CALL, {"id": "invalid", "function": {}}]}}]},
        ):
            with self.subTest(response=rejected):
                self.requests.clear()
                async with self.client(httpx.Response(200, json=rejected), httpx.Response(200, json=rejected)) as client:
                    with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock), self.assertRaises(AgentError) as caught:
                        await self.model(client).complete(MESSAGES, TOOLS)
                self.assertEqual(caught.exception.code, "MODEL_PROTOCOL")
                self.assertEqual(caught.exception.details, {"reason": "invalid_response", "attempts": 2})
                self.assertEqual(len(self.requests), 2)

    async def test_http_date_is_honored_without_retrying_before_long_rate_limit(self):
        now = 1_000_000_000
        header = format_datetime(datetime.fromtimestamp(now + 60, timezone.utc), usegmt=True)
        async with self.client(httpx.Response(429, headers={"Retry-After": header})) as client:
            with patch("app.core.model.time.time", return_value=now):
                with self.assertRaises(AgentError) as caught:
                    await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.code, "MODEL_UNAVAILABLE")
        self.assertEqual(caught.exception.details, {
            "reason": "retry_after_exceeds_budget", "http_status": 429, "attempts": 1,
        })
        self.assertEqual(len(self.requests), 1)

    async def test_permanent_http_status_is_reported_without_secrets_or_retry(self):
        async with self.client(httpx.Response(401, json={"error": {"message": "synthetic private provider body"}})) as client:
            with self.assertLogs("app.core.model", level="WARNING") as logs, self.assertRaises(AgentError) as caught:
                await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.code, "MODEL_UNAVAILABLE")
        self.assertEqual(caught.exception.details, {"reason": "http_status", "http_status": 401, "attempts": 1})
        diagnostics = str(caught.exception) + json.dumps(caught.exception.details) + str(logs.output)
        self.assertNotIn("synthetic", diagnostics)
        self.assertEqual(len(self.requests), 1)

    async def test_network_error_and_http_failure_share_a_single_retry_budget(self):
        async with self.client(httpx.ReadTimeout("synthetic private transport context"), httpx.Response(503)) as client:
            with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock) as pause:
                with self.assertRaises(AgentError) as caught:
                    await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.code, "MODEL_UNAVAILABLE")
        self.assertEqual(caught.exception.details, {"reason": "http_status", "http_status": 503, "attempts": 2})
        self.assertEqual(len(self.requests), 2)
        pause.assert_awaited_once_with(0.25)

    async def test_malformed_envelope_can_recover_once_and_does_not_become_semantic_refusal(self):
        async with self.client(completion([]), completion({"content": "No verified result."})) as client:
            with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock):
                result = await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(result, {"content": "No verified result."})
        self.assertEqual(len(self.requests), 2)

        self.requests.clear()
        invalid_call = {**CALL, "function": {**CALL["function"], "arguments": {"raw_sensitive_field": "value"}}}
        async with self.client(completion({"content": " "}), completion({"tool_calls": [invalid_call]})) as client:
            with patch("app.core.model.asyncio.sleep", new_callable=AsyncMock):
                with self.assertRaises(AgentError) as caught:
                    await self.model(client).complete(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.code, "MODEL_PROTOCOL")
        self.assertEqual(caught.exception.details, {"reason": "invalid_response", "attempts": 2})
        self.assertEqual(len(self.requests), 2)

    async def test_explicit_filtered_or_truncated_completion_is_not_retried_or_executed(self):
        for stop_reason in ("content_filter", "length"):
            with self.subTest(stop_reason=stop_reason):
                self.requests.clear()
                async with self.client(completion({"tool_calls": [CALL]}, finish_reason=stop_reason)) as client:
                    with self.assertRaises(AgentError) as caught:
                        await self.model(client).complete(MESSAGES, TOOLS)
                self.assertEqual(caught.exception.code, "MODEL_PROTOCOL")
                self.assertEqual(caught.exception.details, {"reason": stop_reason, "attempts": 1})
                self.assertEqual(len(self.requests), 1)

    async def test_provider_call_cancellation_propagates(self):
        entered = asyncio.Event()

        async def handle(request):
            self.requests.append(request)
            entered.set()
            await asyncio.Future()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            task = asyncio.create_task(self.model(client).complete(MESSAGES, TOOLS))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.requests), 1)
