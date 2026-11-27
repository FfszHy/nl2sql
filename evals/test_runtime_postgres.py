import asyncio
import json
import os
import time
import unittest
from collections import Counter
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
import httpx
import jwt
import psycopg
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from sqlalchemy import text

from app.admin import migrate
from app.api.auth import OIDCVerifier
from app.api.runtime import Runtime, checkpoint_serializer, open_runtime
from app.audit.store import AuditStore, ResultStore
from app.core.config import Settings
from app.core.errors import AgentError
from app.core.graph import AnalyticsGraph
from app.core.grounding import metric_option_id
from app.core.state import SemanticContract, initial_evidence
from app.db import onboarding
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import CATALOG_PUBLICATION_LOCK, create_metadata_engine
from app.main import create_app
from app.middleware.ast_checker import check_query
from app.middleware.tool_guard import authorize_contract
from app.tools.discovery import Catalog
from app.tools.pg_executor import PostgresExecutor
from app.tools.probing import ProbeTools
from app.tools.schema import SchemaTools
from evals.test_runtime import CONTRACT, OWNER, Script, Verifier, events, narrative_parts, scripted_call


DSN = os.getenv("TEST_EDA_POSTGRES_DSN")
PROXY_DSN = os.getenv("TEST_PG_GATEWAY_PROXY_DSN")
REPEAT_METRIC = {"asset_id": "retention.repeat_rate", "version": "1.0"}
ELIGIBLE_METRIC = {"asset_id": "retention.eligible_total", "version": "2.0"}


