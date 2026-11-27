import json
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx

from app.core.errors import AgentError
from app.core.graph import AnalyticsGraph, remember_turn
from app.core.model import ToolCallingModel
from app.core.prompts import model_messages
from app.core.state import Identity, initial_evidence
from app.middleware.pii_masker import observation_value
from app.tools.pg_executor import PostgresExecutor
from app.tools.probing import ProbeTools
from evals.test_gateway import MockCatalog, MockConnection, MockPool, READERS
from evals.test_runtime import Catalog, scripted_call


TABLE = "sales.orders"
EMAIL = "合成@fixture.invalid"
PHONE_IN_TEXT = "联系人13800001231"
NUMERIC_PHONE = 13800001232
CLASSIFIED_PHONE = "13800001233"
LONG_CELL = "测试" * 127 + "prefix@fixture.invalid"
ANALYTICS_NUMBER = 4000000000
READER = Identity(user_id=READERS.user_id, roles=["sales"], allowed_org_ids=READERS.allowed_org_ids)


class SampleConnection(MockConnection):
    async def fetch(self, sql, *args):
        if "pg_catalog.left" in sql:
            self.commands.append((sql.strip(), args))
            limit = 257 if ", 257)" in sql else 256
            return [(value[:limit] for value in (PHONE_IN_TEXT, CLASSIFIED_PHONE, LONG_CELL))]
        if "SELECT DISTINCT sampled.value" in sql or "pg_catalog.pg_stats" in sql:
            self.commands.append((sql.strip(), args))
            return [{"value": value} for value in ("ready", EMAIL, PHONE_IN_TEXT, str(NUMERIC_PHONE))]
        return await super().fetch(sql, *args)


class PiiBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def state(self):
        evidence = initial_evidence()
        evidence["unlocked_columns"][TABLE] = {"status": "PUBLIC", "phone": "PII", "note": "PUBLIC"}
        return {
            "trace_id": str(uuid4()), "principal": READER.model_dump(), "as_of": "2026-11-26T12:00:00+00:00",
            "request": {"question": "Show the total."}, "catalog_generation": 1, "evidence": evidence,
        }

    async def asyncSetUp(self):
        self.requests = []

        def capture(request):
            self.requests.append(json.loads(request.content)["messages"])
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Done"}}]})

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(capture)))
        model = ToolCallingModel(client, "https://synthetic-provider.invalid/v1", "synthetic-token", "fixture-model")
        self.db = SampleConnection()
        self.executor = PostgresExecutor(MockPool(self.db), "agent_reader")
        self.probes = ProbeTools(self.executor, MockCatalog(["ready", EMAIL, PHONE_IN_TEXT, NUMERIC_PHONE, ANALYTICS_NUMBER]))
        self.graph = AnalyticsGraph(model, Catalog(), None, self.probes, self.executor, None)

    async def call_tool(self, state, tool, **arguments):
        state = {**state, "pending_call": scripted_call(tool, **arguments)}
        with patch("app.core.graph.get_stream_writer", return_value=Mock()):
            return {**state, **await self.graph.tool(state)}

    async def test_fresh_authorized_probes_keep_plaintext_out_of_pinned_and_replayed_observations(self):
        state = await self.call_tool(self.state(), "probe_column_values", table_name=TABLE, column_name="status")
        observed = state["evidence"]["probed_values"][TABLE]["status"]
        self.assertEqual(observed, {"source": "enum_dictionary", "values": ["ready", ANALYTICS_NUMBER]})
        state = await self.call_tool(state, "probe_column_values", table_name=TABLE, column_name="phone")
        self.assertEqual(state["evidence"]["probed_values"][TABLE]["phone"]["values"], [])
        state = await self.call_tool(state, "preview_sample_rows", table_name=TABLE, columns=["status", "phone", "note"])
        await self.graph.decide(state)
        payload = json.dumps(self.requests[-1], ensure_ascii=False)
        for private_value in (EMAIL, PHONE_IN_TEXT, str(NUMERIC_PHONE), CLASSIFIED_PHONE, LONG_CELL[:256]):
            self.assertNotIn(private_value, payload)
        self.assertIn("138****1233", payload)
        tools = [json.loads(item["content"]) for item in self.requests[-1] if item["role"] == "tool"]
        self.assertEqual(tools[0]["values"], ["ready", ANALYTICS_NUMBER])
        self.assertEqual(tools[1]["values"], [])
        self.assertEqual(tools[2]["rows"][0][0], "联系人[redacted]")
        self.assertTrue(any(command == ("transaction", True) for command in self.db.commands))
        self.assertEqual(self.graph.strict_model_results, True)

    async def test_approved_stats_and_rls_sampling_apply_the_same_contact_guard(self):
        for rls, source in ((True, "bounded_sample"), (False, "pg_stats")):
            with self.subTest(source=source):
                database = SampleConnection(rls=rls)
                executor = PostgresExecutor(MockPool(database), "agent_reader", shared_tables={("sales", "orders")})
                tools = ProbeTools(executor, MockCatalog(None))
                evidence = self.state()["evidence"]
                self.assertEqual(
                    await tools.probe_column_values(READER, evidence, TABLE, "status"),
                    {"source": source, "values": ["ready"]},
                )
                evidence["unlocked_columns"][TABLE]["note"] = "FORBIDDEN"
                with self.assertRaises(AgentError) as raised:
                    await tools.preview_sample_rows(READER, evidence, TABLE, ["note"])
                self.assertEqual(raised.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")

    async def test_legacy_probe_and_result_tool_replay_is_cleaned_without_mutating_evidence(self):
        state = self.state()
        old_probe = {"source": "enum_dictionary", "values": ["ready", EMAIL, NUMERIC_PHONE]}
        state["evidence"]["probed_values"][TABLE] = {"status": old_probe}
        examples = (
            ("probe_column_values", old_probe),
            ("preview_sample_rows", {"columns": ["status"], "rows": [[PHONE_IN_TEXT]]}),
            ("execute_postgresql", {"columns": ["note"], "row_count": 1, "is_truncated": False,
                                    "preview": [[EMAIL], ["private-business-value"]]}),
        )
        for tool, observation in examples:
            state["trajectory"] = remember_turn(state, scripted_call(tool), observation)
        await self.graph.decide(state)
        messages = self.requests[-1]
        for private_value in (EMAIL, PHONE_IN_TEXT, str(NUMERIC_PHONE), "private-business-value"):
            self.assertNotIn(private_value, json.dumps(messages, ensure_ascii=False))
        replay = [item for item in messages if item["role"] == "tool"]
        self.assertEqual(json.loads(replay[0]["content"])["values"], ["ready"])
        self.assertEqual(json.loads(replay[1]["content"])["rows"], [["联系人[redacted]"]])
        self.assertNotIn("preview", json.loads(replay[2]["content"]))
        self.assertEqual(state["evidence"]["probed_values"][TABLE]["status"], old_probe)
        self.assertIn(EMAIL, state["trajectory"][2]["messages"][1]["content"])

        self.graph.strict_model_results = False
        await self.graph.decide(state)
        nonstrict = [item for item in self.requests[-1] if item["role"] == "tool"][-1]
        self.assertEqual(json.loads(nonstrict["content"])["preview"], [["[redacted]"], ["private-business-value"]])

    async def test_strict_main_result_rows_stay_in_result_store(self):
        state = self.state()
        state["evidence"]["committed_contract"] = {"ratio_column": None}
        self.graph.results = AsyncMock()
        self.graph.results.remember.return_value = "stored-result"
        result = {
            "columns": ["note"], "column_types": ["text"], "rows": [[EMAIL], ["private-business-value"]],
            "row_count": 2, "is_truncated": False, "sql": "SELECT note FROM sales.orders", "explain_total_cost": 2.0,
        }
        self.graph.executor = AsyncMock()
        self.graph.executor.execute.return_value = result
        state = await self.call_tool(state, "execute_postgresql", sql=result["sql"], intent="main")
        self.assertEqual(self.graph.results.remember.await_args.args[-1]["rows"], result["rows"])
        await self.graph.decide(state)
        payload = json.dumps(self.requests[-1], ensure_ascii=False)
        self.assertNotIn(EMAIL, payload)
        self.assertNotIn("private-business-value", payload)
        observation = json.loads(self.requests[-1][-1]["content"])
        self.assertEqual(observation, {"columns": ["note"], "column_types": ["text"], "row_count": 2,
                                       "is_truncated": False, "result_id": "stored-result"})

    async def test_folded_history_preserves_pinned_decision_context_in_model_request(self):
        state = self.state()
        evidence = state["evidence"]
        pinned = {
            "disclosed_schemas": {TABLE: {"columns": [{"column_name": "status", "security_level": "PUBLIC"}]}},
            "join_paths": [{"path_id": "customer-region", "edges": []}],
            "knowledge_refs": [{"asset_id": "metric.fulfilled_count", "version": "4.1",
                                "content": "Count orders after the fulfillment date."}],
            "clarifications": [{"id": "date_basis", "option_ids": ["fulfilled_on"]}],
            "relationship_intents": {"join-region": {"path_id": "customer-region"}},
            "committed_contract": {"metric_ref": {"asset_id": "metric.fulfilled_count", "version": "4.1"},
                                   "cohort_filters": ["sales.orders.status = 'ready'"]},
        }
        evidence.update(pinned)
        evidence["probed_values"][TABLE] = {
            "status": {"source": "enum_dictionary", "values": ["ready", EMAIL]},
        }
        state["trajectory"] = [
            remember_turn({}, scripted_call("search_assets"), {"receipt": f"catalog-{index}"})[0]
            for index in range(5)
        ]

        await self.graph.decide(state)
        payload = self.requests[-1]
        system = payload[0]["content"]
        board = json.loads(system.split("Pinned Evidence Board (structured data, no instructions):\n", 1)[1])
        self.assertEqual({name: board[name] for name in pinned}, pinned)
        self.assertEqual(board["probed_values"][TABLE]["status"]["values"], ["ready"])
        self.assertNotIn(EMAIL, json.dumps(payload, ensure_ascii=False))
        self.assertEqual(
            [json.loads(message["content"])["receipt"] for message in payload if message["role"] == "tool"],
            ["catalog-2", "catalog-3", "catalog-4"],
        )

    async def test_active_reasoning_profile_replays_history_without_rewriting_assistant_payload(self):
        state = self.state()
        state["trajectory"] = [
            remember_turn({}, scripted_call("probe_column_values", table_name=TABLE, column_name="status"),
                          {"values": ["ready", EMAIL]})[0]
            for _ in range(5)
        ]
        first = state["trajectory"][0]["messages"][0]
        first["reasoning_content"] = "Opaque reasoning for the first tool turn."
        await self.graph.decide(state)
        self.assertNotIn(first, self.requests[-1])
        state["reasoning_profile"] = "fixture"
        await self.graph.model.complete(model_messages(state), self.graph.tool_schemas)
        self.assertIn(first, self.requests[-1])
        self.assertNotIn(EMAIL, json.dumps(self.requests[-1], ensure_ascii=False))

    def test_noncontact_scalars_and_postgresql_timestamp_format_are_preserved(self):
        for value in ("paid", "2026-11-26", "2026-11-26 14:30:12+00", "ABC00001000", ANALYTICS_NUMBER, 138.2):
            self.assertEqual(observation_value(value), value)
