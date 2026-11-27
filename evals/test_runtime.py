import hashlib
import json
import time
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from app.api.auth import OIDCVerifier
from app.api.runtime import Runtime, final_narrative
from app.core.config import Settings
from app.core.errors import AgentError
from app.core.graph import AnalyticsGraph, summary_measure_column
from app.core.grounding import METRIC_CHOICE_QUESTION_ID, metric_intent_match, shared_metric_choices
from app.core.state import Identity, JoinEdge, SemanticContract, initial_evidence
from app.main import create_app
from app.middleware.ast_checker import check_query, diagnostic_candidates
from app.middleware.tool_guard import authorize_contract, model_tools


OWNER = Identity(user_id="analyst", roles=["sales"], allowed_org_ids=["east"])
QUESTION = "What is the monthly total for this account?"
CONTRACT = {"metric_ref": None, "calculation_type": "sum", "grain": "calendar month", "numerator": None,
            "denominator": None, "time_anchor": None, "point_in_time_rule": None, "join_path": [], "cohort_filters": []}
SQL = "SELECT SUM(amount) AS total FROM public.sales"


def scripted_call(name, **arguments):
    return {"id": str(uuid4()), "name": name, "arguments": json.dumps(arguments)}


def events(response):
    return [(lines[0][7:], json.loads(lines[1][6:])) for record in response.text.strip().split("\n\n")
            if (lines := record.splitlines()) and lines[0].startswith("event: ")]


def narrative_parts(frames):
    return [body["delta"] for event, body in frames if event == "narrative_delta"]


class Script:
    def __init__(self, turns):
        self.turns = iter(turns)
        self.requests = []

    async def complete(self, messages, tools):
        self.requests.append(messages)
        return next(self.turns, {"content": "Final"})


class Catalog:
    async def list_domains_and_clusters(self, identity, **params):
        return {"domains": []}

    async def search_assets(self, identity, **params):
        return {"assets": [], "retrieval_mode": "hybrid"}

    async def has_matching_metric(self, identity, question, *, require_definition=False):
        return False

    async def inspect_table_schema(self, identity, **params):
        return {"table_name": params["table_name"], "columns": [{"column_name": "amount", "security_level": "PUBLIC"}]}


class MatchedMetricCatalog(Catalog):
    matched = {"asset_id": "metric.confirmed_volume", "version": "2"}
    unrelated = {"asset_id": "metric.legacy_total", "version": "1"}
    question = "What is the confirmed volume?"
    measure = "SUM(public.sales.amount)"

    async def search_assets(self, identity, *, original_question, **params):
        return {"assets": [{"kind": "METRIC", **self.matched, "matches_original_question": original_question == self.question}],
                "retrieval_mode": "lexical"}

    async def read_knowledge_doc(self, identity, asset_ids):
        documents = [
            {**self.matched, "asset_type": "METRIC", "title": "Confirmed volume", "intent_aliases": ["confirmed volume"],
             "calculation": {"calculation_type": "sum", "numerator": self.measure, "denominator": None}},
            {**self.unrelated, "asset_type": "METRIC", "title": "Legacy total"},
        ]
        return {"assets": [doc for doc in documents if doc["asset_id"] in asset_ids]}

    def confirmed_contract(self):
        return {**CONTRACT, "metric_ref": self.matched,
                "numerator": {"expression": self.measure, "output_column": "total"}}


class MetricConfirmationCatalog(Catalog):
    reference = {"asset_id": "metric.usage_events", "version": "2"}
    other_reference = {"asset_id": "metric.net_usage", "version": "1"}
    documents = [
        {**reference, "asset_type": "METRIC", "title": "Usage events", "summary": "Count recorded usage events.",
         "anchor_tables": ["public.sales"],
         "intent_patterns": [{"all_of": ["count", "usage"], "none_of": ["estimated"]}],
         "calculation": {"calculation_type": "count", "numerator": "COUNT(public.sales.amount)"}},
        {**other_reference, "asset_type": "METRIC", "title": "Net usage amount", "intent_aliases": ["net usage amount"],
         "anchor_tables": ["public.sales"],
         "calculation": {"calculation_type": "sum", "numerator": "SUM(public.sales.amount)"}},
    ]

    def __init__(self):
        self.intent_checks = []

    async def read_knowledge_doc(self, identity, asset_ids):
        return {"assets": [doc for doc in self.documents if doc["asset_id"] in asset_ids]}

    async def has_matching_metric(self, identity, question, *, require_definition=False):
        self.intent_checks.append((identity, question))
        return any(metric_intent_match(question, doc) is True
                   and (not require_definition or doc.get("calculation")) for doc in self.documents)


JOIN_TABLES = ["public.sales", "public.regions"]


def region_edge(role):
    return {"src_table": JOIN_TABLES[0], "src_col": f"{role}_id", "dst_table": JOIN_TABLES[1], "dst_col": "id"}


class AmbiguousCatalog(Catalog):
    async def find_join_paths(self, identity, tables):
        paths = [{"path_id": role, "tables": tables, "edges": [{
            **region_edge(role), "relation_key": role, "role_aliases": [f"{role} region"],
            "semantic_desc": f"{role} region",
        }]} for role in ("home", "ship")]
        return {"paths": paths, "ambiguous": True}

    async def inspect_table_schema(self, identity, **params):
        field_names = ["amount", "home_id", "ship_id"] if params["table_name"] == JOIN_TABLES[0] else ["id"]
        return {"table_name": params["table_name"], "columns": [
            {"column_name": name, "security_level": "PUBLIC"} for name in field_names
        ]}


SNAPSHOT_TABLES = ["public.sales", "public.versions"]
SNAPSHOT_EDGE = {"src_table": SNAPSHOT_TABLES[0], "src_col": "account", "dst_table": SNAPSHOT_TABLES[1], "dst_col": "account"}
SNAPSHOT_SQL = ("SELECT SUM(s.amount) AS total FROM public.sales s JOIN public.versions v ON s.account = v.account "
                "AND v.started <= DATE '2026-02-28' AND (v.ended IS NULL OR DATE '2026-02-28' < v.ended)")


class SnapshotCatalog(Catalog):
    async def find_join_paths(self, identity, tables):
        return {"paths": [{"path_id": "snapshot", "tables": tables, "edges": [{
            **SNAPSHOT_EDGE, "relation_key": "published-snapshot", "join_type": "INNER", "on_predicates": [],
            "snapshot_window": {"valid_from": "started", "valid_until": "ended"},
            "on_fields": [{"table_name": tables[1], "column_name": field} for field in ("started", "ended")],
        }]}], "ambiguous": False}

    async def inspect_table_schema(self, identity, **params):
        table = params["table_name"]
        fields = ("account", "amount") if table == SNAPSHOT_TABLES[0] else ("account", "started", "ended")
        return {"table_name": table, "columns": [
            {"column_name": column, "security_level": "PUBLIC"} for column in fields
        ]}


class Audit:
    def __init__(self):
        self.generation = 5
        self.records = []
        self.by_trace = {}

    @asynccontextmanager
    async def lock(self, trace):
        async def claim_slot():
            return True

        yield claim_slot

    async def catalog_generation(self):
        return self.generation

    async def terminal_record(self, trace_id, identity, generation):
        if generation != self.generation:
            return None
        return self.by_trace.get(trace_id)

    async def finish(self, trace, identity, question, payload, *, expected_generation=None):
        if trace in self.by_trace or expected_generation not in (None, self.generation):
            return False
        self.records.append(payload)
        self.by_trace[trace] = payload
        return True


class Results:
    def __init__(self):
        self.records = {}

    async def remember(self, trace, identity, generation, result):
        result_id = uuid4()
        self.records[result_id] = (identity.scope_fingerprint, result)
        return str(result_id)

    async def read(self, result_id, identity):
        scope, result = self.records[result_id]
        if scope != identity.scope_fingerprint:
            raise AgentError("RESULT_NOT_FOUND", "Result unavailable", 404)
        return result


class Verifier:
    def browser_config(self):
        return {"enabled": False}

    async def verify(self, token):
        if token == "owner":
            return OWNER
        return OWNER.model_copy(update={"allowed_org_ids": ("west",)})


class Executor:
    def __init__(self, *, error_code=None):
        self.calls = []
        self.error_code = error_code

    async def execute(self, identity, evidence, sql, intent):
        self.calls.append((identity, evidence, sql, intent))
        if self.error_code:
            raise AgentError(self.error_code, "The database rejected the query.")
        return {"columns": ["total"], "rows": [[9876543]], "row_count": 1, "is_truncated": False,
                "explain_total_cost": 2.0, "sql": sql}