@unittest.skipUnless(DSN, "requires a dedicated PostgreSQL test database with pgvector and role creation")
class PostgresRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = Fernet.generate_key().decode()
        self.settings = Settings(
            _env_file=None, metadata_dsn=DSN, checkpoint_dsn=DSN, business_dsn=DSN,
            oidc_issuer="https://sso.example.test", oidc_jwks_url="https://sso.example.test/jwks",
            oidc_audience="analytics-api", chat_base_url="https://model.example.test/v1", chat_model="example-model",
            chat_api_key="fixture", data_key=self.key,
        )
        await migrate(self.settings)
        await migrate(self.settings)
        suffix = uuid4().hex[:12]
        self.schema = f"eda_fixture_{suffix}"
        self.role = f"eda_fixture_ro_{suffix}"
        self.table = f"{self.schema}.monthly_retention"
        self.history = f"{self.schema}.qualification_history"
        self.repeat_calculation = {"calculation_type": "ratio", "numerator": f"SUM({self.table}.repurchased)",
                                   "denominator": f"SUM({self.table}.eligible)"}
        self.eligible_calculation = {"calculation_type": "sum", "numerator": f"SUM({self.table}.eligible)",
                                     "denominator": None}
        self.on_predicates = [
            f"{self.table}.month >= {self.history}.valid_from",
            f"({self.history}.valid_until IS NULL OR {self.table}.month < {self.history}.valid_until)",
        ]
        async with await psycopg.AsyncConnection.connect(DSN) as conn:
            await conn.execute(sql.SQL("""
                CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS;
                CREATE SCHEMA {schema};
                CREATE TABLE {table} (organization text, month date, eligible integer, repurchased integer, email text);
                INSERT INTO {table} VALUES
                    ('east', '2026-01-01', 4, 1, 'east@example.test'),
                    ('east', '2026-02-01', 3, 0, 'zero@example.test'),
                    ('east', '2026-03-01', 0, 0, 'empty@example.test'),
                    ('west', '2026-01-01', 999, 999, 'west@example.test');
                CREATE TABLE {history} (organization text, valid_from date, valid_until date, classification text);
                INSERT INTO {history} VALUES
                    ('east', '2025-01-01', '2026-02-01', 'historical'),
                    ('east', '2026-02-01', '2026-03-01', 'active'),
                    ('west', '2025-01-01', NULL, 'west only');
                ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
                ALTER TABLE {history} ENABLE ROW LEVEL SECURITY;
                CREATE POLICY tenant_read ON {table} FOR SELECT TO {role} USING (
                    organization IN (SELECT jsonb_array_elements_text(
                        nullif(current_setting('app.allowed_org_ids', true), '')::jsonb
                    ))
                );
                CREATE POLICY tenant_history_read ON {history} FOR SELECT TO {role} USING (
                    organization IN (SELECT jsonb_array_elements_text(
                        nullif(current_setting('app.allowed_org_ids', true), '')::jsonb
                    ))
                );
                GRANT USAGE ON SCHEMA {schema} TO {role};
                GRANT SELECT ON {table}, {history} TO {role};
            """).format(role=sql.Identifier(self.role), schema=sql.Identifier(self.schema),
                        table=sql.Identifier(self.schema, "monthly_retention"),
                        history=sql.Identifier(self.schema, "qualification_history")))
        self.engine = create_metadata_engine(DSN)
        self.addAsyncCleanup(self.engine.dispose)
        self.addAsyncCleanup(self.remove_fixture)
        manifest = CatalogManifest.model_validate({
            "domains": [{"domain_id": "retention", "domain_name_zh": "留存", "domain_name_en": "Retention",
                         "description": "Cohort reporting", "acl_roles": ["sales"]}],
            "tables": [{"table_name": self.table, "domain_id": "retention", "summary": "Monthly repeat rate",
                        "grain": "organization, month", "acl_roles": ["sales"], "columns": {
                            "organization": {"security_level": "PUBLIC"},
                            "month": {"security_level": "PUBLIC", "is_time_key": True},
                            "eligible": {"security_level": "PUBLIC"}, "repurchased": {"security_level": "PUBLIC"},
                            "email": {"security_level": "PII"},
                        }}, {"table_name": self.history, "domain_id": "retention", "summary": "Versioned qualifications",
                             "grain": "organization, valid_from", "acl_roles": ["sales"],
                             "default_column_security": "PUBLIC"}],
            "relationships": [{
                "relation_key": "qualification_at_measurement", "src_table": self.table, "dst_table": self.history,
                "column_pairs": [["organization", "organization"]], "join_type": "LEFT",
                "on_predicates": self.on_predicates, "semantic_desc": "Qualification valid on the measurement month",
                "role_aliases": ["at each measurement month"],
                "acl_roles": ["sales"],
            }, {
                "relation_key": "qualification_future", "src_table": self.table, "dst_table": self.history,
                "column_pairs": [["organization", "organization"]], "join_type": "LEFT",
                "on_predicates": [f"{self.table}.month <= {self.history}.valid_from"],
                "semantic_desc": "Qualification beginning with or after the measurement month",
                "role_aliases": ["future qualifications"],
                "acl_roles": ["sales"],
            }],
            "knowledge": [{
                **ref, "asset_type": "METRIC", "title": title, "content": title, "anchor_tables": [self.table],
                "acl_roles": ["sales"], "intent_aliases": [title], "calculation": calculation,
            } for ref, title, calculation in (
                (REPEAT_METRIC, "Monthly repeat rate", self.repeat_calculation),
                (ELIGIBLE_METRIC, "Eligible total", self.eligible_calculation),
            )],
        })
        self.catalog_manifest = manifest
        await refresh_catalog(self.engine, self.engine, manifest, None)

    async def remove_fixture(self):
        async with self.engine.begin() as conn:
            # Only the dedicated test database catalog is replaced in this opt-in suite.
            anchors = {"tables": [self.table, self.history]}
            await conn.execute(text("DELETE FROM public.meta_knowledge_assets WHERE anchor_tables && :tables"), anchors)
            await conn.execute(text("DELETE FROM public.meta_relations WHERE src_table = ANY(:tables)"), anchors)
            await conn.execute(text("DELETE FROM public.meta_columns WHERE table_name = ANY(:tables)"), anchors)
            await conn.execute(text("DELETE FROM public.meta_tables WHERE table_name = ANY(:tables)"), anchors)
            await conn.execute(text("DELETE FROM public.meta_domains WHERE domain_id = 'retention'"))
        async with await psycopg.AsyncConnection.connect(DSN) as conn:
            await conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
            await conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(self.role)))

    @asynccontextmanager
    async def http(self, turns, *, timeout=30, verifier=None):
        async with AsyncPostgresSaver.from_conn_string(DSN, serde=checkpoint_serializer(self.key)) as checkpoint:
            async with asyncpg.create_pool(DSN, min_size=1, max_size=2, statement_cache_size=0) as pool:
                model = Script(turns)
                catalog = Catalog(self.engine, None)
                executor = PostgresExecutor(pool, self.role)
                audit = AuditStore(self.engine)
                results = ResultStore(self.engine, self.key, 900)
                graph = AnalyticsGraph(model, catalog, SchemaTools(self.engine, None), ProbeTools(executor, self.engine),
                                       executor, results, audit.catalog_generation).compile(checkpoint)
                app = create_app(Runtime(graph, results, audit, verifier or Verifier(), timeout))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                             headers={"Authorization": "Bearer owner"}) as client:
                    yield client, model

    async def test_signed_user_timezones_bind_the_same_date_window_to_local_timestamp_midnight(self):
        table = sql.Identifier(self.schema, "monthly_retention")
        async with await psycopg.AsyncConnection.connect(DSN) as connection:
            await connection.execute(sql.SQL("ALTER TABLE {} ADD COLUMN recorded_at timestamptz").format(table))
            await connection.execute(sql.SQL("""
                UPDATE {} SET recorded_at = CASE
                    WHEN organization = 'west' THEN TIMESTAMPTZ '2026-02-01 04:00:00+00'
                    WHEN month = DATE '2026-01-01' THEN TIMESTAMPTZ '2026-01-31 16:00:00+00'
                    WHEN month = DATE '2026-02-01' THEN TIMESTAMPTZ '2026-02-01 16:00:00+00'
                END
            """).format(table))
        manifest = self.catalog_manifest.model_dump()
        manifest["tables"][0]["columns"]["recorded_at"] = {"security_level": "PUBLIC", "is_time_key": True}
        await refresh_catalog(self.engine, self.engine, CatalogManifest.model_validate(manifest), None)

        anchor = {"table_name": self.table, "column_name": "recorded_at",
                  "start_date": "2026-02-01", "end_date_exclusive": "2026-02-02"}
        contract = {**CONTRACT, "time_anchor": anchor,
                    "numerator": {"expression": f"SUM({self.table}.eligible)", "output_column": "total"}}
        statement = (f"SELECT SUM(eligible) AS total FROM {self.table} "
                     "WHERE recorded_at >= DATE '2026-02-01' AND recorded_at < DATE '2026-02-02'")
        turns = [
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=statement),
        ]
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        verification_key = SimpleNamespace(key=key.public_key())
        verifier = OIDCVerifier(self.settings)
        verifier.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: verification_key)
        issued = int(time.time())

        async with self.http(turns * 2, verifier=verifier) as (client, model):
            sql_hashes = set()
            for index, (zone, expected) in enumerate((("Asia/Shanghai", 4), ("UTC", 3))):
                with self.subTest(zone=zone):
                    token = jwt.encode({
                        "iss": self.settings.oidc_issuer, "aud": self.settings.oidc_audience, "sub": f"east-analyst-{index}",
                        "iat": issued, "exp": issued + 300, "roles": ["sales"], "allowed_org_ids": ["east"],
                        "locale": "en-US", "zoneinfo": zone,
                    }, key, algorithm="RS256")
                    headers = {"Authorization": f"Bearer {token}"}
                    response = await client.post("/api/query", headers=headers, json={
                        "question": "What was the recorded population total for February 1, 2026 in my time zone?",
                    })
                    frames = dict(events(response))
                    self.assertIn("data_ready", frames, response.text)
                    result_id = frames["data_ready"]["result_id"]
                    result = await client.get(f"/api/results/{result_id}", headers=headers)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()["rows"], [[expected]])
                    self.assertIn(f" ({zone}). Display locale", model.requests[index * len(turns)][0]["content"])
                    audit = frames["audit_summary"]
                    self.assertEqual(audit["semantic_contract"]["time_anchor"], anchor)
                    self.assertEqual(audit["execution"]["business_timezone"], zone)
                    sql_hashes.add(audit["execution"]["sql_hash"])
            self.assertEqual(len(sql_hashes), 1)
            self.assertEqual(len(model.requests), 2 * len(turns))

    async def test_secure_result_keeps_numeric_types_and_exact_values_after_replay(self):
        count = "9223372036854775807"
        amount = "12345678901234567890.1234500"
        statement = (f"SELECT '{count}'::bigint AS unit_count, '{count}'::text AS product_code, "
                     f"'{amount}'::numeric AS amount FROM {self.table} LIMIT 1")
        async with self.http([
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **{**CONTRACT, "calculation_type": "other"}),
            scripted_call("execute_postgresql", sql=statement),
        ]) as (client, _):
            response = await client.post("/api/query", json={"question": "Show the typed fixture values."})
            result_event = dict(events(response))["data_ready"]
            self.assertNotIn("numeric_columns", result_event)
            self.assertNotIn('"rows":', response.text)
            result_path = f"/api/results/{result_event['result_id']}"
            expected = {"columns": ["unit_count", "product_code", "amount"],
                        "rows": [[count, count, amount]], "is_truncated": False,
                        "numeric_columns": ["unit_count", "amount"]}
            self.assertEqual((await client.get(result_path)).json(), expected)
            replay = await client.post(f"/api/query/{response.headers['x-trace-id']}/continue")
            self.assertEqual(dict(events(replay))["data_ready"], result_event)
            self.assertEqual((await client.get(result_path)).json(), expected)

    async def test_explicit_ratio_total_repairs_projection_against_postgresql(self):
        contract = {
            **CONTRACT, "calculation_type": "ratio", "group_by": [], "ratio_column": "rate",
            "numerator": {"expression": f"SUM({self.table}.repurchased)", "output_column": "num"},
            "denominator": {"expression": f"SUM({self.table}.eligible)", "output_column": "den"},
        }
        statement = (f"WITH inputs AS (SELECT SUM(repurchased) AS num, SUM(eligible) AS den, MAX(eligible) AS helper "
                     f"FROM {self.table}) SELECT num, den, num::numeric / NULLIF(den, 0) AS rate FROM inputs")
        async with self.http([
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=statement.replace("AS rate FROM", "AS rate, helper FROM")),
            scripted_call("execute_postgresql", sql=statement),
        ]) as (client, model):
            response = await client.post("/api/query", json={"question": "Return the total observed share and its two components."})
            decoded = dict(events(response))
            self.assertIn("data_ready", decoded, response.text)
            latest_observation = json.loads(model.requests[-1][-1]["content"])
            self.assertEqual(latest_observation["error"]["validation_rule"], "result_projection")
            self.assertEqual(decoded["audit_summary"]["semantic_contract"]["output_columns"], ["num", "den", "rate"])
            result = await client.get(f"/api/results/{decoded['data_ready']['result_id']}")
            self.assertEqual(result.json()["columns"], ["num", "den", "rate"])
            self.assertEqual(result.json()["rows"], [[1, 7, "0.14285714285714285714"]])

    async def test_durable_resume_real_rls_ratio_result_encryption_and_immutable_audit(self):
        question = "Monthly repeat rate by purchase month"
        clarification = scripted_call("ask_clarification", questions=[{
            "id": "period", "prompt": "Which period should be used?",
            "options": [{"id": "purchase", "label": "Purchase month"}, {"id": "settlement", "label": "Settlement month"}],
        }])
        async with self.http([
            scripted_call("search_assets", query="monthly repeat rate"),
            scripted_call("read_knowledge_doc", asset_ids=[REPEAT_METRIC["asset_id"]]),
            scripted_call("inspect_table_schema", table_name=self.table), clarification,
        ]) as (client, _):
            first = dict(events(await client.post("/api/query", json={"question": question})))
            trace_id = first["clarification_required"]["trace_id"]

        contract = {"metric_ref": REPEAT_METRIC, "calculation_type": "ratio", "grain": "purchase month",
                    "numerator": {"expression": "SUM(repurchased)", "output_column": "numerator"},
                    "denominator": {"expression": "SUM(eligible)", "output_column": "denominator"},
                    "ratio_column": "ratio", "time_anchor": {"table_name": self.table, "column_name": "month"},
                    "point_in_time_rule": None,
                    "join_path": [], "cohort_filters": []}
        statement = ("SELECT month, SUM(repurchased) AS numerator, SUM(eligible) AS denominator, "
                     f"SUM(repurchased)::numeric / NULLIF(SUM(eligible), 0) AS ratio FROM {self.table} "
                     "GROUP BY month ORDER BY month")

        async with self.http([
            scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=statement),
        ]) as (client, model):
            original = await client.post(f"/api/query/{trace_id}/resume", json={"answers": {"period": ["purchase"]}})
            result_events = dict(events(original))
            self.assertIn("data_ready", result_events, original.text)
            self.assertEqual(result_events["audit_summary"]["semantic_contract"]["metric_calculation"], self.repeat_calculation)
            self.assertNotIn("east@example.test", original.text)
            self.assertNotIn('"rows":', original.text)
            self.assertIn("Purchase month", str(model.requests[0]))
            result_id = result_events["data_ready"]["result_id"]
            body = (await client.get(f"/api/results/{result_id}")).json()
            self.assertEqual(body["columns"], ["month", "numerator", "denominator", "ratio"])
            self.assertEqual([row[:3] for row in body["rows"]], [
                ["2026-01-01", 1, 4], ["2026-02-01", 0, 3], ["2026-03-01", 0, 0],
            ])
            self.assertEqual([Decimal(body["rows"][0][3]), Decimal(body["rows"][1][3]), body["rows"][2][3]],
                             [Decimal("0.25"), Decimal(0), None])
            self.assertEqual((await client.get(f"/api/results/{result_id}", headers={"Authorization": "Bearer other"})).status_code, 404)
            replay = dict(events(await client.post(f"/api/query/{trace_id}/continue")))
            self.assertEqual(replay["data_ready"]["result_id"], result_id)

            async with self.engine.begin() as conn:
                await conn.execute(text("""
                    UPDATE public.query_results SET expires_at = clock_timestamp() - interval '1 second'
                    WHERE result_id = CAST(:result_id AS uuid)
                """), {"result_id": result_id})
            expired = await client.get(f"/api/results/{result_id}")
            self.assertEqual(expired.status_code, 404)
            self.assertEqual(expired.json()["code"], "RESULT_NOT_FOUND")
            completed = await client.get(f"/api/query/{trace_id}")
            self.assertEqual(completed.json()["status"], "completed")
            replay = dict(events(await client.post(f"/api/query/{trace_id}/continue")))
            self.assertEqual(replay["audit_summary"]["execution"]["returned_rows"], 3)
            self.assertIn("SUM", replay["audit_summary"]["sql"])

        async with self.engine.connect() as conn:
            self.assertEqual(await conn.scalar(text("""
                SELECT count(*) FROM public.audit_query_logs WHERE trace_id = CAST(:trace AS uuid)
            """), {"trace": trace_id}), 1)
            ciphertext = await conn.scalar(text("""
                SELECT ciphertext FROM public.query_results WHERE trace_id = CAST(:trace AS uuid)
            """), {"trace": trace_id})
            self.assertNotIn(b"2026-01-01", ciphertext)
            self.assertIn(b"2026-01-01", Fernet(self.key.encode()).decrypt(ciphertext))
            self.assertFalse(await conn.scalar(text("""
                SELECT EXISTS (SELECT 1 FROM public.checkpoints WHERE thread_id = :trace
                AND checkpoint::text LIKE '%Monthly repeat rate by purchase month%')
            """), {"trace": trace_id}))

        with self.assertRaisesRegex(psycopg.Error, "append-only"):
            async with await psycopg.AsyncConnection.connect(DSN) as conn:
                await conn.execute("DELETE FROM public.audit_query_logs WHERE trace_id = %s", (trace_id,))

    async def test_published_metric_measure_must_match_contract_and_executed_projection(self):
        correct = {**CONTRACT, "metric_ref": ELIGIBLE_METRIC,
                   "numerator": {"expression": f"SUM({self.table}.eligible)", "output_column": "total"}}
        wrong = {**correct, "numerator": {"expression": f"SUM({self.table}.repurchased)", "output_column": "total"}}
        wrong_sql = f"SELECT SUM(repurchased) AS total FROM {self.table}"
        extra_sql = f"SELECT SUM(eligible) AS total, COUNT(*) AS incidental FROM {self.table}"
        sql = f"WITH amounts AS (SELECT SUM(eligible) AS quantity FROM {self.table}) SELECT quantity AS total FROM amounts"
        async with self.http([
            scripted_call("read_knowledge_doc", asset_ids=[ELIGIBLE_METRIC["asset_id"]]),
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **wrong),
            scripted_call("commit_query_contract", **{**correct, "metric_ref": None}),
            scripted_call("commit_query_contract", **correct),
            scripted_call("execute_postgresql", sql=wrong_sql),
            scripted_call("execute_postgresql", sql=extra_sql),
            scripted_call("execute_postgresql", sql=sql),
        ]) as (client, model):
            response = await client.post("/api/query", json={"question": "What was the eligible total?"})
            decoded = dict(events(response))
            self.assertIn("data_ready", decoded, response.text)
            self.assertIn("METRIC_CALCULATION_MISMATCH", model.requests[3][-1]["content"])
            self.assertIn("METRIC_REFERENCE_REQUIRED", model.requests[4][-1]["content"])
            self.assertIn("SEMANTIC_OR_SCOPE_DRIFT", model.requests[6][-1]["content"])
            self.assertIn("declared measures and result dimensions", model.requests[7][-1]["content"])
            self.assertEqual(decoded["audit_summary"]["semantic_contract"]["metric_calculation"], self.eligible_calculation)
            audited_sql = decoded["audit_summary"]["sql"]
            self.assertIn('WITH "amounts"', audited_sql)
            self.assertIn('"eligible"', audited_sql)
            self.assertNotIn('"repurchased"', audited_sql)
            result_id = decoded["data_ready"]["result_id"]
            result = (await client.get(f"/api/results/{result_id}")).json()
            self.assertEqual((result["columns"], result["rows"]), (["total"], [[7]]))

    async def test_table_only_discovery_requires_official_metric_at_commit(self):
        question = "What was the eligible total?"
        table_search = {"query": "Monthly repeat rate", "scope": "tables", "limit": 1}
        table_result = await Catalog(self.engine, None).search_assets(OWNER, **table_search)
        self.assertEqual([(item["kind"], item["asset_id"]) for item in table_result["assets"]], [("TABLE", self.table)])
        official = {**CONTRACT, "metric_ref": ELIGIBLE_METRIC,
                    "numerator": {"expression": self.eligible_calculation["numerator"], "output_column": "total"}}
        substitute = {**CONTRACT, "numerator": {"expression": f"SUM({self.table}.repurchased)", "output_column": "total"}}
        rejected_commits = [scripted_call("commit_query_contract", **substitute) for _ in range(2)]
        check_metric = self.enterContext(patch.object(Catalog, "has_matching_metric", autospec=True,
                                                      side_effect=Catalog.has_matching_metric))
        async with self.http([
            scripted_call("search_assets", **table_search),
            scripted_call("inspect_table_schema", table_name=self.table),
            rejected_commits[0],
            {"calls": [rejected_commits[1],
                       scripted_call("execute_postgresql", sql=f"SELECT SUM(repurchased) AS total FROM {self.table}")]},
            scripted_call("search_assets", query="eligible total", scope="metrics_and_docs"),
            scripted_call("read_knowledge_doc", asset_ids=[ELIGIBLE_METRIC["asset_id"]]),
            scripted_call("commit_query_contract", **official),
            scripted_call("execute_postgresql", sql=f"SELECT SUM(eligible) AS total FROM {self.table}"),
        ]) as (client, model):
            response = await client.post("/api/query", json={"question": question})
            frames = dict(events(response))
            self.assertIn("data_ready", frames, response.text)
            audit = frames["audit_summary"]
            result = (await client.get(f"/api/results/{frames['data_ready']['result_id']}")).json()
            self.assertEqual((audit["metric_info"], result["rows"]), (ELIGIBLE_METRIC, [[7]]))
            self.assertEqual(result["columns"], ["total"])
            self.assertEqual(audit["semantic_contract"]["metric_calculation"], self.eligible_calculation)
            self.assertEqual(audit["trace_id"], response.headers["x-trace-id"])
            self.assertEqual(frames["data_ready"]["trace_id"], audit["trace_id"])
            self.assertEqual(json.loads(model.requests[1][-1]["content"]), table_result)
            for request, call in zip(model.requests[3:5], rejected_commits, strict=True):
                content = next(message["content"] for message in request if message.get("tool_call_id") == call["id"])
                error = json.loads(content)["error"]
                self.assertEqual((error["code"], error["validation_rule"]), ("METRIC_REFERENCE_REQUIRED", "metric_intent"))
                self.assertIn("search_assets", error["message"])
                self.assertIn("metrics_and_docs", error["message"])
                self.assertNotIn(ELIGIBLE_METRIC["asset_id"], content)
            self.assertEqual(json.loads(model.requests[4][-1]["content"])["error"]["code"], "TOOL_CALL_SKIPPED")
            self.assertIn(ELIGIBLE_METRIC["asset_id"], model.requests[5][-1]["content"])
            check_metric.assert_awaited_once()

    async def test_commit_allows_ad_hoc_without_a_visible_metric_definition(self):
        private_title = "Private eligibility register"
        label_only_title = "Descriptive activity label"
        manifest = self.catalog_manifest.model_dump()
        manifest["knowledge"].extend([{
            "asset_id": "fixture.private_eligibility", "version": "1.0", "asset_type": "METRIC",
            "title": private_title, "content": private_title, "anchor_tables": [self.table],
            "acl_roles": ["steward"], "intent_aliases": [private_title], "calculation": self.eligible_calculation,
        }, {
            "asset_id": "fixture.descriptive_activity", "version": "1.0", "asset_type": "METRIC",
            "title": label_only_title, "content": label_only_title, "anchor_tables": [self.table],
            "acl_roles": ["sales"], "intent_aliases": [label_only_title],
        }])
        await refresh_catalog(self.engine, self.engine, CatalogManifest.model_validate(manifest), None)
        private_question = f"What is the {private_title}?"
        label_question = f"Sum repurchased under the context {label_only_title}."
        catalog = Catalog(self.engine, None)
        steward = OWNER.model_copy(update={"roles": ("sales", "steward")})
        self.assertTrue(await catalog.has_matching_metric(steward, private_question))
        self.assertFalse(await catalog.has_matching_metric(OWNER, private_question))
        self.assertTrue(await catalog.has_matching_metric(OWNER, label_question))
        ad_hoc = {**CONTRACT, "numerator": {"expression": f"SUM({self.table}.repurchased)", "output_column": "total"}}
        for question in (private_question, label_question, "Sum the repurchased field."):
            with self.subTest(question=question):
                async with self.http([
                    scripted_call("inspect_table_schema", table_name=self.table),
                    scripted_call("commit_query_contract", **ad_hoc),
                    scripted_call("execute_postgresql", sql=f"SELECT SUM(repurchased) AS total FROM {self.table}"),
                ]) as (client, _):
                    response = await client.post("/api/query", json={"question": question})
                    frames = dict(events(response))
                    self.assertIn("data_ready", frames, response.text)
                    self.assertIsNone(frames["audit_summary"]["metric_info"])
                    result = await client.get(f"/api/results/{frames['data_ready']['result_id']}")
                    self.assertEqual(result.json()["rows"], [[1]])

    async def test_shared_metric_alias_requires_confirmation_and_preserves_the_selected_version(self):
        manifest = self.catalog_manifest.model_dump()
        registered = []
        for slug, label, column in (("estimate", "Estimated activity", "eligible"),
                                    ("confirmed", "Confirmed activity", "repurchased")):
            ref = {"asset_id": f"fixture.{slug}", "version": "2.1"}
            expression = f"SUM({self.table}.{column})"
            manifest["knowledge"].append({
                **ref, "asset_type": "METRIC", "title": label, "content": label, "anchor_tables": [self.table],
                "intent_aliases": ["recorded activity", f"{slug} recorded activity"], "acl_roles": ["sales"],
                "calculation": {"calculation_type": "sum", "numerator": expression},
            })
            registered.append((
                ref, scripted_call("commit_query_contract", **{
                    **CONTRACT, "metric_ref": ref, "numerator": {"expression": expression, "output_column": "total"},
                }),
            ))
        await refresh_catalog(self.engine, self.engine, CatalogManifest.model_validate(manifest), None)
        (_, estimated), (confirmed_ref, confirmed) = registered
        setup = [
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("read_knowledge_doc", asset_ids=[ref["asset_id"] for ref, _ in registered]),
        ]
        execute = scripted_call("execute_postgresql", sql=f"SELECT SUM(repurchased) AS total FROM {self.table}")

        async with self.http([*setup, {"calls": [estimated, execute]}, estimated, confirmed, execute]) as (client, model):
            started = await client.post("/api/query", json={"question": "What is the recorded activity?"})
            frames = dict(events(started))
            self.assertIn("clarification_required", frames, started.text)
            self.assertNotIn("data_ready", frames)
            trace = started.headers["x-trace-id"]
            [question] = frames["clarification_required"]["questions"]
            self.assertEqual(question["id"], "catalog-metric-choice")
            self.assertEqual({opt["label"] for opt in question["options"]}, {
                "Confirmed activity (fixture.confirmed, 2.1)", "Estimated activity (fixture.estimate, 2.1)",
            })
            resume = f"/api/query/{trace}/resume"
            self.assertEqual((await client.post(resume, json={"answers": {question["id"]: ["unknown"]}})).status_code, 422)
            selected = next(option for option in question["options"] if "fixture.confirmed" in option["label"])
            decoded = dict(events(await client.post(resume, json={"answers": {question["id"]: [selected["id"]]}})))
            self.assertIn("METRIC_REFERENCE_REQUIRED", model.requests[4][-1]["content"])
            self.assertIn("data_ready", decoded, decoded)
            audit = decoded["audit_summary"]
            self.assertEqual(audit["metric_info"], confirmed_ref)
            self.assertEqual(audit["clarifications"][0]["option_ids"], [selected["id"]])
            result_id = decoded["data_ready"]["result_id"]
            self.assertEqual((await client.get(f"/api/results/{result_id}")).json()["rows"], [[1]])
            replay = dict(events(await client.post(f"/api/query/{trace}/continue")))
            self.assertEqual(replay["data_ready"], decoded["data_ready"])

        async with self.http([*setup, estimated, confirmed, execute]) as (client, model):
            response = await client.post("/api/query", json={"question": "What is the confirmed recorded activity?"})
            decoded = dict(events(response))
            self.assertNotIn("clarification_required", decoded)
            self.assertEqual(decoded["audit_summary"]["metric_info"], confirmed_ref)
            self.assertIn("METRIC_REFERENCE_REQUIRED", model.requests[3][-1]["content"])
            result_id = decoded["data_ready"]["result_id"]
            self.assertEqual((await client.get(f"/api/results/{result_id}")).json()["rows"], [[1]])

    async def test_explicit_metric_confirmation_locks_the_published_version_and_formula(self):
        catalog = Catalog(self.engine, None)
        named_question = "What is the eligible total?"
        self.assertTrue(await catalog.has_matching_metric(OWNER, named_question))
        self.assertFalse(await catalog.has_matching_metric(OWNER.model_copy(update={"roles": ("other",)}), named_question))
        correct = {**CONTRACT, "metric_ref": ELIGIBLE_METRIC,
                   "numerator": {"expression": f"SUM({self.table}.eligible)", "output_column": "total"}}
        wrong_formula = {**correct, "numerator": {"expression": f"SUM({self.table}.repurchased)", "output_column": "total"}}
        different_version = {**ELIGIBLE_METRIC, "version": "1.0"}
        candidate = metric_option_id((ELIGIBLE_METRIC["asset_id"], ELIGIBLE_METRIC["version"]))
        wrong_candidate = metric_option_id((different_version["asset_id"], different_version["version"]))
        ask = scripted_call("ask_clarification", metric_ref=ELIGIBLE_METRIC)
        execute = scripted_call("execute_postgresql", sql=f"SELECT SUM(eligible) AS total FROM {self.table}")

        async with self.http([
            ask,
            scripted_call("read_knowledge_doc", asset_ids=[ELIGIBLE_METRIC["asset_id"]]),
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("ask_clarification", metric_ref=ELIGIBLE_METRIC),
            scripted_call("commit_query_contract", **{**correct, "metric_ref": different_version}),
            scripted_call("commit_query_contract", **wrong_formula),
            scripted_call("commit_query_contract", **correct), execute,
        ]) as (client, model):
            started = await client.post("/api/query", json={"question": "What was the participant volume for this account?"})
            frames = dict(events(started))
            self.assertIn("clarification_required", frames, started.text)
            self.assertNotIn("data_ready", frames)
            self.assertNotIn("audit_summary", frames)
            trace = started.headers["x-trace-id"]
            pending = frames["clarification_required"]
            self.assertEqual(pending["trace_id"], trace)
            [question] = pending["questions"]
            question_id = question["id"]
            self.assertEqual(question_id, "catalog-metric-confirmation")
            self.assertFalse(question["multiple"])
            self.assertFalse(question.get("recommended"))
            self.assertCountEqual([option["id"] for option in question["options"]], [candidate, "restate-metric"])
            selected = next(option for option in question["options"] if option["id"] == candidate)
            self.assertIn("Eligible total", selected["label"])
            self.assertIn(ELIGIBLE_METRIC["version"], selected["label"])
            self.assertEqual(len(model.requests), 4)
            self.assertIn("UNDISCLOSED_METRIC", model.requests[1][-1]["content"])

            path = f"/api/query/{trace}"
            invalid = await client.post(f"{path}/resume", json={"answers": {question_id: [wrong_candidate]}})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual((await client.get(path)).json()["status"], "clarification")
            resumed = await client.post(f"{path}/resume", json={"answers": {question_id: [candidate]}})
            decoded = dict(events(resumed))
            self.assertIn("data_ready", decoded, resumed.text)
            self.assertNotIn("clarification_required", decoded)
            self.assertEqual({frame["trace_id"] for frame in decoded.values()}, {trace})
            self.assertIn("METRIC_REFERENCE_REQUIRED", model.requests[5][-1]["content"])
            self.assertIn("METRIC_CALCULATION_MISMATCH", model.requests[6][-1]["content"])
            audit = decoded["audit_summary"]
            self.assertEqual(audit["metric_info"], ELIGIBLE_METRIC)
            self.assertEqual(audit["semantic_contract"]["metric_calculation"], self.eligible_calculation)
            self.assertEqual(audit["clarifications"][0]["id"], question_id)
            self.assertEqual(audit["clarifications"][0]["option_ids"], [candidate])
            result_id = decoded["data_ready"]["result_id"]
            result = (await client.get(f"/api/results/{result_id}")).json()
            self.assertEqual((result["columns"], result["rows"]), (["total"], [[7]]))
            replay = dict(events(await client.post(f"{path}/continue")))
            self.assertEqual(replay["data_ready"], decoded["data_ready"])
            self.assertEqual(replay["audit_summary"]["clarifications"], audit["clarifications"])

    async def test_catalog_publication_at_audit_write_withholds_stale_result(self):
        question = "What is the total population?"
        turns = [
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=f"SELECT SUM(eligible) AS total FROM {self.table}"),
        ]
        finish = AuditStore.finish
        insert_catalog_rows = onboarding._insert
        at_completion, publishing, commit_publication = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_trace = None

        async def separate_finish_from_publication(store, trace_id, identity, user_question, payload, **options):
            nonlocal original_trace
            if not at_completion.is_set() and payload["status"] == "completed":
                original_trace = trace_id
                at_completion.set()
                await publishing.wait()
            return await finish(store, trace_id, identity, user_question, payload, **options)

        async def pause_publication(connection, table, rows):
            if not publishing.is_set():
                publishing.set()
                await commit_publication.wait()
            await insert_catalog_rows(connection, table, rows)

        async def publish():
            await at_completion.wait()
            await refresh_catalog(self.engine, self.engine, self.catalog_manifest, None)

        with (patch.object(AuditStore, "finish", separate_finish_from_publication),
              patch.object(onboarding, "_insert", pause_publication)):
            async with self.http([*turns, *turns]) as (client, _):
                async with asyncio.TaskGroup() as work:
                    work.create_task(publish())
                    request = work.create_task(client.post("/api/query", json={"question": question}))
                    try:
                        async with asyncio.timeout(5):
                            await publishing.wait()
                            async with self.engine.connect() as conn:
                                while not await conn.scalar(text("""
                                    SELECT EXISTS (
                                        SELECT 1 FROM pg_catalog.pg_locks WHERE locktype = 'advisory'
                                        AND classid = CAST(:namespace AS oid) AND objid = 0 AND objsubid = 2
                                        AND mode = 'ShareLock' AND NOT granted
                                    )
                                """), {"namespace": CATALOG_PUBLICATION_LOCK}):
                                    self.assertFalse(request.done(), "the query finished while the publisher held the lock")
                                    await asyncio.sleep(0.01)
                            before_commit = await client.get(f"/api/query/{original_trace}")
                            self.assertEqual(before_commit.status_code, 200)
                            self.assertEqual(before_commit.json(), {
                                "trace_id": original_trace, "status": "running", "questions": [],
                            })
                    finally:
                        commit_publication.set()

                stale = request.result()
                trace = stale.headers["x-trace-id"]
                frames = dict(events(stale))
                self.assertEqual(trace, original_trace)
                self.assertIn("error", frames, stale.text)
                self.assertEqual(frames["error"]["code"], "CATALOG_CHANGED")
                self.assertNotIn("data_ready", frames)
                self.assertNotIn("audit_summary", frames)

                async with self.engine.connect() as conn:
                    published_generation = await conn.scalar(text("SELECT generation FROM public.meta_catalog_revision"))
                    payload = await conn.scalar(text("""
                        SELECT audit_payload FROM public.audit_query_logs WHERE trace_id = CAST(:trace AS uuid)
                    """), {"trace": trace})
                    stale_result_id = await conn.scalar(text("""
                        SELECT result_id FROM public.query_results WHERE trace_id = CAST(:trace AS uuid)
                    """), {"trace": trace})
                self.assertIsNotNone(stale_result_id)
                self.assertEqual(payload["catalog_generation"], published_generation - 1)
                self.assertEqual((payload["status"], payload["error_code"]), ("failed", "CATALOG_CHANGED"))
                self.assertEqual((await client.get(f"/api/results/{stale_result_id}")).status_code, 404)
                self.assertEqual((await client.get(f"/api/query/{trace}")).status_code, 409)
                self.assertEqual((await client.post(f"/api/query/{trace}/continue")).status_code, 409)

                current = await client.post("/api/query", json={"question": question})
                current_frames = dict(events(current))
                self.assertIn("data_ready", current_frames, current.text)
                current_result_id = current_frames["data_ready"]["result_id"]
                self.assertEqual((await client.get(f"/api/results/{current_result_id}")).json()["rows"], [[7]])
                self.assertEqual(current_frames["audit_summary"]["catalog_generation"], published_generation)

    async def test_configured_chat_provider_runs_with_a_lexical_only_catalog(self):
        settings = self.settings.model_copy(update={
            "chat_base_url": "https://chat.ecnu.edu.cn/open/api/v1", "chat_model": "ecnu-max", "executor_role": self.role,
            "chat_thinking": "enabled", "chat_reasoning_effort": "low", "chat_read_timeout_seconds": 90,
        })
        turns = iter([
            scripted_call("search_assets", query="monthly retention"),
            scripted_call("search_assets", query="eligible records"),
            scripted_call("list_domains_and_clusters"),
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **CONTRACT),
            scripted_call("execute_postgresql", sql=f"SELECT SUM(eligible) AS total FROM {self.table}"),
        ])
        requests = []
        reasoning = []

        async def complete(request):
            requests.append((str(request.url), json.loads(request.content), request.extensions["timeout"]))
            call = next(turns)
            reasoning.append(f" fixture opaque thought {len(requests)} \n")
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                                                           "reasoning_content": reasoning[-1], "tool_calls": [{
                    "id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]},
                }]},
            }]})

        client_type = httpx.AsyncClient
        with patch("app.api.runtime.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
            transport=httpx.MockTransport(complete), **kwargs,
        )):
            async with open_runtime(settings) as runtime:
                trace = uuid4()
                await runtime.create_state(trace, OWNER, "What is the total population?")
                stream = "".join([event async for event in runtime.stream(trace, OWNER, None)])
                decoded = dict(events(httpx.Response(200, text=stream)))
                self.assertIn("data_ready", decoded, stream)
                self.assertNotIn("fixture opaque thought", stream)
                result_id = UUID(decoded["data_ready"]["result_id"])
                self.assertEqual((await runtime.results.read(result_id, OWNER))["rows"], [[7]])
        self.assertEqual(len(requests), 6)
        for index, (url, body, timeout) in enumerate(requests):
            self.assertEqual(url, "https://chat.ecnu.edu.cn/open/api/v1/chat/completions")
            self.assertEqual(timeout, {"connect": 5.0, "read": 90, "write": 35.0, "pool": 35.0})
            self.assertEqual(body["model"], "ecnu-max")
            self.assertEqual((body["thinking"], body["reasoning_effort"]), ({"type": "enabled"}, "low"))
            self.assertEqual([item["reasoning_content"] for item in body["messages"] if item["role"] == "assistant"], reasoning[:index])
        observation = json.loads(requests[1][1]["messages"][-1]["content"])
        self.assertEqual(observation["retrieval_mode"], "lexical")

    async def test_independent_runtimes_share_query_capacity_and_recover_after_cancellation(self):
        settings = self.settings.model_copy(update={"max_concurrent_queries": 1, "executor_role": self.role})
        occupying = "Show the reading that occupies query capacity"
        waiting = "Show the reading waiting for query capacity"
        completed = "Show an already processed reading"
        entered = asyncio.Event()
        exited = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def complete(request):
            payload = json.loads(request.content)
            question = next(item["content"] for item in payload["messages"] if item["role"] == "user")
            calls.append(question)
            if question == occupying:
                entered.set()
                try:
                    await release.wait()
                finally:
                    exited.set()
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "The fixture intentionally produces no business result.",
            }}]})

        client_type = httpx.AsyncClient

        def api_client(runtime):
            runtime.verifier = Verifier()
            return client_type(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://testserver",
                               headers={"Authorization": "Bearer owner"})

        with patch("app.api.runtime.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
            transport=httpx.MockTransport(complete), **kwargs,
        )):
            async with open_runtime(settings) as first_runtime, open_runtime(settings) as second_runtime:
                async with api_client(first_runtime) as first, api_client(second_runtime) as second:
                    previous = await first.post("/api/query", json={"question": completed})
                    previous_trace = previous.headers["x-trace-id"]
                    previous_events = dict(events(previous))
                    self.assertIn("audit_summary", previous_events)

                    active = asyncio.create_task(first.post("/api/query", json={"question": occupying}))
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=5)
                        busy = await asyncio.wait_for(second.post("/api/query", json={"question": waiting}), timeout=5)
                        self.assertEqual(busy.status_code, 200)
                        busy_events = dict(events(busy))
                        self.assertEqual(set(busy_events), {"error"})
                        self.assertEqual(busy_events["error"]["code"], "QUERY_CAPACITY_EXCEEDED")
                        self.assertIs(busy_events["error"]["recoverable"], True)
                        trace = busy.headers["x-trace-id"]
                        self.assertEqual(busy_events["error"]["trace_id"], trace)
                        status = await second.get(f"/api/query/{trace}")
                        self.assertEqual(status.json()["status"], "running")
                        async with self.engine.connect() as conn:
                            self.assertFalse(await conn.scalar(text("""
                                SELECT EXISTS (SELECT 1 FROM public.audit_query_logs WHERE trace_id = CAST(:trace AS uuid))
                            """), {"trace": trace}))

                        replay = await asyncio.wait_for(second.post(f"/api/query/{previous_trace}/continue"), timeout=5)
                        self.assertEqual(dict(events(replay)), {key: previous_events[key]
                                                                 for key in ("error", "audit_summary", "done")})
                        self.assertEqual(calls, [completed, occupying])
                    finally:
                        active.cancel()
                        try:
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(active, timeout=5)
                            provider_exited = exited.is_set()
                        finally:
                            release.set()
                            if entered.is_set():
                                await asyncio.wait_for(exited.wait(), timeout=5)

                    self.assertTrue(provider_exited, "HTTP cancellation returned before the model request stopped")
                    retry = await asyncio.wait_for(second.post(f"/api/query/{trace}/continue"), timeout=5)
                    retried = dict(events(retry))
                    self.assertEqual(calls, [completed, occupying, waiting])
                    self.assertEqual(retried["error"]["code"], "NO_VERIFIED_RESULT")
                    self.assertEqual(retried["audit_summary"]["trace_id"], trace)
                    self.assertIn("done", retried)

    @unittest.skipUnless(PROXY_DSN, "requires a dedicated single-server PgBouncer transaction pool")
    async def test_concurrent_http_tenants_share_pgbouncer_without_leaking_scope(self):
        settings = self.settings.model_copy(update={
            "business_dsn": type(self.settings.business_dsn)(PROXY_DSN),
            "executor_role": self.role, "max_concurrent_queries": 2,
        })
        replicas = {tenant: settings.model_copy(update={"chat_base_url": f"https://{tenant}.model.example.test/v1"})
                    for tenant in ("east", "west")}
        question = "What is the total population?"
        contract = {**CONTRACT, "numerator": {"expression": f"SUM({self.table}.eligible)", "output_column": "total"}}
        turns = [
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=f"SELECT SUM(eligible) AS total FROM {self.table}"),
        ]
        calls = Counter()
        before_sql = asyncio.Barrier(2)
        rounds = 16

        async def complete(request):
            tenant = request.url.host.split(".", 1)[0]
            body = json.loads(request.content)
            self.assertEqual([item["content"] for item in body["messages"] if item["role"] == "user"], [question])
            call = turns[calls[tenant] % len(turns)]
            calls[tenant] += 1
            if call["name"] == "execute_postgresql":
                await asyncio.wait_for(before_sql.wait(), timeout=5)
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": call["id"], "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }],
            }}]})

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signing_key = SimpleNamespace(key=key.public_key())
        issued = int(time.time())
        headers = {tenant: {"Authorization": "Bearer " + jwt.encode({
            "iss": settings.oidc_issuer, "aud": settings.oidc_audience, "sub": f"{tenant}-analyst",
            "iat": issued, "exp": issued + 300, "roles": ["sales"], "allowed_org_ids": [tenant],
        }, key, algorithm="RS256")} for tenant in replicas}

        client_type = httpx.AsyncClient
        create_pool = asyncpg.create_pool
        pools = []

        def record_business_pool(**kwargs):
            self.assertEqual(kwargs["dsn"], PROXY_DSN)
            pool = create_pool(**kwargs)
            pools.append(pool)
            return pool

        def api_client(runtime):
            runtime.verifier.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: signing_key)
            return client_type(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://testserver")

        pool_scope = """
            SELECT pg_backend_pid() AS pid, current_database() AS db,
                   current_user AS active_role, session_user AS login_role,
                   nullif(current_setting('app.current_user_id', true), '') AS actor,
                   nullif(current_setting('app.allowed_org_ids', true), '') AS orgs,
                   current_setting('transaction_read_only') AS read_only
        """
        peer = await asyncpg.connect(PROXY_DSN, timeout=5, command_timeout=5, statement_cache_size=0)
        self.addAsyncCleanup(peer.close)
        original = dict(await peer.fetchrow(pool_scope))
        self.assertEqual(original["active_role"], original["login_role"])
        self.assertEqual((original["actor"], original["orgs"], original["read_only"]), (None, None, "off"))
        async with self.engine.connect() as conn:
            self.assertEqual(original["db"], await conn.scalar(text("SELECT current_database()")))

        async def run_query(client, tenant, expected):
            response = await client.post("/api/query", json={"question": question}, headers=headers[tenant])
            self.assertEqual(response.status_code, 200)
            decoded = dict(events(response))
            self.assertIn("data_ready", decoded, response.text)
            trace_id = response.headers["x-trace-id"]
            result_id = decoded["data_ready"]["result_id"]
            self.assertEqual(decoded["audit_summary"]["execution"]["returned_rows"], 1)
            status = (await client.get(f"/api/query/{trace_id}", headers=headers[tenant])).json()
            self.assertEqual(status, {"trace_id": trace_id, "status": "completed", "result_id": result_id})
            result = await client.get(f"/api/results/{result_id}", headers=headers[tenant])
            self.assertEqual(result.json()["rows"], [[expected]])
            return trace_id, result_id

        expected_audit = {}
        results = set()
        with (patch("app.api.runtime.asyncpg.create_pool", side_effect=record_business_pool),
              patch("app.api.runtime.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
                  transport=httpx.MockTransport(complete), **kwargs,
              ))):
            async with open_runtime(replicas["east"]) as east_runtime, open_runtime(replicas["west"]) as west_runtime:
                async with api_client(east_runtime) as east, api_client(west_runtime) as west:
                    for _ in range(rounds):
                        async with asyncio.TaskGroup() as requests:
                            east_query = requests.create_task(run_query(east, "east", 7))
                            west_query = requests.create_task(run_query(west, "west", 999))
                        pair = (east_query.result(), west_query.result())
                        for (trace_id, result_id), owner, other, replica in zip(
                            pair, ("east", "west"), ("west", "east"), (west, east), strict=True,
                        ):
                            expected_audit[trace_id] = owner
                            results.add(result_id)
                            for path in (f"/api/query/{trace_id}", f"/api/results/{result_id}"):
                                self.assertEqual((await replica.get(path, headers=headers[other])).status_code, 404)
                        self.assertEqual(dict(await peer.fetchrow(pool_scope)), original)
                        for pool in pools:
                            self.assertGreaterEqual(pool.get_size(), 1)
                            self.assertEqual(pool.get_idle_size(), pool.get_size())

        self.assertEqual(len(pools), 2)
        self.assertEqual(len(results), 2 * rounds)
        self.assertEqual(len(expected_audit), 2 * rounds)
        self.assertEqual(calls, {"east": rounds * len(turns), "west": rounds * len(turns)})
        async with self.engine.connect() as conn:
            logs = (await conn.execute(text("""
                SELECT trace_id::text, user_id, rls_scope, audit_payload->>'status' AS status
                FROM public.audit_query_logs WHERE trace_id = ANY(CAST(:traces AS uuid[]))
            """), {"traces": list(expected_audit)})).all()
            self.assertEqual(len(logs), len(expected_audit))
            for trace_id, user_id, scope, status in logs:
                tenant = expected_audit[trace_id]
                self.assertEqual((user_id, scope, status), (f"{tenant}-analyst", {"allowed_org_ids": [tenant]}, "completed"))
            self.assertTrue(await conn.scalar(text("""
                SELECT state = 'idle' AND xact_start IS NULL FROM pg_stat_activity WHERE pid = :pid
            """), {"pid": original["pid"]}))

    @unittest.skipUnless(PROXY_DSN, "requires a dedicated single-server PgBouncer transaction pool")
    async def test_three_admitted_http_traces_fill_a_single_backend_pool(self):
        settings = self.settings.model_copy(update={
            "business_dsn": type(self.settings.business_dsn)(PROXY_DSN),
            "executor_role": self.role, "max_concurrent_queries": 3,
        })
        callers = {
            "first": ("east", "zh-CN", "Asia/Shanghai", 7),
            "second": ("west", "en-US", "UTC", 999),
            "third": ("east", "zh-CN", "Asia/Shanghai", 7),
            "fourth": ("west", "en-US", "UTC", 999),
        }
        questions = {f"What is the total population for request {name}?": name for name in callers}
        statement = f"SELECT SUM(eligible) AS total FROM {self.table}"
        contract = {**CONTRACT, "numerator": {"expression": f"SUM({self.table}.eligible)", "output_column": "total"}}
        turns = (
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=statement),
        )
        calls = Counter()

        def complete(request):
            self.assertEqual(str(request.url), f"{settings.chat_base_url}/chat/completions")
            [question] = [item["content"] for item in json.loads(request.content)["messages"] if item["role"] == "user"]
            name = questions[question]
            call = turns[calls[name]]
            calls[name] += 1
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": call["id"], "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }],
            }}]})

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        verification_key = SimpleNamespace(key=key.public_key())
        issued = int(time.time())
        tokens = {name: {"Authorization": "Bearer " + jwt.encode({
            "iss": settings.oidc_issuer, "aud": settings.oidc_audience, "sub": name,
            "iat": issued, "exp": issued + 300, "roles": ["sales"], "allowed_org_ids": [tenant],
            "locale": locale, "zoneinfo": zone,
        }, key, algorithm="RS256")} for name, (tenant, locale, zone, _) in callers.items()}
        client_type = httpx.AsyncClient

        def api_client(runtime):
            runtime.verifier.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: verification_key)
            return client_type(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://testserver")

        admin = await asyncpg.connect(DSN)
        self.addAsyncCleanup(admin.close)
        peer = await asyncpg.connect(PROXY_DSN, statement_cache_size=0)
        self.addAsyncCleanup(peer.close)
        pool_scope = """
            SELECT pg_backend_pid() AS pid, current_user AS active_role, session_user AS login_role,
                   nullif(current_setting('app.current_user_id', true), '') AS actor,
                   nullif(current_setting('app.allowed_org_ids', true), '') AS orgs,
                   current_setting('transaction_read_only') AS read_only, current_setting('TimeZone') AS zone
        """
        idle = dict(await peer.fetchrow(pool_scope))
        self.assertEqual(idle["active_role"], idle["login_role"])
        self.assertEqual((idle["actor"], idle["orgs"], idle["read_only"]), (None, None, "off"))
        oid = await admin.fetchval("SELECT to_regclass($1)::oid", self.table)

        proxy = psycopg.conninfo.conninfo_to_dict(PROXY_DSN)
        console = None
        try:
            console = await psycopg.AsyncConnection.connect(
                psycopg.conninfo.make_conninfo(PROXY_DSN, dbname="pgbouncer"), autocommit=True,
                connect_timeout=2, cursor_factory=psycopg.AsyncClientCursor,
            )
            await console.execute("SHOW POOLS")
        except (psycopg.OperationalError, psycopg.errors.InsufficientPrivilege):
            # Admin-console access is optional in the dedicated fixture.
            if console is not None:
                await console.close()
                console = None
        else:
            self.addAsyncCleanup(console.close)

        async def queued_clients():
            cursor = await console.execute("SHOW POOLS")
            columns = [item.name for item in cursor.description]
            pools = [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]
            [pool] = [item for item in pools if item["database"] == proxy["dbname"] and item["user"] == proxy["user"]]
            return pool["cl_waiting"], pool["sv_active"]

        observed = {}
        business_pools = {}
        entering = {name: asyncio.Event() for name in callers}
        read_transaction = PostgresExecutor.read_transaction

        @asynccontextmanager
        async def track_transactions(executor, identity):
            name = identity.user_id
            executor.lock_timeout = "12000ms"
            business_pools[name] = executor.pool
            entering[name].set()
            async with read_transaction(executor, identity) as connection:
                self.assertNotIn(name, observed)
                observed[name] = dict(await connection.fetchrow(pool_scope))
                yield connection

        async def submit(client, name):
            return await client.post("/api/query", headers=tokens[name], json={
                "question": f"What is the total population for request {name}?",
            })

        with (patch.object(PostgresExecutor, "read_transaction", track_transactions),
              patch("app.api.runtime.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
                  transport=httpx.MockTransport(complete), **kwargs,
              ))):
            async with open_runtime(settings) as runtime_a, open_runtime(settings) as runtime_b:
                async with api_client(runtime_a) as a, api_client(runtime_b) as b:
                    async with asyncio.TaskGroup() as pending:
                        async with admin.transaction():
                            await admin.execute(f"LOCK TABLE {self.table} IN ACCESS EXCLUSIVE MODE")
                            running = {"first": pending.create_task(submit(a, "first"))}
                            async with asyncio.timeout(5):
                                while not await admin.fetchval("""
                                    SELECT EXISTS (SELECT FROM pg_catalog.pg_locks
                                        WHERE relation = $1 AND pid = $2 AND mode = 'AccessShareLock' AND NOT granted)
                                """, oid, idle["pid"]):
                                    await asyncio.sleep(0.01)
                            running["second"] = pending.create_task(submit(b, "second"))
                            running["third"] = pending.create_task(submit(a, "third"))
                            async with asyncio.timeout(5):
                                await asyncio.gather(*(entering[name].wait() for name in running))
                                if console is not None:
                                    while await queued_clients() != (2, 1):
                                        await asyncio.sleep(0.01)
                            self.assertEqual(set(observed), {"first"})
                            self.assertFalse(any(task.done() for task in running.values()))

                            excess = await asyncio.wait_for(submit(b, "fourth"), timeout=5)
                            self.assertEqual(excess.status_code, 200)
                            trace = excess.headers["x-trace-id"]
                            frames = dict(events(excess))
                            self.assertEqual(set(frames), {"error"})
                            self.assertEqual(frames["error"]["code"], "QUERY_CAPACITY_EXCEEDED")
                            self.assertIs(frames["error"]["recoverable"], True)
                            self.assertEqual(frames["error"]["trace_id"], trace)
                            status = await b.get(f"/api/query/{trace}", headers=tokens["fourth"])
                            self.assertEqual(status.json()["status"], "running")
                            self.assertEqual(calls["fourth"], 0)
                            self.assertFalse(entering["fourth"].is_set())
                            self.assertEqual(tuple(await admin.fetchrow("""
                                SELECT EXISTS(SELECT FROM public.audit_query_logs WHERE trace_id = $1),
                                       EXISTS(SELECT FROM public.query_results WHERE trace_id = $1)
                            """, UUID(trace))), (False, False))

                    recovered = await asyncio.wait_for(a.post(f"/api/query/{trace}/continue", headers=tokens["fourth"]), timeout=5)
                    responses = {name: task.result() for name, task in running.items()} | {"fourth": recovered}
                    expected_audits = {}
                    for name, response in responses.items():
                        self.assertEqual(response.status_code, 200)
                        frames = dict(events(response))
                        self.assertIn("done", frames, response.text)
                        self.assertNotIn("error", frames, response.text)
                        result_event = frames["data_ready"]
                        fresh_trace = result_event["trace_id"]
                        self.assertEqual(fresh_trace, trace if name == "fourth" else response.headers["x-trace-id"])
                        tenant, locale, zone, total = callers[name]
                        result_path = f"/api/results/{result_event['result_id']}"
                        self.assertEqual((await a.get(result_path, headers=tokens[name])).json()["rows"], [[total]])
                        self.assertEqual(result_event["locale"], locale)
                        self.assertEqual(frames["audit_summary"]["execution"]["business_timezone"], zone)
                        other = "second" if tenant == "east" else "first"
                        self.assertEqual((await b.get(result_path, headers=tokens[other])).status_code, 404)
                        self.assertEqual((await b.get(f"/api/query/{fresh_trace}", headers=tokens[other])).status_code, 404)
                        expected_audits[UUID(fresh_trace)] = name, tenant, zone

                    audit = await admin.fetch("""
                        SELECT trace_id, user_id, rls_scope->'allowed_org_ids'->>0 AS tenant,
                               audit_payload->'execution'->>'business_timezone' AS zone
                        FROM public.audit_query_logs WHERE trace_id = ANY($1::uuid[])
                    """, list(expected_audits))
                    self.assertEqual(len(audit), 4)
                    self.assertEqual({row["trace_id"]: (row["user_id"], row["tenant"], row["zone"]) for row in audit},
                                     expected_audits)
                    self.assertEqual(calls, {name: len(turns) for name in callers})
                    self.assertEqual(set(observed), callers.keys())
                    for name, row in observed.items():
                        tenant, _, zone, _ = callers[name]
                        self.assertEqual((row["pid"], row["active_role"], row["actor"], row["read_only"], row["zone"]),
                                         (idle["pid"], self.role, name, "on", zone))
                        self.assertEqual(json.loads(row["orgs"]), [tenant])
                    self.assertEqual(len(set(business_pools.values())), 2)
                    for pool in set(business_pools.values()):
                        self.assertEqual(pool.get_idle_size(), pool.get_size())
                    self.assertEqual(dict(await peer.fetchrow(pool_scope)), idle)
                    if console is not None:
                        self.assertEqual((await queued_clients())[0], 0)

    async def test_catalog_point_in_time_relationship_preserves_unmatched_rows(self):
        edge = {"src_table": self.table, "src_col": "organization", "dst_table": self.history, "dst_col": "organization"}
        contract = {**CONTRACT, "join_path": [edge], "point_in_time_rule": "Qualification at the event month"}
        base = (f"SELECT event.month, q.classification FROM {self.table} AS event "
                f"LEFT JOIN {self.history} AS q ON event.organization = q.organization")
        correct = (base + " AND event.month >= q.valid_from AND (q.valid_until IS NULL OR event.month < q.valid_until)"
                   " ORDER BY event.month")
        async with self.http([
            scripted_call("find_join_paths", tables=[self.table, self.history]),
            scripted_call("inspect_table_schema", table_name=self.table),
            scripted_call("inspect_table_schema", table_name=self.history),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=base),
            scripted_call("execute_postgresql", sql=correct),
        ]) as (client, model):
            response = await client.post("/api/query", json={"question": "Show the historical classification at each measurement month"})
            decoded = dict(events(response))
            self.assertIn("data_ready", decoded, response.text)
            self.assertNotIn("clarification_required", decoded)
            self.assertIn("SEMANTIC_OR_SCOPE_DRIFT", str(model.requests[-1][-1]))
            audit = decoded["audit_summary"]
            self.assertEqual([record["matched_aliases"] for record in audit["relationship_intents"].values()],
                             [["at each measurement month"]])
            used = audit["semantic_contract"]["join_rules"][0]
            self.assertEqual(used["relation_key"], "logical:qualification_at_measurement")
            self.assertEqual(used["join_type"], "LEFT")
            self.assertEqual(used["on_predicates"], self.on_predicates)
            result_id = decoded["data_ready"]["result_id"]
            data = (await client.get(f"/api/results/{result_id}")).json()
            self.assertEqual(data["rows"], [["2026-01-01", "historical"], ["2026-02-01", "active"], ["2026-03-01", None]])

    async def test_catalog_aggregate_grain_blocks_real_join_multiplication(self):
        predicate = f"{self.history}.classification <> 'archived'"
        evidence = {
            "unlocked_columns": {self.table: {"organization": "PUBLIC", "eligible": "PUBLIC"},
                                 self.history: {"organization": "PUBLIC", "classification": "PUBLIC"}},
            "committed_contract": {**CONTRACT,
                "join_path": [{"src_table": self.table, "src_col": "organization",
                               "dst_table": self.history, "dst_col": "organization"}],
                "source_filters": [{"table_name": self.history, "predicate": predicate}],
                "source_policies": [{"table_name": self.history, "required_filters": [predicate],
                                     "aggregate_by": ["organization"]}],
            },
        }
        select = f"SELECT SUM(base.eligible) AS total FROM {self.table} AS base"
        raw = (f"WITH q AS (SELECT organization FROM {self.history} WHERE {predicate}) "
               f"{select} LEFT JOIN q ON base.organization = q.organization")
        grouped = (f"WITH q AS (SELECT organization, COUNT(*) AS count FROM {self.history} WHERE {predicate} "
                   f"GROUP BY organization) {select} LEFT JOIN q ON base.organization = q.organization")
        async with asyncpg.create_pool(DSN, min_size=1, max_size=2, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)
            with self.assertRaises(AgentError) as rejected:
                await executor.execute(OWNER, evidence, raw)
            self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            rows = await executor.execute(OWNER, evidence, grouped)
            self.assertEqual(rows["rows"], [[7]])

            formula = f"SUM({self.table}.eligible - COALESCE(COUNT({self.history}.organization), 0))"
            contract = {**evidence["committed_contract"],
                        "numerator": {"expression": formula, "output_column": "total"},
                        "metric_calculation": {"calculation_type": "sum", "numerator": formula}}
            evidenced_metric = {**evidence, "committed_contract": contract}
            correct = (f"WITH q AS (SELECT organization, COUNT(organization) AS quantity FROM {self.history} "
                       f"WHERE {predicate} GROUP BY organization) "
                       f"SELECT SUM(base.eligible - COALESCE(q.quantity, 0)) AS total FROM {self.table} AS base "
                       "LEFT JOIN q ON base.organization = q.organization")
            with self.assertRaises(AgentError) as mismatch:
                await executor.execute(OWNER, evidenced_metric, grouped)
            self.assertEqual(mismatch.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            rows = await executor.execute(OWNER, evidenced_metric, correct)
            self.assertEqual(rows["rows"], [["1"]])

    async def test_source_policy_rejects_having_before_running_the_published_measure(self):
        edge = {"src_table": self.table, "src_col": "organization",
                "dst_table": self.history, "dst_col": "organization"}
        predicate = f"{self.history}.classification <> 'archived'"
        formula = f"SUM({self.table}.eligible - COALESCE(COUNT({self.history}.organization), 0))"
        ref = {"asset_id": "retention.adjusted_eligible_total", "version": "1.0"}
        metric = {
            **ref, "asset_type": "METRIC",
            "calculation": {"calculation_type": "sum", "numerator": formula},
            "source_policies": [{
                "table_name": self.history, "required_filters": [predicate],
                "aggregate_by": ["organization"], "join_type": "LEFT",
            }],
        }
        evidence = {
            **initial_evidence(), "knowledge_refs": [metric], "join_paths": [{"path_id": "history", "edges": [edge]}],
            "unlocked_columns": {self.table: {"organization": "PUBLIC", "eligible": "PUBLIC"},
                                 self.history: {"organization": "PUBLIC", "classification": "PUBLIC"}},
        }
        contract = SemanticContract.model_validate({
            **CONTRACT, "metric_ref": ref, "grain": "total", "join_path": [edge],
            "numerator": {"expression": formula, "output_column": "total"},
        })
        evidence["committed_contract"] = authorize_contract(evidence, contract)
        statement = f"""
            WITH reduced AS (
                SELECT organization, COUNT(organization) AS quantity
                FROM {self.history} WHERE {predicate} GROUP BY organization{{having}}
            )
            SELECT SUM(base.eligible - COALESCE(reduced.quantity, 0)) AS total
            FROM {self.table} AS base LEFT JOIN reduced ON base.organization = reduced.organization
        """
        async with asyncpg.create_pool(DSN, min_size=1, max_size=2, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)
            accepted = await executor.execute(OWNER, evidence, statement.format(having=""))
            self.assertEqual(accepted["rows"], [["1"]])
            with patch.object(executor, "read_transaction", side_effect=AssertionError("opened a business transaction")):
                with self.assertRaises(AgentError) as rejected:
                    await executor.execute(OWNER, evidence, statement.format(having=" HAVING COUNT(organization) > 2"))
            self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")

    async def test_diagnostics_preserve_result_shape_and_the_original_empty_result(self):
        contract = {
            **CONTRACT, "grain": "calendar month", "cohort_filters": [
                f"{self.table}.eligible > 50", f"{self.table}.eligible >= 0",
            ],
        }
        source = f"FROM {self.table} WHERE eligible > 50 AND eligible >= 0"
        grouped = f"SELECT month, SUM(eligible) AS total {source} GROUP BY month HAVING "
        for sql, clause, expected in (
            (grouped + "COUNT(*) >= 2", "HAVING", False),
            (grouped + "SUM(eligible) >= 3", "HAVING", True),
            (f"SELECT month, eligible {source} ORDER BY month OFFSET 3", "OFFSET", False),
        ):
            with self.subTest(sql=sql):
                async with self.http([
                    scripted_call("inspect_table_schema", table_name=self.table),
                    scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=sql),
                ]) as (client, _):
                    response = await client.post("/api/query", json={"question": "Show the grouped result and diagnose missing rows"})
                    decoded = dict(events(response))
                    self.assertIn("data_ready", decoded, response.text)
                    result_id = decoded["data_ready"]["result_id"]
                    self.assertEqual((await client.get(f"/api/results/{result_id}")).json()["rows"], [])
                    audit = decoded["audit_summary"]
                    self.assertIn(clause, audit["sql"])
                    self.assertEqual(audit["execution"]["returned_rows"], 0)
                    probes = audit["execution"]["empty_diagnostics"]
                    self.assertEqual(sorted((probe["removed_condition"].split('"eligible"', 1)[1].strip(), probe["matched"])
                                            for probe in probes), [("> 50", expected), (">= 0", False)])
                    summary = "".join(narrative_parts(events(response)))
                    self.assertIn("The original query returned no rows.", summary)
                    self.assertIn("The diagnostics found rows" if expected else "still returned no rows.", summary)

    async def test_failed_diagnostic_probes_are_counted_without_changing_the_empty_result(self):
        predicates = [f"{self.table}.eligible > 50", f"{self.table}.eligible >= 0"]
        contract = {**CONTRACT, "cohort_filters": predicates}
        statement = f"SELECT month, eligible FROM {self.table} WHERE eligible > 50 AND eligible >= 0"
        original_execute = PostgresExecutor.execute
        sentinel = "private diagnostic details"

        for fail_all in (False, True):
            with self.subTest(fail_all=fail_all):
                attempted = []

                async def execute(executor, identity, evidence, sql, intent="main"):
                    if intent == "diagnostic":
                        condition = check_query(sql, evidence, intent).removed_condition.split('"eligible"', 1)[1].strip()
                        attempted.append(condition)
                        if fail_all or condition == "> 50":
                            raise AgentError("COST_EXCEEDED", sentinel, details={"sensitive": sentinel})
                    return await original_execute(executor, identity, evidence, sql, intent)

                with patch.object(PostgresExecutor, "execute", execute):
                    async with self.http([
                        scripted_call("inspect_table_schema", table_name=self.table),
                        scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=statement),
                    ]) as (client, _):
                        response = await client.post("/api/query", json={"question": "Show the months with higher volume"})
                        frames = dict(events(response))
                        self.assertIn("data_ready", frames, response.text)
                        self.assertIn("done", frames)
                        self.assertNotIn("error", frames)
                        self.assertNotIn(sentinel, response.text)
                        trace_id = response.headers["x-trace-id"]
                        result_id = frames["data_ready"]["result_id"]
                        result = (await client.get(f"/api/results/{result_id}")).json()
                        self.assertEqual((result["columns"], result["rows"]), (["month", "eligible"], []))
                        status = (await client.get(f"/api/query/{trace_id}")).json()
                        self.assertEqual(status, {"trace_id": trace_id, "status": "completed", "result_id": result_id})
                        initial_narrative = narrative_parts(events(response))
                        replay_frames = events(await client.post(f"/api/query/{trace_id}/continue"))
                        replay = dict(replay_frames)
                        self.assertEqual(replay["data_ready"], frames["data_ready"])
                        self.assertEqual(replay["audit_summary"], frames["audit_summary"])
                        self.assertEqual(narrative_parts(replay_frames), initial_narrative)

                self.assertCountEqual(attempted, ["> 50", ">= 0"])
                audit = frames["audit_summary"]
                execution = audit["execution"]
                self.assertEqual(execution["returned_rows"], 0)
                self.assertTrue(execution["empty_diagnostics_incomplete"])
                self.assertEqual(execution["empty_diagnostics_failed_count"], 2 if fail_all else 1)
                completed = [(probe["removed_condition"].split('"eligible"', 1)[1].strip(), probe["matched"])
                             for probe in execution["empty_diagnostics"]]
                self.assertEqual(completed, [] if fail_all else [(">= 0", False)])
                self.assertEqual(audit["semantic_contract"]["cohort_filters"], predicates)
                self.assertIn('"eligible" > 50', audit["sql"])
                self.assertIn('"eligible" >= 0', audit["sql"])
                summary = "".join(initial_narrative)
                self.assertIn("The original query returned no rows.", summary)
                self.assertIn("The diagnostics could not complete 2 probes." if fail_all else
                              "The diagnostics could not complete 1 probe.", summary)
                self.assertEqual("Relaxing each tested filter individually still returned no rows." in summary, not fail_all)
                async with self.engine.connect() as conn:
                    payload = await conn.scalar(text("""
                        SELECT audit_payload FROM public.audit_query_logs WHERE trace_id = CAST(:trace AS uuid)
                    """), {"trace": trace_id})
                self.assertEqual(payload["status"], "completed")
                self.assertEqual(payload["execution"], execution)
                self.assertNotIn(sentinel, str(payload))

    async def test_diagnostic_failure_does_not_hide_a_durable_empty_result(self):
        predicate = f"{self.table}.eligible > 50"
        contract = {**CONTRACT, "grain": "calendar month", "cohort_filters": [predicate]}
        statement = f"SELECT month, eligible FROM {self.table} WHERE eligible > 50 ORDER BY month"
        for failure in ("driver", "gateway", "deadline"):
            with self.subTest(failure=failure):
                stopped = asyncio.Event()

                async def unavailable(executor, identity, evidence):
                    try:
                        if failure == "deadline":
                            await asyncio.Future()
                        if failure == "gateway":
                            raise AgentError("DATABASE_UNAVAILABLE", "fixture diagnostic rejected")
                        raise RuntimeError("fixture diagnostic failed")
                    finally:
                        stopped.set()

                with patch.object(PostgresExecutor, "diagnose", unavailable):
                    async with self.http([
                        scripted_call("inspect_table_schema", table_name=self.table),
                        scripted_call("commit_query_contract", **contract),
                        scripted_call("execute_postgresql", sql=statement),
                    ], timeout=2) as (client, _):
                        response = await client.post("/api/query", json={"question": "Show the months with higher volume"})
                        self.assertTrue(stopped.is_set(), "the diagnostic stage did not exit")
                        frames = dict(events(response))
                        self.assertIn("data_ready", frames, response.text)
                        self.assertIn("done", frames)
                        self.assertNotIn("error", frames)
                        trace_id = response.headers["x-trace-id"]
                        result_id = frames["data_ready"]["result_id"]
                        self.assertEqual((await client.get(f"/api/results/{result_id}")).json()["rows"], [])
                        status = (await client.get(f"/api/query/{trace_id}")).json()
                        self.assertEqual(status, {"trace_id": trace_id, "status": "completed", "result_id": result_id})
                        replay_frames = events(await client.post(f"/api/query/{trace_id}/continue"))
                        replay = dict(replay_frames)
                        self.assertEqual(replay["data_ready"], frames["data_ready"])
                        self.assertEqual(replay["audit_summary"], frames["audit_summary"])
                        self.assertEqual(narrative_parts(replay_frames), narrative_parts(events(response)))

                audit = frames["audit_summary"]
                self.assertEqual(audit["execution"]["returned_rows"], 0)
                self.assertTrue(audit["execution"]["empty_diagnostics_incomplete"])
                self.assertIn('"eligible" > 50', audit["sql"])
                self.assertEqual(audit["semantic_contract"]["cohort_filters"], [predicate])
                self.assertIn("The diagnostic stage ended early.", "".join(narrative_parts(events(response))))
                async with self.engine.connect() as conn:
                    payload = await conn.scalar(text("""
                        SELECT audit_payload FROM public.audit_query_logs WHERE trace_id = CAST(:trace AS uuid)
                    """), {"trace": trace_id})
                    self.assertEqual(payload["status"], "completed")
                    self.assertTrue(payload["execution"]["empty_diagnostics_incomplete"])
