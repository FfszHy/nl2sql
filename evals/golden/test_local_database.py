"""Tests for local PostgreSQL evaluation provisioning and disposal."""

import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import asyncpg
import psycopg
from psycopg.conninfo import conninfo_to_dict

from evals.golden.fixture import seed
from evals.golden.local_database import SyntheticDatabase, _local_connection_uri, synthetic_database


_ADMIN_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_TCP = "postgresql://admin:fixture-secret@127.0.0.1/postgres"


class LocalDatabaseValidation(unittest.TestCase):
    def test_local_uris_pin_endpoints_for_both_database_drivers(self):
        supported = (
            (_TCP, "127.0.0.1", "5432"),
            ("postgres://admin@localhost:55432/maintenance", "127.0.0.1", "55432"),
            ("postgresql://admin@[::1]/postgres", "::1", "5432"),
            ("postgresql://admin@/postgres?host=/tmp/pg%20socket&port=55432", "/tmp/pg socket", "55432"),
        )
        with patch.dict(os.environ, {"PGHOST": "example.test", "PGPORT": "6111"}, clear=True):
            for uri, host, port in supported:
                with self.subTest(host=host):
                    effective = conninfo_to_dict(_local_connection_uri(uri))
                    self.assertEqual((effective["host"], effective["port"]), (host, port))
                    self.assertEqual(effective["user"], "admin")
        self.assertNotIn("fixture-secret", repr(SyntheticDatabase(_TCP, "fixture_reader")))

    def test_rejects_unqualified_and_redirectable_urls_without_exposing_password(self):
        rejected = (
            "host=127.0.0.1 dbname=postgres user=admin password=fixture-secret",
            _TCP.replace("127.0.0.1", "example.test"),
            _TCP.replace("127.0.0.1", "127.0.0.1,example.test"),
            _TCP.replace("127.0.0.1", ""),
            _TCP.replace("/postgres", "/"),
            _TCP.replace("127.0.0.1", "[::1%25en0]"),
            _TCP + "?hostaddr=198.51.100.1",
            _TCP + "?service=remote",
            _TCP + "?host=example.test",
            _TCP + "?host=%2Ftmp%2Fsocket",
            _TCP + "?port=5432&port=5433",
            _TCP.replace("127.0.0.1", "") + "?host=%2Ftmp%2Fsocket%2Cexample.test",
            _TCP.replace("127.0.0.1", "") + "?host=relative-socket",
            _TCP.replace("127.0.0.1", "127.0.0.1:65536"),
            _TCP + "#fragment",
        )
        with patch.dict(os.environ, {}, clear=True):
            for index, uri in enumerate(rejected):
                with self.subTest(case=index), self.assertRaises(ValueError) as result:
                    _local_connection_uri(uri)
                self.assertNotIn("fixture-secret", str(result.exception))

    def test_rejects_driver_environment_redirects(self):
        for name in ("PGHOSTADDR", "PGSERVICE"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "override"}, clear=True):
                with self.assertRaisesRegex(ValueError, "Unset PGHOSTADDR and PGSERVICE"):
                    _local_connection_uri(_TCP)


class LocalDatabaseProvisioning(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_creations_are_dropped_after_provision_error(self):
        for failing_command, expected_types in (
            ("CREATE ROLE", ["CREATE ROLE"]),
            ("CREATE DATABASE", ["CREATE ROLE", "GRANT ROLE", "CREATE DATABASE", "DROP ROLE"]),
        ):
            with self.subTest(command=failing_command):
                connection = AsyncMock()
                executed = []

                async def execute(statement):
                    text = statement.as_string()
                    command = "GRANT ROLE" if text.startswith("GRANT") else " ".join(text.split()[:2])
                    executed.append(command)
                    if command == failing_command:
                        raise psycopg.ProgrammingError("synthetic provisioning failure")

                connection.execute.side_effect = execute
                with patch.dict(os.environ, {}, clear=True), patch(
                    "psycopg.AsyncConnection.connect", return_value=connection
                ):
                    with self.assertRaisesRegex(psycopg.ProgrammingError, "provisioning failure"):
                        async with synthetic_database(_TCP):
                            self.fail("An incomplete fixture must not be yielded")
                self.assertEqual(executed, expected_types)

    async def test_connection_error_is_redacted(self):
        with patch.dict(os.environ, {}, clear=True), patch(
            "psycopg.AsyncConnection.connect", side_effect=psycopg.OperationalError(_TCP)
        ):
            with self.assertRaisesRegex(RuntimeError, "Could not connect") as result:
                async with synthetic_database(_TCP):
                    self.fail("An unavailable fixture must not be yielded")
        self.assertNotIn("fixture-secret", str(result.exception))
        self.assertTrue(result.exception.__suppress_context__)


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class LiveLocalDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.admin = await asyncpg.connect(_local_connection_uri(_ADMIN_DSN))
        self.addAsyncCleanup(self.admin.close)

    async def assert_removed(self, fixture):
        name = urlsplit(fixture.dsn).path.removeprefix("/")
        self.assertFalse(await self.admin.fetchval("SELECT EXISTS (SELECT FROM pg_database WHERE datname = $1)", name))
        self.assertFalse(await self.admin.fetchval("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = $1)", fixture.role))

    async def test_seed_works_and_setup_resources_are_dropped(self):
        async with synthetic_database(_ADMIN_DSN) as fixture:
            role = await self.admin.fetchrow("""
                SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolinherit
                FROM pg_roles WHERE rolname = $1
            """, fixture.role)
            self.assertIsNotNone(role)
            self.assertFalse(any(role.values()))
            await seed(fixture.dsn, fixture.role)
            connection = await asyncpg.connect(fixture.dsn)
            try:
                self.assertNotEqual(await connection.fetchval("SELECT current_database()"),
                                    await self.admin.fetchval("SELECT current_database()"))
                self.assertTrue(await connection.fetchval("""
                    SELECT relrowsecurity AND relforcerowsecurity
                    FROM pg_class WHERE oid = 'eda_gold.orders'::regclass
                """))
            finally:
                await connection.close()
        await self.assert_removed(fixture)

    async def test_failure_inside_body_leaves_no_fixture_objects(self):
        with self.assertRaisesRegex(RuntimeError, "synthetic runner failure"):
            async with synthetic_database(_ADMIN_DSN) as fixture:
                raise RuntimeError("synthetic runner failure")
        await self.assert_removed(fixture)
