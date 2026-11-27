"""Run audit sampling against an isolated cluster with a separate reviewer login."""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from app.admin import migrate
from app.audit.review import sample_audit
from app.core.config import MigrationSettings


_ADMIN_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_PRIVATE = "PRIVATE_AUDIT_FIXTURE_DATA"
_HASH = "c" * 64
_VIEW = "public.v_query_audit_review"
_FIELDS = {
    "trace_id", "created_at", "status", "catalog_generation", "error_code", "sql_hash", "explain_total_cost",
    "returned_rows", "repair_attempts", "has_contract", "knowledge_ref_count", "clarification_count", "diagnostic_count",
}


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class AuditReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        administrator = await psycopg.AsyncConnection.connect(_ADMIN_DSN, autocommit=True)
        self.addAsyncCleanup(administrator.close)
        suffix = uuid4().hex[:14]
        database_name = f"eda_review_{suffix}"
        reviewer_name = f"eda_review_login_{suffix}"
        database = sql.Identifier(database_name)
        reviewer = sql.Identifier(reviewer_name)
        password = uuid4().hex
        await administrator.execute(sql.SQL("""
            CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT
        """).format(reviewer, sql.Literal(password)))
        self.addAsyncCleanup(administrator.execute, sql.SQL("DROP ROLE {}").format(reviewer))
        await administrator.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(database))
        self.addAsyncCleanup(administrator.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database))
        await administrator.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(database))
        await administrator.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, reviewer))

        owner_dsn = make_conninfo(_ADMIN_DSN, dbname=database_name)
        self.reviewer_dsn = make_conninfo(owner_dsn, user=reviewer_name, password=password)
        self.reviewer_password = password
        await migrate(MigrationSettings(_env_file=None, metadata_dsn=owner_dsn, checkpoint_dsn=owner_dsn))
        self.owner = await psycopg.AsyncConnection.connect(owner_dsn, autocommit=True)
        self.addAsyncCleanup(self.owner.close)
        await self.owner.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(reviewer))
        async with await psycopg.AsyncConnection.connect(self.reviewer_dsn, autocommit=True) as connection:
            row = await (await connection.execute(
                "SELECT current_user, has_table_privilege(current_user, %s, 'SELECT')", (_VIEW,),
            )).fetchone()
            self.assertEqual(row, (reviewer_name, False))
        await self.owner.execute(sql.SQL("GRANT SELECT ON public.v_query_audit_review TO {}").format(reviewer))

    async def test_reviewer_can_read_only_the_projection(self):
        async with await psycopg.AsyncConnection.connect(self.reviewer_dsn, autocommit=True) as connection:
            cursor = await connection.execute("SELECT * FROM public.v_query_audit_review LIMIT 0")
            self.assertEqual({field.name for field in cursor.description}, _FIELDS)
            for relation in ("audit_query_logs", "query_results"):
                with self.subTest(relation=relation), self.assertRaises(InsufficientPrivilege):
                    await connection.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(sql.Identifier("public", relation)))
            row = await (await connection.execute("""
                SELECT has_table_privilege(current_user, %s, 'INSERT'),
                       has_table_privilege(current_user, %s, 'UPDATE'),
                       has_table_privilege(current_user, %s, 'DELETE')
            """, (_VIEW, _VIEW, _VIEW))).fetchone()
            self.assertEqual(row, (False, False, False))

    async def test_sample_uses_half_open_window_and_excludes_sensitive_payload(self):
        since = datetime(2026, 11, 26, 8, 0, tzinfo=timezone(timedelta(hours=8)))
        until = since + timedelta(hours=1)
        middle = since + timedelta(minutes=30)
        completed_id, failed_id, legacy_id = (UUID(int=value) for value in (1, 2, 3))
        completed = {
            "status": "completed", "catalog_generation": 17, "error_code": None,
            "metric_info": {"asset_id": _PRIVATE}, "semantic_contract": {"grain": _PRIVATE},
            "knowledge_refs": [{"title": _PRIVATE}, {"asset_id": _PRIVATE}],
            "join_path": [{"left": _PRIVATE}], "probed_values": [_PRIVATE],
            "clarifications": [{"option_ids": [_PRIVATE]}],
            "execution": {
                "sql_hash": _HASH, "sql": f"SELECT '{_PRIVATE}'", "explain_total_cost": 12.5, "returned_rows": 0,
                "repair_attempts": 1, "empty_diagnostics": [{"removed_condition": _PRIVATE}],
            },
        }
        failed = {"status": "failed", "error_code": "COST_EXCEEDED",
                  "terminal_failure": {"code": "COST_EXCEEDED", "message": _PRIVATE}}
        malformed = {"status": _PRIVATE, "error_code": _PRIVATE, "catalog_generation": _PRIVATE,
                     "knowledge_refs": _PRIVATE, "clarifications": _PRIVATE, "semantic_contract": _PRIVATE,
                     "execution": {"sql_hash": _PRIVATE, "explain_total_cost": _PRIVATE, "returned_rows": _PRIVATE,
                                   "repair_attempts": _PRIVATE, "empty_diagnostics": _PRIVATE}}
        rows = (
            (UUID(int=4), since - timedelta(microseconds=1), completed),
            (completed_id, since, completed),
            (failed_id, middle, failed),
            (legacy_id, middle, malformed),
            (UUID(int=5), until, completed),
        )
        async with self.owner.cursor() as cursor:
            await cursor.executemany("""
                INSERT INTO public.audit_query_logs (
                    trace_id, created_at, user_id, user_roles, rls_scope, user_query, audit_payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, [(trace, stamp, _PRIVATE, [_PRIVATE], Jsonb({"allowed_org_ids": [_PRIVATE]}), _PRIVATE, Jsonb(payload))
                    for trace, stamp, payload in rows])

        reports = await sample_audit(self.reviewer_dsn, since, until, limit=10)
        self.assertEqual([str(row["trace_id"]) for row in reports], [str(legacy_id), str(failed_id), str(completed_id)])
        self.assertEqual([row["status"] for row in reports], ["unknown", "failed", "completed"])
        self.assertTrue(all(set(row) == _FIELDS for row in reports))
        legacy, failed_row, completed_row = reports
        self.assertEqual(legacy["error_code"], "OTHER")
        for field in ("catalog_generation", "sql_hash", "explain_total_cost", "returned_rows", "repair_attempts"):
            self.assertIsNone(legacy[field])
        self.assertEqual(failed_row["error_code"], "COST_EXCEEDED")
        self.assertIsNone(failed_row["returned_rows"])
        self.assertFalse(failed_row["has_contract"])
        self.assertEqual(completed_row, {
            "trace_id": completed_row["trace_id"], "created_at": since, "status": "completed",
            "catalog_generation": 17, "error_code": None, "sql_hash": _HASH, "explain_total_cost": Decimal("12.5"),
            "returned_rows": 0, "repair_attempts": 1, "has_contract": True, "knowledge_ref_count": 2,
            "clarification_count": 1, "diagnostic_count": 1,
        })
        self.assertNotIn(_PRIVATE, json.dumps(reports, default=str))
        self.assertEqual(await sample_audit(self.reviewer_dsn, since, until, limit=1), reports[:1])
        self.assertEqual(await sample_audit(self.reviewer_dsn, since, until, limit=10, status="failed"), [failed_row])

        command = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.admin", "audit-sample", "--since", since.isoformat(), "--until", until.isoformat(),
            "--status", "completed", "--limit", "1", env=dict(os.environ, EDA_AUDIT_REVIEW_DSN=self.reviewer_dsn),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(command.communicate(), timeout=10)
        finally:
            if command.returncode is None:
                command.kill()
                await command.wait()
        for sensitive in (_PRIVATE, self.reviewer_password):
            self.assertFalse(sensitive.encode() in output + errors, "The audit command exposed private fixture data")
        self.assertEqual(command.returncode, 0, errors.decode())
        self.assertEqual(errors, b"")
        report = json.loads(output)
        self.assertEqual((report["status"], report["limit"]), ("completed", 1))
        [record] = report["records"]
        self.assertEqual(record, {
            **completed_row, "trace_id": str(completed_id), "created_at": since.astimezone(timezone.utc).isoformat(),
            "explain_total_cost": "12.5",
        })