class Probes:
    def __init__(self):
        self.calls = []

    async def probe_column_values(self, identity, evidence, table_name, column_name):
        self.calls.append((identity, table_name, column_name))
        return {"source": "bounded_sample", "values": [20]}


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def create_client(self, turns, *, error_code=None, catalog=None, probes=None, reasoning_profile=None,
                      on_tool_validation=None):
        self.model, self.audit, self.results, self.executor = Script(turns), Audit(), Results(), Executor(error_code=error_code)
        self.model.reasoning_profile = reasoning_profile
        catalog = catalog or Catalog()
        graph = AnalyticsGraph(self.model, catalog, catalog, probes, self.executor, self.results,
                               self.audit.catalog_generation, on_tool_validation=on_tool_validation).compile(InMemorySaver())
        app = create_app(Runtime(graph, self.results, self.audit, Verifier(), 20))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 headers={"Authorization": "Bearer owner"})

    async def test_gate_interrupt_authenticated_resume_result_and_audit(self):
        clarification = scripted_call("ask_clarification", questions=[{
            "id": "month", "prompt": "Which calendar?", "multiple": False,
            "options": [{"id": "calendar", "label": "Calendar month"}, {"id": "fiscal", "label": "Fiscal month"}],
            "recommended": ["calendar"],
        }])
        async with self.create_client([
            scripted_call("execute_postgresql", sql=SQL), scripted_call("inspect_table_schema", table_name="public.sales"),
            clarification, scripted_call("commit_query_contract", **CONTRACT), scripted_call("execute_postgresql", sql=SQL),
        ]) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertEqual(response.status_code, 200)
            first = events(response)
            event_name, info = first[-1]
            self.assertEqual(event_name, "clarification_required")
            self.assertFalse(self.executor.calls)
            self.assertIn("CONTRACT_REQUIRED", json.dumps(self.model.requests[1]))
            where = f"/api/query/{info['trace_id']}"
            self.assertEqual((await client.get(where)).json()["status"], "clarification")
            self.assertEqual((await client.post(where + "/resume", json={"answers": {"month": ["invented"]}})).status_code, 422)
            self.assertEqual((await client.get(where, headers={"Authorization": "Bearer other"})).status_code, 404)
            response = await client.post(where + "/resume", json={"answers": {"month": ["calendar"]}})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("9876543", response.text)
            names = dict(events(response))
            self.assertEqual(set(names), {"stage_progress", "data_ready", "narrative_delta", "audit_summary", "done"})
            self.assertEqual(len(self.executor.calls), 1)
            self.assertEqual(self.audit.records[0]["clarifications"][0]["option_ids"], ["calendar"])
            self.assertEqual(self.audit.records[0]["execution"]["returned_rows"], 1)
            self.assertIn("Calendar month", json.dumps(self.model.requests[3]))
            result = f"/api/results/{names['data_ready']['result_id']}"
            self.assertEqual((await client.get(result)).json(), {
                "columns": ["total"], "rows": [[9876543]], "is_truncated": False,
            })
            self.assertEqual((await client.get(result, headers={"Authorization": "Bearer other"})).status_code, 404)
            self.assertEqual((await client.get(result, headers={"Authorization": ""})).status_code, 401)

    async def test_batched_calls_run_in_order_and_replay_one_grouped_assistant_turn(self):
        table = "public.sales"
        premature_probe = scripted_call("probe_column_values", table_name=table, column_name="amount")
        unconfirmed_contract = {**CONTRACT, "grain": "quarter"}
        calls = [
            scripted_call("inspect_table_schema", table_name=table),
            scripted_call("probe_column_values", table_name=table, column_name="amount"),
            scripted_call("execute_postgresql", sql=SQL),
            scripted_call("commit_query_contract", **unconfirmed_contract),
        ]
        probes = Probes()
        validations = []
        reasoning = " fixture grouped reasoning \n roundtrip "
        async with self.create_client([
            premature_probe, {"calls": calls, "reasoning_content": reasoning},
            scripted_call("commit_query_contract", **CONTRACT),
        ], probes=probes, reasoning_profile="original-profile", on_tool_validation=validations.append) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertIn("data_ready", dict(events(response)), response.text)
            self.assertNotIn("fixture grouped reasoning", response.text)
            self.assertEqual(len(self.model.requests), 3)
            self.assertEqual(probes.calls, [(OWNER, table, "amount")])
            self.assertEqual(len(self.executor.calls), 1)
            execution = self.executor.calls[0]
            self.assertEqual(execution[1]["committed_contract"]["grain"], CONTRACT["grain"])
            self.assertEqual(execution[2:], (SQL, "main"))

        rejected_probe = self.model.requests[1][-1]
        self.assertEqual(rejected_probe["tool_call_id"], premature_probe["id"])
        self.assertEqual(json.loads(rejected_probe["content"])["error"]["code"], "UNDISCLOSED_COLUMN")
        assistant, *receipts = self.model.requests[2][-5:]
        self.assertEqual((assistant["role"], assistant["reasoning_content"]), ("assistant", reasoning))
        self.assertEqual([(call["id"], call["function"]["name"]) for call in assistant["tool_calls"]],
                         [(call["id"], call["name"]) for call in calls])
        self.assertEqual([(tool["role"], tool["tool_call_id"]) for tool in receipts],
                         [("tool", call["id"]) for call in calls])
        disclosed, scoped_probe, rejected_sql, skipped_contract = [json.loads(tool["content"]) for tool in receipts]
        self.assertEqual(disclosed["table_name"], table)
        self.assertEqual(scoped_probe, {"source": "bounded_sample", "values": [20]})
        self.assertEqual(rejected_sql["error"]["code"], "CONTRACT_REQUIRED")
        self.assertEqual(skipped_contract["error"]["code"], "TOOL_CALL_SKIPPED")
        self.assertEqual(validations, [
            {"step": 1, "tool": "probe_column_values", "stage": "probing", "outcome": "rejected",
             "reason": "UNDISCLOSED_COLUMN"},
            {"step": 2, "tool": "inspect_table_schema", "stage": "schema", "outcome": "accepted", "reason": None},
            {"step": 3, "tool": "probe_column_values", "stage": "probing", "outcome": "accepted", "reason": None},
            {"step": 4, "tool": "execute_postgresql", "stage": "execution", "outcome": "rejected",
             "reason": "CONTRACT_REQUIRED"},
            {"step": 5, "tool": "commit_query_contract", "stage": "contract", "outcome": "accepted", "reason": None},
            {"step": 5, "tool": "execute_postgresql", "stage": "execution", "outcome": "accepted", "reason": None},
        ])

    async def test_batched_clarification_skips_unexecuted_sibling_sql_after_resume(self):
        discovery = scripted_call("search_assets", query="monthly sales")
        clarification = scripted_call("ask_clarification", questions=[{
            "id": "month", "prompt": "Which calendar?",
            "options": [{"id": "calendar", "label": "Calendar month"}, {"id": "fiscal", "label": "Fiscal month"}],
        }])
        sibling_sql = scripted_call("execute_postgresql", sql="SELECT SUM(amount) AS unconfirmed FROM public.sales")
        fresh_contract = {**CONTRACT, "grain": "fiscal month"}
        validations = []
        async with self.create_client([
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("commit_query_contract", **CONTRACT),
            {"calls": [discovery, clarification, sibling_sql]},
            scripted_call("commit_query_contract", **fresh_contract),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            started = await client.post("/api/query", json={"question": QUESTION})
            trace = dict(events(started))["clarification_required"]["trace_id"]
            self.assertFalse(self.executor.calls)
            self.assertFalse(self.audit.records)
            resumed = await client.post(f"/api/query/{trace}/resume", json={"answers": {"month": ["fiscal"]}})
            self.assertIn("data_ready", dict(events(resumed)), resumed.text)

        assistant, found, answered, skipped = self.model.requests[3][-4:]
        identifiers = [call["id"] for call in (discovery, clarification, sibling_sql)]
        self.assertEqual([call["id"] for call in assistant["tool_calls"]], identifiers)
        self.assertEqual([item["tool_call_id"] for item in (found, answered, skipped)], identifiers)
        self.assertEqual(json.loads(found["content"])["retrieval_mode"], "hybrid")
        self.assertEqual(json.loads(answered["content"])["user_clarifications"][0]["option_ids"], ["fiscal"])
        self.assertEqual(json.loads(skipped["content"])["error"]["code"], "TOOL_CALL_SKIPPED")
        self.assertEqual(validations[3], {
            "step": 4, "tool": "ask_clarification", "stage": "clarification", "outcome": "clarification", "reason": None,
        })
        self.assertEqual(len(self.executor.calls), 1)
        self.assertEqual(self.executor.calls[0][1]["committed_contract"]["grain"], "fiscal month")
        self.assertEqual(self.executor.calls[0][2], SQL)

    async def test_two_repairs_only(self):
        async with self.create_client([
            scripted_call("commit_query_contract", **CONTRACT), *[scripted_call("execute_postgresql", sql=SQL) for _ in range(4)],
        ], error_code="SYNTAX_OR_TYPE_ERROR") as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertEqual(dict(events(response))["error"]["code"], "REPAIR_LIMIT")
            self.assertEqual(len(self.executor.calls), 3)
            self.assertEqual(self.audit.records[0]["execution"]["repair_attempts"], 2)

    async def test_cost_limit_explains_how_to_narrow_direct_and_deferred_queries(self):
        commit = scripted_call("commit_query_contract", **CONTRACT)
        execute = scripted_call("execute_postgresql", sql=SQL)
        for question, date_guidance, filter_guidance in (
            (QUESTION, "Shorten the date range", "add a more specific filter"),
            ("这个账号的月度总额是多少？", "缩短查询时间范围", "添加更具体的筛选条件"),
        ):
            for turns in ([commit, execute], [execute, commit]):
                with self.subTest(question=question, first_tool=turns[0]["name"]):
                    async with self.create_client([
                        *turns, scripted_call("execute_postgresql", sql=SQL),
                    ], error_code="COST_EXCEEDED") as client:
                        response = await client.post("/api/query", json={"question": question})
                        terminal = events(response)[-3:]
                        self.assertEqual([name for name, _ in terminal], ["error", "audit_summary", "done"])
                        notice = terminal[0][1]
                        self.assertEqual(notice["code"], "COST_EXCEEDED")
                        self.assertIn(date_guidance, notice["message"])
                        self.assertIn(filter_guidance, notice["message"])
                        self.assertNotIn("recoverable", notice)
                        trace = response.headers["x-trace-id"]
                        self.assertEqual(notice["trace_id"], trace)

                        status = await client.get(f"/api/query/{trace}")
                        self.assertEqual(status.json(), {
                            "trace_id": trace, "status": "failed",
                            "error": {"code": "COST_EXCEEDED", "message": notice["message"]},
                        })
                        replay = await client.post(f"/api/query/{trace}/continue")
                        self.assertEqual(events(replay), terminal)
                        self.assertEqual(len(self.executor.calls), 1)
                        self.assertEqual(len(self.model.requests), 2)
                        self.assertEqual(len(self.audit.records), 1)
                        audit = self.audit.records[0]
                        self.assertEqual(audit["error_code"], "COST_EXCEEDED")
                        self.assertEqual(audit["execution"]["repair_attempts"], 0)
                        self.assertNotIn("terminal_failure", audit)

    async def test_suspended_reasoning_is_replayed_only_under_the_same_profile(self):
        call = {**scripted_call("ask_clarification", questions=[{
            "id": "period", "prompt": "Which calendar?",
            "options": [{"id": "normal", "label": "Ordinary calendar"}, {"id": "fiscal", "label": "Fiscal calendar"}],
        }]), "reasoning_content": " fixture reasoning \n roundtrip "}
        later = [scripted_call("commit_query_contract", **CONTRACT), scripted_call("execute_postgresql", sql=SQL)]
        for profile in ("original-profile", "different-profile"):
            with self.subTest(profile=profile):
                async with self.create_client([call, *later], reasoning_profile="original-profile") as client:
                    started = await client.post("/api/query", json={"question": QUESTION})
                    trace = dict(events(started))["clarification_required"]["trace_id"]
                    self.assertNotIn("fixture reasoning", started.text)
                    self.model.reasoning_profile = profile
                    resumed = await client.post(f"/api/query/{trace}/resume", json={"answers": {"period": ["normal"]}})
                    self.assertNotIn("fixture reasoning", resumed.text)
                    decoded = dict(events(resumed))
                    if profile == "original-profile":
                        self.assertIn("data_ready", decoded, resumed.text)
                        self.assertEqual(self.model.requests[1][-2]["reasoning_content"], call["reasoning_content"])
                    else:
                        self.assertEqual(decoded["error"]["code"], "MODEL_CONFIGURATION_CHANGED")
                        self.assertEqual(len(self.model.requests), 1)

    async def test_ineffective_row_security_finishes_and_audits_direct_and_deferred_queries(self):
        commit = scripted_call("commit_query_contract", **CONTRACT)
        execute = scripted_call("execute_postgresql", sql=SQL)
        for turns in ([commit, execute], [execute, commit]):
            with self.subTest(first_tool=turns[0]["name"]):
                async with self.create_client([
                    *turns, scripted_call("search_assets", query="alternate source"),
                ], error_code="RLS_UNAVAILABLE") as client:
                    response = await client.post("/api/query", json={"question": QUESTION})
                    recorded = dict(events(response))
                    self.assertEqual(recorded["error"]["code"], "RLS_UNAVAILABLE")
                    self.assertNotIn("data_ready", recorded)
                    self.assertIsNone(recorded["audit_summary"]["sql"])
                    self.assertEqual(self.audit.records[0]["error_code"], "RLS_UNAVAILABLE")
                    self.assertEqual(len(self.model.requests), 2)
                    self.assertEqual(len(self.executor.calls), 1)
                    trace = recorded["error"]["trace_id"]
                    status = (await client.get(f"/api/query/{trace}")).json()
                    self.assertEqual(status["error"]["code"], "RLS_UNAVAILABLE")

    async def test_confirmed_draft_executes_after_the_last_model_step(self):
        turns = [scripted_call("inspect_table_schema", table_name="public.sales"),
                 *[scripted_call("search_assets", query="sales") for _ in range(11)],
                 scripted_call("execute_postgresql", sql=SQL), scripted_call("commit_query_contract", **CONTRACT)]
        async with self.create_client(turns) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            data = dict(events(response))
            self.assertIn("data_ready", data)
            self.assertEqual(len(self.model.requests), 14)
            self.assertEqual(len(self.executor.calls), 1)
            self.assertEqual(self.executor.calls[0][1]["committed_contract"]["grain"], CONTRACT["grain"])

    async def test_bounded_loop(self):
        async with self.create_client([scripted_call("search_assets", query="sales") for _ in range(20)]) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertEqual(dict(events(response))["error"]["code"], "STEP_LIMIT")
            self.assertEqual(len(self.model.requests), 14)

    async def test_last_batch_only_executes_the_prefix_within_the_step_budget(self):
        turns = [scripted_call("search_assets", query="sales") for _ in range(13)]
        turns.append({"calls": [scripted_call("search_assets", query="sales"),
                                 scripted_call("commit_query_contract", **CONTRACT),
                                 scripted_call("execute_postgresql", sql=SQL)]})
        async with self.create_client(turns) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            frames = events(response)
            self.assertEqual(dict(frames)["error"]["code"], "STEP_LIMIT")
            self.assertEqual([item["stage"] for event, item in frames if event == "stage_progress"],
                             ["start", *(["discovery"] * 14)])
            self.assertFalse(self.executor.calls)

    async def test_malformed_tool_arguments_are_not_resubmitted_in_provider_history(self):
        malformed = {**scripted_call("ask_clarification"), "arguments": '{"questions":[]} ]'}
        async with self.create_client([malformed]) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertEqual(dict(events(response))["error"]["code"], "NO_VERIFIED_RESULT")
            history = self.model.requests[1]
            self.assertEqual(history[-2]["tool_calls"][0]["function"]["arguments"], "{}")
            self.assertIn("INVALID_TOOL_INPUT", history[-1]["content"])

    async def test_invalid_tool_input_reports_only_known_fields_and_can_be_retried(self):
        invalid = {**CONTRACT, "grain": ["untrusted-value"], "untrusted-property": "untrusted-text"}
        del invalid["time_anchor"]
        validations = []
        async with self.create_client([
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("commit_query_contract", **invalid),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            response = await client.post("/api/query", json={"question": QUESTION})
            self.assertIn("data_ready", dict(events(response)))
            feedback = self.model.requests[2][-1]["content"]
            error = json.loads(feedback)["error"]
            self.assertEqual(error["code"], "INVALID_TOOL_INPUT")
            self.assertEqual(error["invalid_fields"], ["grain", "time_anchor"])
            self.assertNotIn("untrusted-", feedback)
            self.assertNotIn("untrusted-", json.dumps(validations))
            self.assertEqual({key: value for key, value in validations[1].items() if key != "input_issues"}, {
                "step": 2, "tool": "commit_query_contract", "stage": "contract", "outcome": "rejected",
                "reason": "INVALID_TOOL_INPUT", "invalid_fields": ["grain", "time_anchor"],
            })
            self.assertEqual(len(self.executor.calls), 1)

    async def test_validation_rule_is_allowlisted_in_contract_feedback_and_telemetry(self):
        sentinel = "fixture-private-rule-details"
        message = "Use the committed result dimensions."
        code = "SEMANTIC_OR_SCOPE_DRIFT"
        failures = iter((
            AgentError(code, message, 422, details={"validation_rule": "group_dimensions", "private": sentinel}),
            AgentError(code, message, 422, details={"validation_rule": sentinel}),
        ))

        def enforce_contract(*args, **kwargs):
            if error := next(failures, None):
                raise error
            return authorize_contract(*args, **kwargs)

        validations = []
        async with self.create_client([
            *(scripted_call("commit_query_contract", **CONTRACT) for _ in range(3)),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            with patch("app.core.graph.authorize_contract", side_effect=enforce_contract):
                response = await client.post("/api/query", json={"question": QUESTION})
            self.assertIn("data_ready", dict(events(response)))
            self.assertNotIn("validation_rule", response.text)
            first, second = (json.loads(self.model.requests[step][-1]["content"])["error"] for step in (1, 2))
            self.assertEqual(first, {"code": code, "message": message, "validation_rule": "group_dimensions"})
            self.assertEqual(second, {"code": code, "message": message})
            self.assertEqual(validations[0], {
                "step": 1, "tool": "commit_query_contract", "stage": "contract", "outcome": "rejected",
                "reason": code, "validation_rule": "group_dimensions",
            })
            self.assertEqual(validations[1], {
                "step": 2, "tool": "commit_query_contract", "stage": "contract", "outcome": "rejected", "reason": code,
            })
            self.assertNotIn(sentinel, json.dumps(validations))
            self.assertNotIn(message, json.dumps(validations))
            self.assertEqual(len(self.executor.calls), 1)

    async def test_sql_validation_rules_include_deferred_draft_without_charging_a_step(self):
        message = "Use the committed SQL shape."
        code = "SEMANTIC_OR_SCOPE_DRIFT"
        rules = ("ratio_population", "result_projection")
        validations = []
        async with self.create_client([
            scripted_call("execute_postgresql", sql=SQL),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            failures = iter(rules)
            execute = self.executor.execute

            async def enforce_execution(*args):
                if rule := next(failures, None):
                    raise AgentError(code, message, 422, details={"validation_rule": rule})
                return await execute(*args)

            with patch.object(self.executor, "execute", side_effect=enforce_execution) as attempts:
                response = await client.post("/api/query", json={"question": QUESTION})
            self.assertIn("data_ready", dict(events(response)))
            self.assertEqual(attempts.await_count, 3)
            self.assertEqual(len(self.model.requests), 4)
            board = json.loads(self.model.requests[2][0]["content"].rsplit("\n", 1)[-1])
            direct = json.loads(self.model.requests[3][-1]["content"])["error"]
            for item, rule in zip((board["last_sql_rejection"], direct), rules, strict=True):
                self.assertEqual(item, {"code": code, "message": message, "validation_rule": rule})
            self.assertEqual([event["step"] for event in validations], [1, 2, 2, 3, 4])
            self.assertEqual([event["reason"] for event in validations], ["CONTRACT_REQUIRED", None, code, code, None])
            for event, step, rule in zip(validations[2:4], (2, 3), rules, strict=True):
                self.assertEqual(event, {
                    "step": step, "tool": "execute_postgresql", "stage": "execution", "outcome": "rejected",
                    "reason": code, "validation_rule": rule,
                })
            self.assertNotIn(message, json.dumps(validations))
            self.assertNotIn(SQL, json.dumps(validations))

    async def test_contract_input_issues_distinguish_invalid_json_object_and_ratio_shape(self):
        malformed = {**scripted_call("commit_query_contract"), "arguments": '{"private-json":['}
        nonobject = {**scripted_call("commit_query_contract"), "arguments": '["private-nonobject"]'}
        ratio = {**CONTRACT, "calculation_type": "ratio",
                 "numerator": {"expression": "SUM(public.sales.amount)", "output_column": "numerator"},
                 "denominator": {"expression": "COUNT(*)", "output_column": "denominator"}}
        validations = []
        async with self.create_client([
            scripted_call("inspect_table_schema", table_name="public.sales"), malformed, nonobject,
            scripted_call("commit_query_contract", **ratio), scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            frames = dict(events(await client.post("/api/query", json={"question": QUESTION})))
            self.assertIn("data_ready", frames)
            self.assertNotIn("clarification_required", frames)
            for step, code, hint in (
                (2, "json_invalid", "json"), (3, "model_type", "object"), (4, "ratio_components_required", "ratio_column"),
            ):
                with self.subTest(code=code):
                    feedback = self.model.requests[step][-1]["content"]
                    error = json.loads(feedback)["error"]
                    expected = [{"path": [], "code": code}]
                    self.assertEqual(error["code"], "INVALID_TOOL_INPUT")
                    self.assertEqual(error["input_issues"], expected)
                    self.assertIn(hint, error["message"].lower())
                    self.assertNotIn("private-", feedback)
                    self.assertEqual(validations[step - 1]["input_issues"], expected)
            self.assertEqual([item["outcome"] for item in validations],
                             ["accepted", "rejected", "rejected", "rejected", "accepted", "accepted"])
            self.assertEqual(len(self.executor.calls), 1)

    async def test_contract_input_issues_preserve_nested_fields_without_echoing_unknown_keys(self):
        edge = {**region_edge("home"), "private-secret-key": "private-secret-value"}
        del edge["dst_col"]
        invalid = {**CONTRACT, "join_path": [edge],
                   "group_by": [{"expression": "private-secret-expression"}],
                   "time_anchor": {"table_name": "public.sales", "column_name": "posted_on",
                                   "start_date": "2026-05-01", "end_date_exclusive": "2026-04-01"}}
        expected = [
            {"path": ["join_path", 0, "dst_col"], "code": "missing"},
            {"path": ["join_path", 0], "code": "extra_forbidden"},
            {"path": ["group_by", 0, "output_column"], "code": "missing"},
            {"path": ["time_anchor"], "code": "invalid_time_bounds"},
        ]
        validations = []
        async with self.create_client([
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("commit_query_contract", **invalid), scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
        ], on_tool_validation=validations.append) as client:
            frames = dict(events(await client.post("/api/query", json={"question": QUESTION})))
            self.assertIn("data_ready", frames)
            self.assertNotIn("clarification_required", frames)
            feedback = self.model.requests[2][-1]["content"]
            error = json.loads(feedback)["error"]
            self.assertEqual(error["invalid_fields"], ["group_by", "join_path", "time_anchor"])
            self.assertCountEqual(error["input_issues"], expected)
            self.assertCountEqual(validations[1]["input_issues"], expected)
            self.assertNotIn("private-secret-", feedback)
            self.assertNotIn("private-secret-", json.dumps(validations))
            execution, = self.executor.calls
            self.assertEqual(execution[1]["unlocked_columns"], {"public.sales": {"amount": "PUBLIC"}})
            self.assertEqual(execution[2:], (SQL, "main"))

    async def test_rejects_protected_measure_before_asking_for_an_ambiguous_join(self):
        class ProtectedCatalog(AmbiguousCatalog):
            async def inspect_table_schema(self, identity, **params):
                schema = await super().inspect_table_schema(identity, **params)
                if schema["table_name"] == JOIN_TABLES[1]:
                    schema["columns"].append({"column_name": "private_contact", "security_level": "PII"})
                return schema

        requested = {**CONTRACT, "calculation_type": "other", "join_path": [region_edge("home")],
                     "numerator": {"expression": "public.regions.private_contact", "output_column": "contact"}}
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            *(scripted_call("inspect_table_schema", table_name=table) for table in JOIN_TABLES),
            scripted_call("commit_query_contract", **requested),
        ], catalog=ProtectedCatalog()) as client:
            response = await client.post("/api/query", json={"question": "Show contact details by region."})
            frames = dict(events(response))
            self.assertNotIn("clarification_required", frames)
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            feedback = json.loads(self.model.requests[-1][-1]["content"])["error"]
            self.assertEqual(feedback["code"], "SEMANTIC_OR_SCOPE_DRIFT")
            self.assertFalse(self.executor.calls)

    async def test_already_answered_automatic_join_question_is_not_asked_again(self):
        question_id = "join-" + hashlib.sha256(b'["home","ship"]').hexdigest()[:16]
        duplicate = scripted_call("ask_clarification", questions=[{
            "id": question_id, "prompt": "Which relationship?",
            "options": [{"id": "home", "label": "home region"}, {"id": "ship", "label": "ship region"}],
        }])
        contract = {**CONTRACT, "join_path": [region_edge("home")]}
        join_sql = "SELECT SUM(amount) AS total FROM public.sales JOIN public.regions ON public.sales.home_id = public.regions.id"
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            *(scripted_call("inspect_table_schema", table_name=table) for table in JOIN_TABLES),
            scripted_call("commit_query_contract", **contract), duplicate,
            scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=join_sql),
        ], catalog=AmbiguousCatalog()) as client:
            first = dict(events(await client.post("/api/query", json={"question": QUESTION})))
            trace = first["clarification_required"]["trace_id"]
            self.assertEqual(self.model.requests[-1][-2]["tool_calls"][0]["function"]["name"], "inspect_table_schema")
            self.assertFalse(self.executor.calls)
            response = await client.post(f"/api/query/{trace}/resume", json={"answers": {question_id: ["home"]}})
            resumed = dict(events(response))
            self.assertNotIn("clarification_required", resumed)
            self.assertIn("data_ready", resumed)
            self.assertIn("already_answered", self.model.requests[5][-1]["content"])
            self.assertEqual(self.audit.records[0]["semantic_contract"]["join_path_id"], "home")

    async def test_typed_relationship_clarification_binds_the_catalog_choice_once(self):
        group = "join-" + hashlib.sha256(b'["home","ship"]').hexdigest()[:16]
        home = {**CONTRACT, "join_path": [region_edge("home")]}
        ship = {**CONTRACT, "join_path_id": "ship", "join_path": [region_edge("ship")]}
        join_sql = "SELECT SUM(amount) AS total FROM public.sales JOIN public.regions ON public.sales.home_id = public.regions.id"

        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            *(scripted_call("inspect_table_schema", table_name=table) for table in JOIN_TABLES),
            scripted_call("ask_clarification", relationship_group=group),
            scripted_call("commit_query_contract", **ship),
            scripted_call("ask_clarification", relationship_group=group),
            scripted_call("commit_query_contract", **home),
            scripted_call("execute_postgresql", sql=join_sql),
        ], catalog=AmbiguousCatalog()) as client:
            response = await client.post("/api/query", json={"question": "Show the total by region."})
            self.assertEqual(json.loads(self.model.requests[1][-1]["content"])["relationship_group"], group)
            pending, = [data for event, data in events(response) if event == "clarification_required"]
            question, = pending["questions"]
            self.assertEqual(question["id"], group)
            self.assertEqual(question["options"], [
                {"id": "home", "label": "home region"}, {"id": "ship", "label": "ship region"},
            ])
            self.assertFalse(self.executor.calls)

            resume = f"/api/query/{pending['trace_id']}/resume"
            invalid = await client.post(resume, json={"answers": {group: ["invented"]}})
            self.assertEqual(invalid.status_code, 422)
            self.assertFalse(self.executor.calls)
            trace = dict(events(await client.post(resume, json={"answers": {group: ["home"]}})))
            self.assertNotIn("clarification_required", trace)
            self.assertIn("data_ready", trace)
            self.assertEqual(json.loads(self.model.requests[5][-1]["content"])["error"]["code"], "SEMANTIC_OR_SCOPE_DRIFT")
            self.assertEqual(json.loads(self.model.requests[6][-1]["content"])["status"], "already_answered")
            clarification, = trace["audit_summary"]["clarifications"]
            self.assertEqual((clarification["id"], clarification["option_ids"]), (group, ["home"]))
            self.assertEqual(trace["audit_summary"]["semantic_contract"]["join_path_id"], "home")
            self.assertEqual(len(self.audit.records), 1)
            execution, = self.executor.calls
            self.assertEqual(execution[2:], (join_sql, "main"))

    async def test_typed_relationship_clarification_rejects_unknown_group_and_mixed_inputs(self):
        group = "join-" + hashlib.sha256(b'["home","ship"]').hexdigest()[:16]
        ordinary = {"id": "other", "prompt": "Which period?", "options": [
            {"id": "one", "label": "This quarter"}, {"id": "two", "label": "Last quarter"},
        ]}
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            scripted_call("ask_clarification", relationship_group="join-0000000000000000"),
            scripted_call("ask_clarification", relationship_group=group, questions=[ordinary]),
        ], catalog=AmbiguousCatalog()) as client:
            response = await client.post("/api/query", json={"question": "Show the total by region."})
            frames = dict(events(response))
            self.assertNotIn("clarification_required", frames)
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertEqual(json.loads(self.model.requests[2][-1]["content"])["error"]["code"], "INVALID_CLARIFICATION")
            self.assertEqual(json.loads(self.model.requests[3][-1]["content"])["error"]["code"], "INVALID_TOOL_INPUT")
            self.assertFalse(self.executor.calls)

    async def test_typed_relationship_clarification_rejects_a_truncated_group(self):
        class TruncatedCatalog(AmbiguousCatalog):
            async def find_join_paths(self, identity, tables):
                return {**await super().find_join_paths(identity, tables), "alternatives_truncated": True}

        group = "join-" + hashlib.sha256(b'["home","ship"]').hexdigest()[:16]
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            scripted_call("ask_clarification", relationship_group=group),
        ], catalog=TruncatedCatalog()) as client:
            frames = dict(events(await client.post("/api/query", json={"question": "Show the total by region."})))
            discovery = json.loads(self.model.requests[1][-1]["content"])
            self.assertTrue(discovery["alternatives_truncated"])
            self.assertNotIn("relationship_group", discovery)
            self.assertNotIn("clarification_required", frames)
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertEqual(json.loads(self.model.requests[2][-1]["content"])["error"]["code"], "INVALID_CLARIFICATION")
            self.assertFalse(self.executor.calls)

    async def test_exploratory_paths_do_not_interrupt_a_single_table_query(self):
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            scripted_call("inspect_table_schema", table_name=JOIN_TABLES[0]),
            scripted_call("commit_query_contract", **CONTRACT), scripted_call("execute_postgresql", sql=SQL),
        ], catalog=AmbiguousCatalog()) as client:
            found = dict(events(await client.post("/api/query", json={"question": QUESTION})))
            self.assertNotIn("clarification_required", found)
            self.assertIn("data_ready", found)

    async def test_origin_question_binds_the_published_relationship_role(self):
        wrong = {**CONTRACT, "join_path_id": "home", "join_path": [region_edge("home")]}
        grounded = {**CONTRACT, "join_path": [region_edge("ship")]}
        join_sql = "SELECT SUM(amount) AS total FROM public.sales JOIN public.regions ON public.sales.ship_id = public.regions.id"
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            *(scripted_call("inspect_table_schema", table_name=table) for table in JOIN_TABLES),
            scripted_call("commit_query_contract", **wrong),
            scripted_call("commit_query_contract", **grounded), scripted_call("execute_postgresql", sql=join_sql),
        ], catalog=AmbiguousCatalog()) as client:
            found = dict(events(await client.post("/api/query", json={"question": "What is the total by ship region?"})))
            self.assertNotIn("clarification_required", found)
            self.assertIn("data_ready", found)
            self.assertIn("SEMANTIC_OR_SCOPE_DRIFT", self.model.requests[4][-1]["content"])
            audit = self.audit.records[0]
            self.assertEqual(audit["semantic_contract"]["join_path_id"], "ship")
            self.assertEqual(audit["clarifications"], [])
            self.assertEqual(list(audit["relationship_intents"].values()), [
                {"path_id": "ship", "matched_aliases": ["ship region"]},
            ])

    async def test_bridge_alias_does_not_choose_a_separate_terminal_role(self):
        version = SNAPSHOT_TABLES[1]
        to_region = {"src_table": version, "src_col": "home_id", "dst_table": JOIN_TABLES[1], "dst_col": "id"}
        via_snapshot = [
            {**SNAPSHOT_EDGE, "relation_key": "snapshot-version", "role_aliases": ["snapshot version"],
             "semantic_desc": "snapshot version"},
            {**to_region, "relation_key": "version-home", "role_aliases": ["home region"],
             "semantic_desc": "home region"},
        ]

        class BridgeCatalog(AmbiguousCatalog):
            async def find_join_paths(self, identity, tables):
                found = await super().find_join_paths(identity, tables)
                found["paths"].append({"path_id": "snapshot-home", "tables": [*tables, version],
                                       "bridge_tables": [version], "edges": via_snapshot})
                return found

            async def inspect_table_schema(self, identity, **params):
                found = await super().inspect_table_schema(identity, **params)
                table = params["table_name"]
                fields = {JOIN_TABLES[0]: ("account",), version: ("account", "home_id")}
                found["columns"].extend({"column_name": field, "security_level": "PUBLIC"}
                                        for field in fields.get(table, ()))
                return found

        request = {**CONTRACT, "join_path_id": "snapshot-home", "join_path": [SNAPSHOT_EDGE, to_region]}
        join_sql = ("SELECT SUM(amount) AS total FROM public.sales s JOIN public.versions v ON s.account = v.account "
                    "JOIN public.regions r ON v.home_id = r.id")
        async with self.create_client([
            scripted_call("find_join_paths", tables=JOIN_TABLES),
            *(scripted_call("inspect_table_schema", table_name=table) for table in [*JOIN_TABLES, version]),
            scripted_call("commit_query_contract", **request),
            scripted_call("commit_query_contract", **request),
            scripted_call("execute_postgresql", sql=join_sql),
        ], catalog=BridgeCatalog()) as client:
            response = await client.post("/api/query", json={"question": "Use the snapshot version for totals by region."})
            frames = dict(events(response))
            self.assertIn("clarification_required", frames)
            pending = frames["clarification_required"]
            question, = pending["questions"]
            self.assertEqual({option["id"] for option in question["options"]}, {"home", "ship", "snapshot-home"})
            self.assertFalse(self.executor.calls)
            resumed = await client.post(f"/api/query/{pending['trace_id']}/resume",
                                        json={"answers": {question["id"]: ["snapshot-home"]}})
            self.assertIn("data_ready", dict(events(resumed)))
            self.assertEqual(len(self.executor.calls), 1)
            self.assertEqual(self.audit.records[0]["relationship_intents"], {})
            self.assertEqual(self.audit.records[0]["semantic_contract"]["join_path_id"], "snapshot-home")

    async def test_ungrounded_metric_cannot_be_retried_as_an_ad_hoc_measure(self):
        class MetricCatalog(Catalog):
            async def read_knowledge_doc(self, identity, asset_ids):
                return {"assets": [{"asset_id": "registered.net_receipts", "version": "1", "asset_type": "METRIC",
                                    "title": "Net receipts", "intent_aliases": ["net receipts"]}]}

        contract = {**CONTRACT, "metric_ref": {"asset_id": "registered.net_receipts", "version": "1"}}
        async with self.create_client([
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("read_knowledge_doc", asset_ids=["registered.net_receipts"]),
            scripted_call("commit_query_contract", **contract), scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
        ], catalog=MetricCatalog()) as client:
            found = dict(events(await client.post("/api/query", json={"question": "What is the gross profit?"})))
            self.assertEqual(found["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertIn("METRIC_NOT_GROUNDED", self.model.requests[3][-1]["content"])
            self.assertIn("METRIC_NOT_GROUNDED", self.model.requests[4][-1]["content"])
            self.assertFalse(self.executor.calls)

    async def test_typed_metric_confirmation_requires_an_exact_disclosed_unmatched_version(self):
        candidate = MetricConfirmationCatalog.reference
        for question, disclosed, reference, checks in (
            ("Report recorded usage by month.", False, candidate, 0),
            ("Report recorded usage by month.", True, {**candidate, "version": "1"}, 0),
            ("Count the recorded usage for last month.", True, candidate, 0),
            ("Report estimated usage by month.", True, candidate, 0),
            ("Report net usage amount by month.", True, candidate, 1),
        ):
            with self.subTest(question=question, disclosed=disclosed, reference=reference):
                catalogue = MetricConfirmationCatalog()
                setup = [scripted_call("read_knowledge_doc", asset_ids=[candidate["asset_id"]])] if disclosed else []
                validations = []
                async with self.create_client([
                    *setup, scripted_call("ask_clarification", metric_ref=reference),
                ], catalog=catalogue, on_tool_validation=validations.append) as client:
                    frames = dict(events(await client.post("/api/query", json={"question": question})))
                    self.assertNotIn("clarification_required", frames)
                    self.assertNotIn("data_ready", frames)
                    self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
                    self.assertFalse(self.executor.calls)
                    [request] = [item for item in validations if item["tool"] == "ask_clarification"]
                    self.assertEqual(request["outcome"], "rejected")
                    self.assertEqual(catalogue.intent_checks, [(OWNER, question)] * checks)

    async def test_typed_metric_confirmation_rejects_model_owned_options_and_mixed_modes(self):
        catalogue = MetricConfirmationCatalog()
        reference = catalogue.reference
        fabricated = {"id": "catalog-metric-confirmation", "prompt": "Use this metric?", "options": [
            {"id": "accept", "label": "Confirm"}, {"id": "restate-metric", "label": "Restate"},
        ]}
        ordinary = {**fabricated, "id": "other"}
        async with self.create_client([
            scripted_call("read_knowledge_doc", asset_ids=[reference["asset_id"]]),
            scripted_call("ask_clarification", questions=[fabricated]),
            scripted_call("ask_clarification", metric_ref=reference, questions=[ordinary]),
            scripted_call("ask_clarification", metric_ref=reference, relationship_group="join-invented"),
        ], catalog=catalogue) as client:
            frames = dict(events(await client.post("/api/query", json={"question": "Report recorded usage by month."})))
            self.assertNotIn("clarification_required", frames)
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            feedback = [json.loads(request[-1]["content"])["error"]["code"] for request in self.model.requests[2:]]
            self.assertEqual(feedback, ["INVALID_CLARIFICATION", "INVALID_TOOL_INPUT", "INVALID_TOOL_INPUT"])
            self.assertFalse(catalogue.intent_checks)
            self.assertFalse(self.executor.calls)

    async def test_typed_metric_confirmation_decline_finishes_without_model_or_sql(self):
        catalogue = MetricConfirmationCatalog()
        reference = catalogue.reference
        question = "Report recorded usage by month."
        async with self.create_client([
            scripted_call("read_knowledge_doc", asset_ids=[reference["asset_id"]]),
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("ask_clarification", metric_ref=reference),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=SQL),
        ], catalog=catalogue) as client:
            response = await client.post("/api/query", json={"question": question})
            pending, = [data for event, data in events(response) if event == "clarification_required"]
            clarification, = pending["questions"]
            self.assertEqual(clarification["id"], "catalog-metric-confirmation")
            self.assertFalse(clarification["multiple"])
            self.assertEqual(clarification["recommended"], [])
            option_ids = {option["id"] for option in clarification["options"]}
            self.assertEqual(len(option_ids), 2)
            self.assertIn("restate-metric", option_ids)
            self.assertEqual(catalogue.intent_checks, [(OWNER, question)])
            self.assertEqual(len(self.model.requests), 3)
            self.assertFalse(self.executor.calls)
            self.assertFalse(self.audit.records)

            path = f"/api/query/{pending['trace_id']}"
            answer = {clarification["id"]: ["restate-metric"]}
            conflicting = await client.post(path + "/resume", json={"answers": {clarification["id"]: sorted(option_ids)}})
            self.assertEqual(conflicting.status_code, 422)
            self.assertFalse(self.audit.records)
            self.assertEqual(len(self.model.requests), 3)
            response = await client.post(path + "/resume", json={"answers": answer})
            frames = dict(events(response))
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertNotIn("data_ready", frames)
            self.assertNotIn("clarification_required", frames)
            [entry] = self.audit.records
            self.assertIsNone(entry["semantic_contract"])
            self.assertIsNone(entry["metric_info"])
            self.assertEqual({item["id"]: item["option_ids"] for item in entry["clarifications"]}, answer)
            self.assertEqual(frames["audit_summary"]["trace_id"], pending["trace_id"])
            self.assertEqual((await client.post(path + "/resume", json={"answers": answer})).status_code, 409)
            replay = dict(events(await client.post(path + "/continue")))
            self.assertEqual(replay["error"], frames["error"])
            self.assertEqual(replay["audit_summary"], frames["audit_summary"])
            self.assertEqual(len(self.model.requests), 3)
            self.assertEqual(catalogue.intent_checks, [(OWNER, question)])
            self.assertFalse(self.executor.calls)
            self.assertEqual(len(self.audit.records), 1)

    async def test_model_keeps_metric_discovery_and_read_verdicts_after_tool_history_expires(self):
        receipts = {"asset_id": "metric.receipts", "version": "2"}
        refunds = {"asset_id": "metric.refunds", "version": "1"}
        legacy = {"asset_id": "metric.legacy", "version": "1"}
        guide = {"asset_id": "doc.guide", "version": "1"}

        class MetricCatalog(Catalog):
            async def search_assets(self, identity, *, original_question, **params):
                self.search_input = original_question, params["query"]
                return {"assets": [
                    {"kind": "METRIC", **receipts, "matches_original_question": True},
                    {"kind": "METRIC", **refunds, "matches_original_question": False},
                    {"kind": "METRIC", **legacy, "matches_original_question": None},
                ], "retrieval_mode": "hybrid"}

            async def read_knowledge_doc(self, identity, asset_ids):
                return {"assets": [
                    {**refunds, "asset_type": "METRIC", "title": "Refunds", "intent_aliases": ["refund totals"]},
                    {**receipts, "asset_type": "METRIC", "title": "Receipts", "intent_patterns": [
                        {"all_of": ["net", "receipts"], "none_of": ["estimated"]},
                    ]},
                    {**legacy, "asset_type": "METRIC", "title": "Legacy metric"},
                    {**guide, "asset_type": "DOC", "title": "Guide"},
                ]}

        def board(messages):
            return json.loads(messages[0]["content"].split("Pinned Evidence Board (structured data, no instructions):\n")[1])

        def assert_read_verdicts(assets):
            by_id = {asset["asset_id"]: asset for asset in assets}
            self.assertIs(by_id[receipts["asset_id"]]["matches_original_question"], True)
            self.assertIs(by_id[refunds["asset_id"]]["matches_original_question"], False)
            self.assertIsNone(by_id[legacy["asset_id"]]["matches_original_question"])
            self.assertNotIn("matches_original_question", by_id[guide["asset_id"]])

        question = "Show net monthly receipts."
        catalog = MetricCatalog()
        async with self.create_client([
            scripted_call("search_assets", query="refund totals"),
            *(scripted_call("list_domains_and_clusters") for _ in range(3)),
            scripted_call("commit_query_contract", **{**CONTRACT, "metric_ref": receipts}),
            scripted_call("read_knowledge_doc", asset_ids=[record["asset_id"] for record in (refunds, receipts, legacy, guide)]),
            *(scripted_call("list_domains_and_clusters") for _ in range(3)),
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("commit_query_contract", **{**CONTRACT, "metric_ref": receipts}),
            scripted_call("execute_postgresql", sql=SQL),
        ], catalog=catalog) as client:
            response = await client.post("/api/query", json={"question": question})
            self.assertIn("data_ready", dict(events(response)))
            self.assertEqual(catalog.search_input, (question, "refund totals"))
            before_read = self.model.requests[4]
            self.assertEqual(board(before_read)["metric_candidates"], [receipts])
            self.assertEqual(board(before_read)["knowledge_refs"], [])
            self.assertNotIn('"name":"search_assets"', json.dumps(before_read[2:], separators=(",", ":")))
            self.assertEqual(json.loads(self.model.requests[5][-1]["content"])["error"]["code"], "UNDISCLOSED_METRIC")
            assert_read_verdicts(json.loads(self.model.requests[6][-1]["content"])["assets"])
            before_contract = self.model.requests[10]
            self.assertNotIn('"name":"read_knowledge_doc"', json.dumps(before_contract[2:], separators=(",", ":")))
            assert_read_verdicts(board(before_contract)["knowledge_refs"])
            self.assertEqual(self.executor.calls[0][1]["committed_contract"]["metric_ref"], receipts)

    async def test_unread_metric_candidate_blocks_ad_hoc_and_unrelated_metric(self):
        catalog = MatchedMetricCatalog()
        turns = [
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("search_assets", query="confirmed volume"),
            scripted_call("read_knowledge_doc", asset_ids=[catalog.unrelated["asset_id"]]),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("commit_query_contract", **{**CONTRACT, "metric_ref": catalog.unrelated}),
            scripted_call("read_knowledge_doc", asset_ids=[catalog.matched["asset_id"]]),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("commit_query_contract", **catalog.confirmed_contract()),
            scripted_call("execute_postgresql", sql=SQL),
        ]
        async with self.create_client(turns, catalog=catalog) as client:
            response = await client.post("/api/query", json={"question": catalog.question})

        self.assertIn("data_ready", dict(events(response)), response.text)
        feedback = [json.loads(self.model.requests[index][-1]["content"])["error"]["code"] for index in (4, 5, 7)]
        self.assertEqual(feedback, ["UNDISCLOSED_METRIC", "UNDISCLOSED_METRIC", "METRIC_REFERENCE_REQUIRED"])
        [(_, evidence, sql, _)] = self.executor.calls
        self.assertEqual(sql, SQL)
        self.assertEqual(evidence["committed_contract"]["metric_ref"], catalog.matched)

    async def test_late_metric_discovery_requires_a_corrected_contract_before_execution(self):
        old_sql = "SELECT COUNT(amount) AS total FROM public.sales"
        old_contract = {**CONTRACT, "calculation_type": "count",
                        "numerator": {"expression": "COUNT(public.sales.amount)", "output_column": "total"}}
        for submit_old_sql in (True, False):
            with self.subTest(submit_old_sql=submit_old_sql):
                catalog = MatchedMetricCatalog()
                turns = [
                    scripted_call("inspect_table_schema", table_name="public.sales"),
                    scripted_call("commit_query_contract", **old_contract),
                    scripted_call("search_assets", query="confirmed volume"),
                ]
                if submit_old_sql:
                    turns.append(scripted_call("execute_postgresql", sql=old_sql))
                turns.extend([
                    scripted_call("read_knowledge_doc", asset_ids=[catalog.matched["asset_id"]]),
                    scripted_call("commit_query_contract", **catalog.confirmed_contract()),
                    scripted_call("execute_postgresql", sql=SQL),
                ])
                async with self.create_client(turns, catalog=catalog) as client:
                    response = await client.post("/api/query", json={"question": catalog.question})

                self.assertIn("data_ready", dict(events(response)), response.text)
                [(_, evidence, sql, _)] = self.executor.calls
                self.assertEqual(sql, SQL)
                self.assertEqual(evidence["committed_contract"]["metric_ref"], catalog.matched)
                self.assertEqual(json.loads(self.model.requests[2][-1]["content"])["status"], "committed")
                if submit_old_sql:
                    rejected = json.loads(self.model.requests[4][-1]["content"])["error"]
                    self.assertEqual(rejected["code"], "UNDISCLOSED_METRIC")

    async def test_ambiguous_metric_patterns_resume_only_the_confirmed_version(self):
        reference_a = {"asset_id": "metric.usage_events", "version": "2"}
        reference_b = {"asset_id": "metric.usage_volume", "version": "3"}
        excluded_ref = {"asset_id": "metric.usage_day", "version": "1"}
        count_expression, sum_expression = "COUNT(public.sales.amount)", "SUM(public.sales.amount)"
        documents = [
            {**reference_a, "asset_type": "METRIC", "title": "Usage events",
             "intent_patterns": [{"all_of": ["completed", "usage"], "none_of": ["adjusted"]}],
             "calculation": {"calculation_type": "count", "numerator": count_expression}},
            {**reference_b, "asset_type": "METRIC", "title": "Usage volume",
             "intent_patterns": [{"all_of": ["usage", "completed"], "none_of": ["estimated"]}],
             "calculation": {"calculation_type": "sum", "numerator": sum_expression}},
            {**excluded_ref, "asset_type": "METRIC", "title": "Daily usage",
             "intent_patterns": [{"all_of": ["completed", "usage"], "none_of": ["monthly"]}]},
        ]

        class PatternCatalog(Catalog):
            async def search_assets(self, identity, *, original_question, **params):
                matches = [{"asset_id": doc["asset_id"], "version": doc["version"]} for doc in documents
                           if metric_intent_match(original_question, doc) is True]
                limit = params["limit"]
                return {"assets": [{"kind": "METRIC", **ref, "matches_original_question": True}
                                   for ref in matches[:limit]], "retrieval_mode": "lexical",
                        "additional_metric_candidates": matches[limit:]}

            async def read_knowledge_doc(self, identity, asset_ids):
                return {"assets": [doc for doc in documents if doc["asset_id"] in asset_ids]}

        contract_a = {**CONTRACT, "metric_ref": reference_a, "calculation_type": "count",
                      "numerator": {"expression": count_expression, "output_column": "total"}}
        contract_b = {**CONTRACT, "metric_ref": reference_b,
                      "numerator": {"expression": sum_expression, "output_column": "total"}}
        stale_b = {**contract_b, "metric_ref": {**reference_b, "version": "2"}}
        outcomes = []
        async with self.create_client([
            scripted_call("search_assets", query="completed usage", limit=1),
            scripted_call("read_knowledge_doc", asset_ids=[reference_a["asset_id"]]),
            scripted_call("inspect_table_schema", table_name="public.sales"),
            scripted_call("commit_query_contract", **contract_a),
            scripted_call("read_knowledge_doc", asset_ids=[reference_b["asset_id"], excluded_ref["asset_id"]]),
            scripted_call("commit_query_contract", **contract_a),
            scripted_call("commit_query_contract", **contract_a),
            scripted_call("commit_query_contract", **stale_b),
            scripted_call("commit_query_contract", **contract_b),
            scripted_call("execute_postgresql", sql=SQL),
        ], catalog=PatternCatalog(), on_tool_validation=outcomes.append) as client:
            response = await client.post("/api/query", json={"question": "Show completed monthly usage."})
            frames = dict(events(response))
            self.assertIn("clarification_required", frames, response.text)
            self.assertNotIn("data_ready", frames)
            self.assertFalse(self.executor.calls)
            pending = frames["clarification_required"]
            [question] = pending["questions"]
            self.assertEqual(question["id"], METRIC_CHOICE_QUESTION_ID)
            self.assertFalse(question["multiple"])
            [label_a, label_b] = [f"{doc['title']} ({doc['asset_id']}, {doc['version']})" for doc in documents[:2]]
            self.assertCountEqual([option["label"] for option in question["options"]], [label_a, label_b])
            [selected] = [option for option in question["options"] if option["label"] == label_b]
            path = f"/api/query/{pending['trace_id']}"
            resumed = await client.post(path + "/resume", json={"answers": {question["id"]: [selected["id"]]}})
            delivered = dict(events(resumed))
            self.assertIn("data_ready", delivered, resumed.text)
            self.assertNotIn("clarification_required", delivered)
            self.assertEqual(delivered["audit_summary"]["metric_info"], reference_b)
            self.assertEqual(delivered["audit_summary"]["clarifications"], [{
                "id": question["id"], "prompt": question["prompt"],
                "option_ids": [selected["id"]], "answer_labels": [selected["label"]],
            }])
            replay = dict(events(await client.post(path + "/continue")))
            self.assertEqual(replay["data_ready"], delivered["data_ready"])
            self.assertEqual(len(self.audit.records), 1)

        self.assertEqual([(item["outcome"], item["reason"]) for item in outcomes if item["tool"] == "commit_query_contract"], [
            ("rejected", "UNDISCLOSED_METRIC"), ("clarification", None), ("rejected", "METRIC_REFERENCE_REQUIRED"),
            ("rejected", "METRIC_REFERENCE_REQUIRED"), ("accepted", None),
        ])
        [(_, evidence, sql, _)] = self.executor.calls
        self.assertEqual(sql, SQL)
        self.assertEqual(evidence["committed_contract"]["metric_ref"], reference_b)

    def snapshot_turns(self):
        return [scripted_call("find_join_paths", tables=SNAPSHOT_TABLES),
                *(scripted_call("inspect_table_schema", table_name=table) for table in SNAPSHOT_TABLES),
                scripted_call("commit_query_contract", **{**CONTRACT, "join_path_id": "snapshot", "join_path": [SNAPSHOT_EDGE]})]

    async def test_rejects_protected_denominator_before_asking_for_a_snapshot(self):
        class ProtectedCatalog(SnapshotCatalog):
            async def inspect_table_schema(self, identity, **params):
                schema = await super().inspect_table_schema(identity, **params)
                if schema["table_name"] == SNAPSHOT_TABLES[1]:
                    schema["columns"].append({"column_name": "protected_value", "security_level": "PII"})
                return schema

        request = {**CONTRACT, "calculation_type": "ratio", "ratio_column": "rate",
                   "numerator": {"expression": "COUNT(*)", "output_column": "n"},
                   "denominator": {"expression": "COUNT(public.versions.protected_value)", "output_column": "d"},
                   "join_path_id": "snapshot", "join_path": [SNAPSHOT_EDGE]}
        calls = [*self.snapshot_turns()[:-1], scripted_call("commit_query_contract", **request)]
        async with self.create_client(calls, catalog=ProtectedCatalog()) as client:
            frames = dict(events(await client.post("/api/query", json={"question": "Report the total using one snapshot"})))
            self.assertNotIn("clarification_required", frames)
            self.assertEqual(frames["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertEqual(json.loads(self.model.requests[-1][-1]["content"])["error"]["code"], "SEMANTIC_OR_SCOPE_DRIFT")
            self.assertFalse(self.executor.calls)

    async def test_explicit_snapshot_date_is_bound_from_original_question(self):
        async with self.create_client([*self.snapshot_turns(), scripted_call("execute_postgresql", sql=SNAPSHOT_SQL)],
                                      catalog=SnapshotCatalog()) as client:
            response = await client.post("/api/query", json={"question": "2026 February total with the February 28 snapshot"})
            decoded = dict(events(response))
            self.assertIn("data_ready", decoded, response.text)
            self.assertNotIn("clarification_required", decoded)
            self.assertEqual(decoded["audit_summary"]["semantic_contract"]["snapshot_date"], "2026-02-28")

    async def test_stream_and_replay_state_the_metric_period_and_snapshot_in_the_question_language(self):
        table = SNAPSHOT_TABLES[0]
        ref = {"asset_id": "registered.approved_usage", "version": "2.1"}
        start, end, snapshot = "2026-02-01", "2026-03-01", "2026-02-28"
        field = {"table_name": table, "column_name": "posted_on"}

        class DatedMetricCatalog(SnapshotCatalog):
            async def inspect_table_schema(self, identity, **params):
                found = await super().inspect_table_schema(identity, **params)
                if found["table_name"] == table:
                    found["columns"].append({"column_name": "posted_on", "security_level": "PUBLIC", "data_type": "date"})
                return found

            async def read_knowledge_doc(self, identity, asset_ids):
                return {"assets": [{
                    **ref, "asset_type": "METRIC", "title": "Approved usage / 已核定用量",
                    "time_field": field, "intent_aliases": ["approved usage", "已核定用量"],
                }]}

        contract = {**CONTRACT, "metric_ref": ref, "join_path_id": "snapshot", "join_path": [SNAPSHOT_EDGE],
                    "time_anchor": {**field, "start_date": start, "end_date_exclusive": end}}
        statement = SNAPSHOT_SQL + f" WHERE s.posted_on >= DATE '{start}' AND s.posted_on < DATE '{end}'"
        for question, expected in (
            (f"Show February approved usage with the {snapshot} snapshot.", (
                "Approved usage / 已核定用量 (version 2.1)",
                f"{table}.posted_on from {start} (inclusive) to {end} (exclusive)",
                f"The report snapshot uses {snapshot}.",
            )),
            (f"统计 2 月已核定用量，采用 {snapshot} 快照。", (
                "已核定用量（版本 2.1）",
                f"{table}.posted_on 统计，起始日为 {start}（含），截止日为 {end}（不含）",
                f"报告使用 {snapshot} 的快照。",
            )),
        ):
            with self.subTest(question=question):
                async with self.create_client([
                    *self.snapshot_turns()[:-1], scripted_call("read_knowledge_doc", asset_ids=[ref["asset_id"]]),
                    scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=statement),
                ], catalog=DatedMetricCatalog()) as client:
                    response = await client.post("/api/query", json={"question": question})
                    frames = events(response)
                    parts = narrative_parts(frames)
                    self.assertEqual(len(parts), 4, response.text)
                    for part, phrase in zip(parts[1:], expected, strict=True):
                        self.assertTrue(part.startswith("\n"))
                        self.assertIn(phrase, part)
                    self.assertEqual([event for event, _ in frames][-7:], [
                        "data_ready", *["narrative_delta"] * 4, "audit_summary", "done",
                    ])
                    trace = response.headers["x-trace-id"]
                    replay = events(await client.post(f"/api/query/{trace}/continue"))
                    self.assertEqual(narrative_parts(replay), parts)
                    self.assertEqual(dict(replay)["data_ready"], dict(frames)["data_ready"])
                    self.assertEqual(len(self.audit.records), 1)
                    self.assertNotIn("9876543", response.text)

    async def test_snapshot_without_a_unique_date_interrupts_and_uses_confirmed_date(self):
        for question, options in (
            ("Report the total using one snapshot", []),
            ("Report the total using one snapshot, from 2026-02-01 to 2026-02-28", ["2026-02-01", "2026-02-28"]),
        ):
            with self.subTest(question=question):
                first_commit = self.snapshot_turns()
                async with self.create_client([
                    *first_commit, first_commit[-1], scripted_call("execute_postgresql", sql=SNAPSHOT_SQL),
                ], catalog=SnapshotCatalog()) as client:
                    response = await client.post("/api/query", json={"question": question})
                    clarification = dict(events(response))["clarification_required"]
                    query = clarification["questions"][0]
                    self.assertEqual(query["id"], "snapshot-date")
                    self.assertEqual([option["id"] for option in query["options"]], options)
                    if not options:
                        self.assertEqual(query["input_type"], "date")
                    self.assertFalse(self.executor.calls)
                    resume = f"/api/query/{clarification['trace_id']}/resume"
                    invalid = await client.post(resume, json={"answers": {query["id"]: ["2026-02-30"]}})
                    self.assertEqual(invalid.status_code, 422)
                    response = await client.post(resume, json={"answers": {query["id"]: ["2026-02-28"]}})
                    decoded = dict(events(response))
                    self.assertIn("data_ready", decoded, response.text)
                    audit = decoded["audit_summary"]
                    self.assertEqual(audit["semantic_contract"]["snapshot_date"], "2026-02-28")
                    self.assertEqual(audit["clarifications"][0]["option_ids"], ["2026-02-28"])


class ContractGuards(unittest.TestCase):
    def test_metric_qualifier_covers_the_shared_alias_only_at_the_same_occurrence(self):
        def asset(name, aliases):
            return {"asset_id": name, "version": "2", "asset_type": "METRIC", "intent_aliases": aliases}

        metrics = [asset("a", ["active total", "planned active total"]),
                   asset("b", ["active total", "member total"]), asset("c", ["member total"])]
        for question, expected in (
            ("Show the planned active total.", ["a"]),
            ("I need the active total, not the planned active total.", ["a", "b"]),
            ("Show the planned active total and member total.", ["b", "c"]),
        ):
            with self.subTest(question=question):
                choices = shared_metric_choices(question, metrics, ("b", "2"))
                self.assertEqual([doc["asset_id"] for doc in choices], expected)

        current = {**initial_evidence(), "knowledge_refs": metrics}
        with self.assertRaises(AgentError) as absent_ref:
            AnalyticsGraph.metric_choices("What is the active total?", current, None)
        self.assertEqual(absent_ref.exception.code, "METRIC_REFERENCE_REQUIRED")
        current["clarifications"] = [{"id": METRIC_CHOICE_QUESTION_ID, "option_ids": ["unavailable"]}]
        with self.assertRaises(AgentError) as missing_choice:
            AnalyticsGraph.metric_choices("What is the active total?", current, None)
        self.assertEqual(missing_choice.exception.code, "UNDISCLOSED_METRIC")

    def test_scalar_label_requires_one_declared_numeric_measure(self):
        contract = {**CONTRACT, "numerator": {"expression": "SUM(public.sales.amount)", "output_column": "total"}}
        result = {"columns": ["total"], "column_types": ["numeric"], "rows": [["0.00"]], "is_truncated": False}
        self.assertEqual(summary_measure_column(result, contract), "total")
        for invalid in (
            {**result, "column_types": ["text"]}, {**result, "columns": ["different"]},
            {**result, "rows": []}, {**result, "rows": [[1], [2]]}, {**result, "is_truncated": True},
        ):
            with self.subTest(result=invalid):
                self.assertIsNone(summary_measure_column(invalid, contract))
        self.assertIsNone(summary_measure_column(result, {**contract, "group_by": [{"output_column": "region"}]}))
        self.assertIsNone(summary_measure_column(result, CONTRACT))

    def test_narrative_keeps_open_date_bounds_and_the_disclosed_grouping(self):
        table = "public.observations"
        contract = {"grain": "day", "calculation_type": "count", "group_by": [{"output_column": "area"}]}
        state = {"execution": {"row_count": 20, "is_truncated": True}, "request": {"question": "Show counts."},
                 "evidence": {"committed_contract": contract, "knowledge_refs": []}}
        for bound, expected in (
            ({"start_date": "2026-02-01"}, "from 2026-02-01 (inclusive)"),
            ({"end_date_exclusive": "2026-05-01"}, "before 2026-05-01"),
        ):
            with self.subTest(bound=bound):
                contract["time_anchor"] = {"table_name": table, "column_name": "observed_on", **bound}
                count, grouping, period = final_narrative(state)
                self.assertIn("Only the first 20 rows", count)
                self.assertEqual(grouping, "The result groups by area.")
                self.assertIn(expected, period)

    def test_only_ratio_requires_a_denominator(self):
        omitted = {field: value for field, value in CONTRACT.items() if field != "denominator"}
        explicit = authorize_contract(initial_evidence(), SemanticContract.model_validate(CONTRACT))
        self.assertEqual(authorize_contract(initial_evidence(), SemanticContract.model_validate(omitted)), explicit)
        self.assertIsNone(explicit["denominator"])

        schema = next(tool["function"]["parameters"] for tool in model_tools()
                      if tool["function"]["name"] == "commit_query_contract")
        self.assertNotIn("denominator", schema["required"])
        self.assertIn("time_anchor", schema["required"])
        self.assertIn("metric_ref", schema["required"])

        denominator = {"expression": "COUNT(*)", "output_column": "den"}
        with self.assertRaisesRegex(ValueError, "require calculation_type=ratio"):
            SemanticContract.model_validate({**omitted, "denominator": denominator})
        ratio = {**omitted, "calculation_type": "ratio", "ratio_column": "rate",
                 "numerator": {"expression": "COUNT(*)", "output_column": "num"}}
        for invalid in (ratio, {**ratio, "denominator": None}):
            with self.assertRaises(ValidationError) as raised:
                SemanticContract.model_validate(invalid)
            self.assertEqual([item["loc"] for item in raised.exception.errors()], [("denominator",)])
        bound = authorize_contract(initial_evidence(), SemanticContract.model_validate({**ratio, "denominator": denominator}))
        self.assertEqual(bound["denominator"], denominator)

    def test_grouped_measure_contract_keeps_legacy_shape_and_locks_dimensions(self):
        table = "public.sales"
        evidence = initial_evidence()
        evidence["unlocked_columns"][table] = {"amount": "PUBLIC", "ordered_at": "PUBLIC"}
        old = authorize_contract(evidence, SemanticContract.model_validate(CONTRACT))
        self.assertNotIn("group_by", old)
        prior = {**evidence, "committed_contract": old}
        self.assertEqual(authorize_contract(prior, SemanticContract.model_validate({**CONTRACT, "group_by": []})), old)

        month = {"expression": f"TO_CHAR({table}.ordered_at, 'YYYY-MM')", "output_column": "month"}
        measure = {"expression": f"SUM({table}.amount)", "output_column": "total"}
        request = {**CONTRACT, "numerator": measure, "group_by": [month]}
        contract = SemanticContract.model_validate(request)
        secured = authorize_contract(evidence, contract)
        self.assertEqual(secured["group_by"], [month])
        locked = {**evidence, "committed_contract": secured}
        self.assertEqual(authorize_contract(locked, contract), secured)
        changed = {**request, "group_by": [{**month, "output_column": "period"}]}
        with self.assertRaises(AgentError) as conflict:
            authorize_contract(locked, SemanticContract.model_validate(changed))
        self.assertEqual(conflict.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
        with self.assertRaises(ValueError):
            SemanticContract.model_validate({**request, "numerator": None})
        with self.assertRaises(ValueError):
            SemanticContract.model_validate({**request, "group_by": [{**month, "output_column": "total"}]})

    def test_versioned_auxiliary_source_policy_is_sealed_in_the_contract(self):
        table = "telemetry.calibrations"
        policy = {"table_name": table, "required_filters": [f"{table}.verified = TRUE"],
                  "aggregate_by": ["device_id"], "join_type": "LEFT"}
        evidence = initial_evidence()
        evidence["unlocked_columns"][table] = {"verified": "PUBLIC", "device_id": "PUBLIC", "observed_on": "PUBLIC"}
        metric = {"asset_id": "telemetry.corrected_readings", "version": "1.2"}
        evidence["knowledge_refs"] = [{**metric, "asset_type": "METRIC", "source_policies": [policy]}]
        requested_filter = {"table_name": table, "predicate": f"{table}.observed_on < '2026-11-01'"}
        contract = SemanticContract.model_validate({**CONTRACT, "metric_ref": metric, "source_filters": [requested_filter]})
        secured = authorize_contract(evidence, contract)
        self.assertEqual(secured["source_policies"], [policy])
        self.assertEqual(secured["cohort_filters"], [])
        self.assertEqual(secured["source_filters"], [
            {"table_name": table, "predicate": policy["required_filters"][0]}, requested_filter,
        ])

    def test_conditional_relationship_is_bound_to_the_selected_catalog_role(self):
        raw_edge = {"src_table": "inventory.assets", "src_col": "code", "dst_table": "inventory.history", "dst_col": "code"}
        edge = JoinEdge.model_validate(raw_edge)
        plans = []
        for role, field in (("received", "received_at"), ("closed", "closed_at")):
            plans.append({"path_id": role, "edges": [{
                **raw_edge, "relation_key": role, "join_type": "LEFT",
                "on_predicates": [f"inventory.assets.{field} >= inventory.history.valid_from"],
                "on_fields": [{"table_name": "inventory.assets", "column_name": field},
                              {"table_name": "inventory.history", "column_name": "valid_from"}],
            }]})
        evidence = initial_evidence()
        evidence["join_paths"] = plans
        evidence["unlocked_columns"] = {
            "inventory.assets": {field: "PUBLIC" for field in ("code", "received_at", "closed_at")},
            "inventory.history": {field: "PUBLIC" for field in ("code", "valid_from")},
        }
        contract = SemanticContract.model_validate({**CONTRACT, "join_path": [raw_edge]})
        with self.assertRaises(AgentError) as ambiguous:
            authorize_contract(evidence, contract)
        self.assertEqual(ambiguous.exception.code, "AMBIGUOUS_JOIN")

        evidence["clarifications"] = [{"id": "join-catalog", "option_ids": ["closed"]}]
        state = {"evidence": evidence, "ambiguous_groups": {"join-catalog": ["received", "closed"]}}
        path_id = AnalyticsGraph.inferred_confirmed_path(state, [edge])
        self.assertEqual(path_id, "closed")
        secured = authorize_contract(evidence, contract.model_copy(update={"join_path_id": path_id}))
        self.assertEqual(secured["join_rules"][0]["on_predicates"], plans[1]["edges"][0]["on_predicates"])
        chosen = {edge.pair}
        self.assertTrue(AnalyticsGraph.confirmed_edges(state, chosen, path_id))
        self.assertFalse(AnalyticsGraph.confirmed_edges(state, chosen, "received"))

    def test_same_gateway_applies_the_selected_catalog_business_rule(self):
        table = "telemetry.measurements"
        reviewed = "telemetry.measurements.quality = 'reviewed'"
        active = "telemetry.measurements.archived = FALSE"
        evidence = initial_evidence()
        evidence["unlocked_columns"][table] = {"quality": "PUBLIC", "archived": "PUBLIC", "sample_size": "PUBLIC"}
        evidence["disclosed_schemas"][table] = {"columns": [
            {"column_name": "quality", "security_level": "PUBLIC", "is_enum_like": True},
        ]}
        optional = "telemetry.measurements.sample_size > 10"
        definitions = [{"asset_type": "METRIC", "asset_id": asset_id, "version": "2.0", "required_filters": [predicate]}
                       for asset_id, predicate in (("telemetry.reviewed", reviewed), ("telemetry.active", active))]
        evidence["knowledge_refs"] = definitions

        for definition, predicate, other in ((definitions[0], reviewed, active), (definitions[1], active, reviewed)):
            with self.subTest(metric=definition["asset_id"]):
                metric = {key: definition[key] for key in ("asset_id", "version")}
                contract = SemanticContract.model_validate({**CONTRACT, "metric_ref": metric, "cohort_filters": [optional]})
                guarded = {**evidence, "committed_contract": authorize_contract(evidence, contract)}
                self.assertEqual(guarded["committed_contract"]["metric_filters"], [predicate])
                self.assertEqual(guarded["committed_contract"]["cohort_filters"], [predicate, optional])
                base = "SELECT COUNT(*) AS total FROM telemetry.measurements WHERE "
                valid = check_query(base + predicate + " AND " + optional, guarded)
                with self.assertRaises(AgentError):
                    check_query(base + other + " AND " + optional, guarded)
                candidates = diagnostic_candidates({**guarded, "empty_main_sql": valid.sql})
                self.assertEqual(len(candidates), 1)
                self.assertIn('"quality"' if predicate == reviewed else '"archived"', candidates[0])
                self.assertNotIn('"sample_size"', candidates[0])

        unregistered = authorize_contract(evidence, SemanticContract.model_validate(CONTRACT))
        self.assertEqual(unregistered["metric_filters"], [])

    def test_metric_time_field_overrides_the_partition_field(self):
        evidence = initial_evidence()
        evidence["unlocked_columns"]["public.sales"] = {"paid_on": "PUBLIC", "entered_on": "PUBLIC"}
        evidence["knowledge_refs"].append({
            "asset_type": "METRIC", "asset_id": "sales.gross", "version": "1.0",
            "time_field": {"table_name": "public.sales", "column_name": "paid_on"},
        })
        anchor = {"table_name": "public.sales", "column_name": "paid_on", "start_date": "2026-01-01",
                  "end_date_exclusive": "2026-04-01"}
        metric = {"asset_id": "sales.gross", "version": "1.0"}
        valid = SemanticContract.model_validate({**CONTRACT, "metric_ref": metric, "time_anchor": anchor})
        self.assertEqual(authorize_contract(evidence, valid)["time_anchor"], anchor)
        wrong = SemanticContract.model_validate({**CONTRACT, "metric_ref": metric,
                                                 "time_anchor": {**anchor, "column_name": "entered_on"}})
        with self.assertRaises(AgentError) as raised:
            authorize_contract(evidence, wrong)
        self.assertEqual(raised.exception.code, "INCORRECT_METRIC_TIME_ANCHOR")

    def test_gateway_guides_agent_to_the_missing_bridge_schema(self):
        evidence = initial_evidence()
        edge = {"src_table": "public.sales", "src_col": "account_id", "dst_table": "public.accounts",
                "dst_col": "account_id", "relation_key": "sales_accounts"}
        evidence["unlocked_columns"]["public.sales"] = {"account_id": "PUBLIC"}
        evidence["join_paths"] = [{"path_id": "through_account", "edges": [edge]}]
        contract = SemanticContract.model_validate({
            **CONTRACT, "join_path": [{key: value for key, value in edge.items() if key != "relation_key"}],
        })
        with self.assertRaisesRegex(AgentError, "public.accounts") as raised:
            authorize_contract(evidence, contract)
        self.assertEqual(raised.exception.code, "UNDISCLOSED_JOIN_FIELDS")


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_issuer_signature_and_audience(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        class SigningKey:
            key = private_key.public_key()

        class JWKS:
            def get_signing_key_from_jwt(self, token):
                return SigningKey()

        settings = Settings(
            _env_file=None, metadata_dsn="postgresql://unused", business_dsn="postgresql://unused",
            checkpoint_dsn="postgresql://unused", oidc_issuer="https://sso.example.test",
            oidc_jwks_url="https://sso.example.test/jwks", oidc_audience="analytics-api",
            chat_base_url="https://model.example.test/v1", chat_model="example-model",
            chat_api_key="local-test", data_key="local-test",
        )
        verifier = OIDCVerifier(settings, JWKS())
        now = int(time.time())
        claims = {"iss": settings.oidc_issuer, "aud": settings.oidc_audience, "sub": OWNER.user_id, "iat": now,
                  "exp": now + 60, "roles": list(OWNER.roles), "allowed_org_ids": list(OWNER.allowed_org_ids)}
        identity = await verifier.verify(jwt.encode(claims, private_key, algorithm="RS256"))
        self.assertEqual(identity.scope_fingerprint, OWNER.scope_fingerprint)
        for changed in ({"aud": "a-different-api"}, {"iss": "https://other.example.test"}, {"exp": now - 60}):
            with self.assertRaises(AgentError) as error:
                await verifier.verify(jwt.encode({**claims, **changed}, private_key, algorithm="RS256"))
            self.assertEqual(error.exception.code, "UNAUTHENTICATED")
