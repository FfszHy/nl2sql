"""Real PostgreSQL RLS regression against a disposable database and scoped roles.

Set EDA_TEST_POSTGRES_DSN to a test-cluster administrator DSN with permission
to create and drop fixture databases and roles.
"""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from sqlalchemy.engine import make_url

from app.core.errors import AgentError
from app.core.state import Identity
from app.db.pg_pool import create_metadata_engine
from app.tools.pg_executor import PostgresExecutor
from app.tools.probing import ProbeTools


_ADMIN_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_BASE = "attestation.readings"
_UNPROTECTED = "attestation.unprotected_readings"
_NESTED = "attestation.outer_readings"
_OPAQUE = "attestation.computed_readings"
_EAST = Identity(user_id="fixture-analyst", roles=("analyst",), allowed_org_ids=("east",))
_EMPTY = _EAST.model_copy(update={"allowed_org_ids": ()})


def evidence(relation):
    return {
        "unlocked_columns": {relation: dict.fromkeys(("id", "org_id", "category"), "PUBLIC")},
        "committed_contract": {"calculation_type": "count", "cohort_filters": [], "join_path": []},
    }


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class RlsAttestationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        admin = await asyncpg.connect(_ADMIN_DSN)
        self.addAsyncCleanup(admin.close)
        suffix = uuid4().hex[:14]
        self.role = f"eda_attest_reader_{suffix}"
        login = f"eda_attest_login_{suffix}"
        database = f"eda_attest_{suffix}"
        password = uuid4().hex
        await admin.execute(f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        self.addAsyncCleanup(admin.execute, f'DROP ROLE "{self.role}"')
        await admin.execute(f'''
            CREATE ROLE "{login}" LOGIN PASSWORD '{password}' NOINHERIT NOSUPERUSER NOBYPASSRLS
        ''')
        self.addAsyncCleanup(admin.execute, f'DROP ROLE "{login}"')
        await admin.execute(f'GRANT "{self.role}" TO "{login}"')
        await admin.execute(f'CREATE DATABASE "{database}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{database}" WITH (FORCE)')
        await admin.execute(f'REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC')
        await admin.execute(f'GRANT CONNECT ON DATABASE "{database}" TO "{login}"')
        url = make_url(_ADMIN_DSN).set(drivername="postgresql", database=database)
        self.owner = await asyncpg.connect(url.render_as_string(hide_password=False))
        self.addAsyncCleanup(self.owner.close)
        await self.owner.execute(f'''
            CREATE SCHEMA attestation;
            CREATE TABLE {_BASE} (id integer PRIMARY KEY, org_id text NOT NULL, category text NOT NULL);
            INSERT INTO {_BASE} VALUES (1, 'east', 'open'), (2, 'east', 'pending'), (3, 'west', 'closed');
            CREATE TABLE {_UNPROTECTED} AS TABLE {_BASE};
            ALTER TABLE {_BASE} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {_BASE} FORCE ROW LEVEL SECURITY;
            CREATE POLICY org_scope ON {_BASE} FOR SELECT TO "{self.role}" USING (
                org_id IN (SELECT pg_catalog.jsonb_array_elements_text(
                    nullif(pg_catalog.current_setting('app.allowed_org_ids', true), '')::jsonb
                ))
            );
            CREATE VIEW attestation.inner_readings WITH (security_invoker = true) AS
                SELECT id, org_id, category FROM {_BASE};
            CREATE VIEW {_NESTED} WITH (security_invoker = true) AS
                SELECT id, org_id, category FROM attestation.inner_readings;
            CREATE FUNCTION attestation.fixture_category() RETURNS text LANGUAGE SQL IMMUTABLE
                AS $$ SELECT 'constant'::text $$;
            CREATE VIEW {_OPAQUE} WITH (security_invoker = true) AS
                SELECT id, org_id, attestation.fixture_category() AS category FROM {_BASE};
            REVOKE EXECUTE ON FUNCTION attestation.fixture_category() FROM PUBLIC;
            GRANT EXECUTE ON FUNCTION attestation.fixture_category() TO "{self.role}";
            GRANT USAGE ON SCHEMA attestation TO "{self.role}";
            GRANT SELECT ON {_BASE}, {_UNPROTECTED}, attestation.inner_readings, {_NESTED}, {_OPAQUE}
                TO "{self.role}";
            CREATE TABLE public.meta_enum_dict (
                table_name text NOT NULL, column_name text NOT NULL, scope_key text NOT NULL,
                enum_values jsonb NOT NULL, PRIMARY KEY (table_name, column_name, scope_key)
            );
            GRANT USAGE ON SCHEMA public TO "{login}";
            GRANT SELECT ON public.meta_enum_dict TO "{login}";
        ''')
        app_dsn = url.set(username=login, password=password).render_as_string(hide_password=False)
        pool = await asyncpg.create_pool(app_dsn, min_size=1, max_size=1, statement_cache_size=0)
        self.addAsyncCleanup(pool.close)
        metadata = create_metadata_engine(app_dsn)
        self.addAsyncCleanup(metadata.dispose)
        self.executor = PostgresExecutor(pool, self.role)
        self.probes = ProbeTools(self.executor, metadata)

    def operations(self, identity, relation):
        disclosed = evidence(relation)
        return {
            "execute": lambda: self.executor.execute(
                identity, disclosed, f"SELECT COUNT(id) AS total FROM {relation}"
            ),
            "preview": lambda: self.probes.preview_sample_rows(identity, disclosed, relation, ["org_id", "category"]),
            "enum": lambda: self.probes.probe_column_values(identity, disclosed, relation, "category"),
        }

    async def assert_scoped(self, identity, relation, rows):
        operations = self.operations(identity, relation)
        result = await operations["execute"]()
        self.assertEqual(result["columns"], ["total"])
        self.assertEqual(result["rows"], [[len(rows)]])
        preview = await operations["preview"]()
        self.assertCountEqual(preview["rows"], rows)
        enum = await operations["enum"]()
        self.assertEqual(enum, {"source": "bounded_sample", "values": sorted({row[1] for row in rows})})

    async def assert_refused(self, relation, code):
        with patch.object(self.executor, "preflight", side_effect=AssertionError("Attest before SQL preflight")):
            for name, operation in self.operations(_EAST, relation).items():
                with self.subTest(relation=relation, operation=name):
                    with self.assertRaises(AgentError) as error:
                        await operation()
                    self.assertEqual(error.exception.code, code)

    async def assert_select_granted(self, relation):
        self.assertTrue(await self.owner.fetchval(
            "SELECT pg_catalog.has_table_privilege($1, $2, 'SELECT')", self.role, relation
        ))

    async def test_unprotected_and_disabled_rls_fail_with_select_granted(self):
        await self.assert_select_granted(_UNPROTECTED)
        await self.assert_refused(_UNPROTECTED, "RLS_UNAVAILABLE")
        await self.assert_scoped(_EAST, _BASE, [["east", "open"], ["east", "pending"]])
        await self.owner.execute(f"ALTER TABLE {_BASE} DISABLE ROW LEVEL SECURITY")
        await self.assert_select_granted(_BASE)
        await self.assert_refused(_BASE, "RLS_UNAVAILABLE")
        await self.assert_refused(_NESTED, "RLS_UNAVAILABLE")
        await self.owner.execute(f"ALTER TABLE {_BASE} ENABLE ROW LEVEL SECURITY")
        await self.assert_scoped(_EAST, _BASE, [["east", "open"], ["east", "pending"]])

    async def test_empty_scope_and_nested_invoker_views_remain_scoped(self):
        await self.assert_scoped(_EAST, _NESTED, [["east", "open"], ["east", "pending"]])
        await self.assert_scoped(_EMPTY, _BASE, [])
        await self.assert_scoped(_EMPTY, _NESTED, [])

    async def test_view_with_opaque_function_refuses_before_planning(self):
        await self.assert_select_granted(_OPAQUE)
        await self.assert_refused(_OPAQUE, "RLS_UNAVAILABLE")

    async def test_select_revoke_and_regrant_take_effect_in_the_same_runtime_pool(self):
        await self.assert_scoped(_EAST, _BASE, [["east", "open"], ["east", "pending"]])
        await self.owner.execute(f'REVOKE SELECT ON {_BASE} FROM "{self.role}"')
        await self.assert_refused(_BASE, "DATA_ACCESS_DENIED")
        await self.owner.execute(f'GRANT SELECT ON {_BASE} TO "{self.role}"')
        await self.assert_scoped(_EAST, _BASE, [["east", "open"], ["east", "pending"]])
