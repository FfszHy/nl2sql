"""Opt-in acceptance for the actual runtime under isolated PostgreSQL service roles.

EDA_TEST_POSTGRES_DSN is a test-cluster administrator DSN. The fixture creates
and removes its own databases/roles. Model calls and signing-key lookup are local.
"""

import asyncio
import json
import os
import sys
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
import httpx
import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.engine import make_url

from app.admin import migrate
from app.api.runtime import open_runtime
from app.core.config import MigrationSettings, Settings
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine
from app.main import create_app
from evals.test_runtime import CONTRACT, events, scripted_call


_ADMIN_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_TABLE = "fixture_usage.metering"
_QUESTION = "What is the total metered usage?"
_INTERRUPTED = "Test an interrupted metering query"
_MODEL = "fixture-tool-model"
_MODEL_URL = "https://provider.example.test/v1"
_REAL_CLIENT = httpx.AsyncClient


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class DeploymentPermissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.admin = await asyncpg.connect(_ADMIN_DSN)
        self.addAsyncCleanup(self.admin.close)
        self.suffix = uuid4().hex[:14]
        self.owner, owner_password = await self.create_login("owner")
        metadata_app, metadata_password = await self.create_login("metadata")
        checkpoint_app, checkpoint_password = await self.create_login("checkpoint")
        warehouse_app, warehouse_password = await self.create_login("warehouse")
        reviewer, reviewer_password = await self.create_login("reviewer")
        self.executor = f"eda_executor_{self.suffix}"
        await self.admin.execute(f'CREATE ROLE "{self.executor}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        self.addAsyncCleanup(self.admin.execute, f'DROP ROLE "{self.executor}"')
        await self.admin.execute(f'GRANT "{self.executor}" TO "{warehouse_app}"')

        metadata_db = await self.create_database("metadata", metadata_app)
        checkpoint_db = await self.create_database("checkpoint", checkpoint_app)
        warehouse_db = await self.create_database("warehouse", warehouse_app)
        await self.admin.execute(f'GRANT CONNECT ON DATABASE "{metadata_db}" TO "{reviewer}"')
        self.reviewer_dsn = self.dsn(metadata_db, reviewer, reviewer_password)
        await self.admin.execute(
            f'ALTER ROLE "{metadata_app}" IN DATABASE "{metadata_db}" SET search_path TO pg_catalog, public'
        )
        await self.admin.execute(
            f'ALTER ROLE "{checkpoint_app}" IN DATABASE "{checkpoint_db}" SET search_path TO public'
        )
        self.metadata_owner = self.dsn(metadata_db, self.owner, owner_password)
        self.warehouse_owner = self.dsn(warehouse_db, self.owner, owner_password)
        self.checkpoint_owner = self.dsn(checkpoint_db, self.owner, owner_password)

        bootstrap = await asyncpg.connect(self.dsn(metadata_db))
        try:
            # Installing shared extensions can require a cluster administrator.
            await bootstrap.execute("CREATE EXTENSION vector; CREATE EXTENSION pg_trgm")
        finally:
            await bootstrap.close()

        self.settings = Settings(
            _env_file=None,
            metadata_dsn=self.dsn(metadata_db, metadata_app, metadata_password),
            checkpoint_dsn=self.dsn(checkpoint_db, checkpoint_app, checkpoint_password),
            business_dsn=self.dsn(warehouse_db, warehouse_app, warehouse_password),
            executor_role=self.executor,
            oidc_issuer="https://sso.example.test", oidc_jwks_url="https://sso.example.test/jwks",
            oidc_audience="fixture-analytics", chat_base_url=_MODEL_URL, chat_model=_MODEL,
            chat_api_key="fixture-model-key", data_key=Fernet.generate_key().decode(),
        )
        migration = MigrationSettings(
            _env_file=None, metadata_dsn=self.settings.metadata_dsn, checkpoint_dsn=self.settings.checkpoint_dsn,
            migration_dsn=self.metadata_owner, checkpoint_migration_dsn=self.checkpoint_owner,
        )
        await asyncio.wait_for(asyncio.gather(migrate(migration), migrate(migration)), timeout=20)
        await self.grant_app_permissions(metadata_app, checkpoint_app, reviewer)
        await self.seed_catalog()
        self.signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    async def create_login(self, purpose):
        role = f"eda_{purpose}_{self.suffix}"
        password = uuid4().hex
        await self.admin.execute(f"""
            CREATE ROLE "{role}" LOGIN PASSWORD '{password}'
            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT
        """)
        self.addAsyncCleanup(self.admin.execute, f'DROP ROLE "{role}"')
        return role, password

    async def create_database(self, purpose, app_role):
        name = f"eda_{purpose}_{self.suffix}"
        await self.admin.execute(f'CREATE DATABASE "{name}" OWNER "{self.owner}"')
        self.addAsyncCleanup(self.admin.execute, f'DROP DATABASE "{name}" WITH (FORCE)')
        await self.admin.execute(f'REVOKE CONNECT ON DATABASE "{name}" FROM PUBLIC')
        await self.admin.execute(f'GRANT CONNECT ON DATABASE "{name}" TO "{app_role}"')
        return name

    @staticmethod
    def dsn(database, username=None, password=None):
        url = make_url(_ADMIN_DSN).set(database=database)
        if username is not None:
            url = url.set(username=username, password=password)
        return url.render_as_string(hide_password=False)

    async def grant_app_permissions(self, metadata_app, checkpoint_app, reviewer):
        metadata = await asyncpg.connect(self.metadata_owner)
        try:
            await metadata.execute(f"""
                REVOKE CREATE ON SCHEMA public FROM PUBLIC;
                GRANT USAGE ON SCHEMA public TO "{metadata_app}";
                GRANT SELECT ON public.meta_catalog_revision, public.meta_domains,
                    public.meta_subject_clusters, public.meta_tables, public.meta_columns,
                    public.meta_relations, public.meta_knowledge_assets, public.meta_enum_dict,
                    public.v_searchable_assets TO "{metadata_app}";
                GRANT SELECT, INSERT, DELETE ON public.query_results TO "{metadata_app}";
                GRANT UPDATE (ciphertext, expires_at) ON public.query_results TO "{metadata_app}";
                GRANT INSERT (trace_id, user_id, user_roles, rls_scope, user_query, audit_payload)
                    ON public.audit_query_logs TO "{metadata_app}";
                GRANT SELECT (trace_id, user_id, user_roles, rls_scope, audit_payload)
                    ON public.audit_query_logs TO "{metadata_app}";
                GRANT USAGE ON SCHEMA public TO "{reviewer}";
                GRANT SELECT ON public.v_query_audit_review TO "{reviewer}";
            """)
        finally:
            await metadata.close()
        checkpoints = await asyncpg.connect(self.checkpoint_owner)
        try:
            await checkpoints.execute(f"""
                REVOKE CREATE ON SCHEMA public FROM PUBLIC;
                GRANT USAGE ON SCHEMA public TO "{checkpoint_app}";
                GRANT SELECT, INSERT, UPDATE ON public.checkpoints, public.checkpoint_blobs,
                    public.checkpoint_writes TO "{checkpoint_app}";
            """)
        finally:
            await checkpoints.close()

    async def seed_catalog(self):
        warehouse = await asyncpg.connect(self.warehouse_owner)
        try:
            await warehouse.execute(f"""
                CREATE SCHEMA fixture_usage;
                CREATE TABLE {_TABLE} (id integer PRIMARY KEY, org_id text, units integer);
                INSERT INTO {_TABLE} VALUES (1, 'east', 3), (2, 'east', 4), (3, 'west', 950);
                ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY;
                ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY;
                CREATE POLICY scope ON {_TABLE} FOR SELECT TO "{self.executor}" USING (
                    org_id IN (SELECT jsonb_array_elements_text(
                        NULLIF(current_setting('app.allowed_org_ids', true), '')::jsonb
                    ))
                );
                GRANT USAGE ON SCHEMA fixture_usage TO "{self.executor}";
                GRANT SELECT ON {_TABLE} TO "{self.executor}";
            """)
        finally:
            await warehouse.close()
        manifest = CatalogManifest.model_validate({
            "domains": [{"domain_id": "usage", "domain_name_zh": "用量", "domain_name_en": "Usage",
                         "description": "Metered usage", "acl_roles": ["analyst"]}],
            "tables": [{"table_name": _TABLE, "summary": "Metered usage", "grain": "one meter entry",
                        "domain_id": "usage", "default_column_security": "PUBLIC", "acl_roles": ["analyst"]}],
        })
        metadata_engine = create_metadata_engine(self.metadata_owner)
        warehouse_engine = create_metadata_engine(self.warehouse_owner)
        try:
            await refresh_catalog(metadata_engine, warehouse_engine, manifest, None)
        finally:
            await warehouse_engine.dispose()
            await metadata_engine.dispose()

    def token(self, org="east"):
        instant = int(time.time())
        return jwt.encode({
            "iss": self.settings.oidc_issuer, "aud": self.settings.oidc_audience,
            "sub": "fixture-analyst", "roles": ["analyst"], "allowed_org_ids": [org],
            "locale": "en-US", "iat": instant, "exp": instant + 60,
        }, self.signer, algorithm="RS256")

    @asynccontextmanager
    async def api(self, turns):
        expected = iter(turns)
        requests = []

        def completion(request):
            self.assertEqual(str(request.url), f"{_MODEL_URL}/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-model-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], _MODEL)
            requests.append(payload)
            if any(item.get("content") == _INTERRUPTED for item in payload["messages"] if item["role"] == "user"):
                raise RuntimeError("synthetic interruption after admission")
            call = next(expected)
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [{
                    "id": call["id"], "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }]},
            }]})

        provider = _REAL_CLIENT(transport=httpx.MockTransport(completion))
        with patch("app.api.runtime.httpx.AsyncClient", return_value=provider):
            async with open_runtime(self.settings) as runtime:
                runtime.verifier.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(
                    key=self.signer.public_key(),
                ))
                async with _REAL_CLIENT(transport=httpx.ASGITransport(app=create_app(runtime)),
                                        base_url="http://testserver",
                                        headers={"Authorization": f"Bearer {self.token()}"}) as client:
                    yield client, runtime, requests

    async def assert_role_restricted(self, dsn, table):
        connection = await asyncpg.connect(dsn.get_secret_value())
        self.addAsyncCleanup(connection.close)
        flags = await connection.fetchrow("""
            SELECT rolsuper, rolbypassrls, has_schema_privilege(current_user, 'public', 'CREATE')
            FROM pg_catalog.pg_roles WHERE rolname = current_user
        """)
        self.assertEqual(tuple(flags), (False, False, False))
        self.assertEqual(await connection.fetchval("""
            SELECT tableowner FROM pg_catalog.pg_tables WHERE schemaname = 'public' AND tablename = $1
        """, table), self.owner)
        with self.assertRaises(asyncpg.InsufficientPrivilegeError):
            await connection.execute("CREATE TABLE public.forbidden_runtime_ddl (id bigint)")
        return connection

    async def test_actual_runtime_uses_nonowner_roles_without_ddl_or_audit_mutation(self):
        since = await self.admin.fetchval("SELECT clock_timestamp()")
        clarification = scripted_call("ask_clarification", questions=[{
            "id": "scope", "prompt": "Which scope?",
            "options": [{"id": "full", "label": "All permitted rows"}, {"id": "sample", "label": "Samples"}],
        }])
        async with self.api([
            scripted_call("search_assets", query="metered usage"),
            scripted_call("inspect_table_schema", table_name=_TABLE),
            clarification,
        ]) as (client, _, requests):
            ready = await client.get("/readyz")
            self.assertEqual(ready.status_code, 200, ready.text)
            self.assertEqual(ready.json(), {"status": "ready"})
            self.assertEqual(requests, [])
            first = await client.post("/api/query", json={"question": _QUESTION})
            self.assertEqual(first.status_code, 200)
            framed = dict(events(first))
            self.assertIn("clarification_required", framed, first.text)
            trace = framed["clarification_required"]["trace_id"]
            self.assertEqual(len(requests), 3)
            observed = json.loads(requests[1]["messages"][-1]["content"])
            self.assertIn(_TABLE, {item["asset_id"] for item in observed["assets"]})

        contract = {**CONTRACT, "grain": "one total", "numerator": {
            "expression": f"SUM({_TABLE}.units)", "output_column": "units",
        }}
        async with self.api([
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=f"SELECT SUM(units) AS units FROM {_TABLE}"),
        ]) as (client, runtime, requests):
            paused = await client.get(f"/api/query/{trace}")
            self.assertEqual(paused.json()["status"], "clarification")
            answer = await client.post(f"/api/query/{trace}/resume", json={"answers": {"scope": ["full"]}})
            framed = dict(events(answer))
            self.assertIn("data_ready", framed, answer.text)
            result_id = framed["data_ready"]["result_id"]
            self.assertEqual(framed["data_ready"]["summary_measure_column"], "units")
            self.assertNotIn("rows", framed["data_ready"])
            self.assertEqual(framed["audit_summary"]["status"], "completed")
            self.assertEqual(framed["audit_summary"]["clarifications"][0]["option_ids"], ["full"])
            result = await client.get(f"/api/results/{result_id}")
            self.assertEqual(result.json()["rows"], [[7]])
            foreign_scope = {"Authorization": f"Bearer {self.token('west')}"}
            self.assertEqual((await client.get(f"/api/results/{result_id}", headers=foreign_scope)).status_code, 404)
            self.assertEqual((await client.get(f"/api/query/{trace}")).json()["result_id"], result_id)
            replay = dict(events(await client.post(f"/api/query/{trace}/continue")))
            self.assertEqual(replay["data_ready"]["result_id"], result_id)
            self.assertEqual(len(requests), 2)
            await runtime.results.purge_expired()

            interrupted = dict(events(await client.post("/api/query", json={"question": _INTERRUPTED})))
            self.assertEqual(interrupted["error"]["code"], "QUERY_UNAVAILABLE")
            self.assertEqual(interrupted["audit_summary"]["status"], "failed")
            failed_trace = interrupted["error"]["trace_id"]
            archived = await client.get(f"/api/query/{failed_trace}")
            self.assertEqual(archived.json()["error"]["code"], "QUERY_UNAVAILABLE")
            failed_replay = dict(events(await client.post(f"/api/query/{failed_trace}/continue")))
            self.assertEqual(failed_replay["error"], interrupted["error"])
            self.assertEqual(len(requests), 3)

        until = await self.admin.fetchval("SELECT clock_timestamp()")
        await self.assert_audit_sample(since, until, framed["audit_summary"], interrupted["audit_summary"])

        metadata = await self.assert_role_restricted(self.settings.metadata_dsn, "audit_query_logs")
        self.assertEqual(await metadata.fetchval("SHOW search_path"), "pg_catalog, public")
        self.assertEqual(await metadata.fetchval("""
            SELECT count(trace_id) FROM public.audit_query_logs WHERE trace_id = $1
        """, UUID(trace)), 1)
        for denied in (
            "UPDATE public.audit_query_logs SET audit_payload = audit_payload WHERE false",
            "DELETE FROM public.audit_query_logs WHERE false",
            "SELECT user_query FROM public.audit_query_logs LIMIT 0",
            "UPDATE public.query_results SET catalog_generation = catalog_generation WHERE false",
            "UPDATE public.meta_tables SET summary = summary WHERE false",
        ):
            with self.subTest(statement=denied), self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await metadata.execute(denied)

        checkpoints = await self.assert_role_restricted(self.settings.checkpoint_dsn, "checkpoints")
        self.assertEqual(await checkpoints.fetchval("SHOW search_path"), "public")
        self.assertGreater(await checkpoints.fetchval("""
            SELECT count(*) FROM public.checkpoints WHERE thread_id = $1
        """, trace), 0)
        for denied in (
            "SELECT * FROM public.checkpoint_migrations LIMIT 0",
            "DELETE FROM public.checkpoints WHERE false",
        ):
            with self.subTest(statement=denied), self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await checkpoints.execute(denied)

    async def assert_audit_sample(self, since, until, completed, failed):
        command = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.admin", "audit-sample", "--since", since.isoformat(),
            "--until", until.isoformat(), "--limit", "2",
            env={**os.environ, "EDA_AUDIT_REVIEW_DSN": self.reviewer_dsn},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(command.communicate(), timeout=10)
        finally:
            if command.returncode is None:
                command.kill()
                await command.wait()
        self.assertEqual(command.returncode, 0, errors.decode())
        self.assertEqual(errors, b"")
        records = json.loads(output)["records"]
        self.assertEqual([row["trace_id"] for row in records], [failed["trace_id"], completed["trace_id"]])
        for record, audit in zip(records, (failed, completed), strict=True):
            timestamp = datetime.fromisoformat(record["created_at"])
            self.assertTrue(since <= timestamp < until)
            execution = audit["execution"]
            expected = {
                "trace_id": audit["trace_id"], "created_at": record["created_at"],
                "status": audit["status"], "catalog_generation": audit["catalog_generation"],
                "error_code": audit["error_code"], "sql_hash": execution["sql_hash"],
                "explain_total_cost": (Decimal(str(execution["explain_total_cost"]))
                                       if execution["explain_total_cost"] is not None else None),
                "returned_rows": execution["returned_rows"], "repair_attempts": execution["repair_attempts"],
                "has_contract": audit["semantic_contract"] is not None,
                "knowledge_ref_count": len(audit["knowledge_refs"]),
                "clarification_count": len(audit["clarifications"]),
                "diagnostic_count": len(execution["empty_diagnostics"]),
            }
            if record["explain_total_cost"] is not None:
                record["explain_total_cost"] = Decimal(record["explain_total_cost"])
            self.assertEqual(record, expected)

        reviewer = await asyncpg.connect(self.reviewer_dsn)
        try:
            for denied in ("SELECT user_query FROM public.audit_query_logs LIMIT 0",
                           "SELECT ciphertext FROM public.query_results LIMIT 0"):
                with self.subTest(statement=denied), self.assertRaises(asyncpg.InsufficientPrivilegeError):
                    await reviewer.execute(denied)
        finally:
            await reviewer.close()
