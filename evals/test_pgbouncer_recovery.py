"""Exercise a dedicated, single-server-connection PgBouncer transaction pool.

TEST_PG_GATEWAY_DSN is the direct administrator connection to the test database.
TEST_PG_GATEWAY_PROXY_DSN reaches the same database and login through PgBouncer.
"""

import asyncio
import os
import unittest
from uuid import uuid4

import asyncpg

from app.core.errors import AgentError
from app.core.state import Identity
from app.tools.pg_executor import PostgresExecutor


_ADMIN_DSN = os.getenv("TEST_PG_GATEWAY_DSN")
_PROXY_DSN = os.getenv("TEST_PG_GATEWAY_PROXY_DSN")
_SCOPE = """
    SELECT pg_catalog.pg_backend_pid() AS pid, current_user AS active_role, session_user AS login_role,
           nullif(current_setting('app.current_user_id', true), '') AS actor,
           nullif(current_setting('app.allowed_org_ids', true), '') AS orgs,
           current_setting('transaction_read_only') AS read_only,
           current_setting('statement_timeout') AS statement_timeout,
           current_setting('lock_timeout') AS lock_timeout,
           current_setting('TimeZone') AS timezone
"""


@unittest.skipUnless(_ADMIN_DSN and _PROXY_DSN, "requires direct PostgreSQL and dedicated PgBouncer DSNs")
class PgBouncerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.admin = await asyncpg.connect(_ADMIN_DSN, timeout=5)
        self.addAsyncCleanup(self.admin.close)
        suffix = uuid4().hex[:12]
        schema, self.role = f"pool_recovery_{suffix}", f"pool_reader_{suffix}"
        self.table = f"{schema}.readings"
        await self.admin.execute(f"CREATE ROLE {self.role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        self.addAsyncCleanup(self.admin.execute, f"DROP ROLE {self.role}")
        await self.admin.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(self.admin.execute, f"DROP SCHEMA {schema} CASCADE")
        await self.admin.execute(f"""
            CREATE TABLE {self.table} (id integer PRIMARY KEY, actor text NOT NULL, org text NOT NULL);
            INSERT INTO {self.table} VALUES
                (1, 'alice', 'north'), (2, 'bob', 'south'), (3, 'alice', 'south'), (4, 'bob', 'north');
            ALTER TABLE {self.table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY reader_scope ON {self.table} FOR SELECT TO {self.role} USING (
                actor = current_setting('app.current_user_id', true)
                AND org IN (SELECT pg_catalog.jsonb_array_elements_text(
                    nullif(current_setting('app.allowed_org_ids', true), '')::jsonb))
            );
            GRANT USAGE ON SCHEMA {schema} TO {self.role};
            GRANT SELECT ON {self.table} TO {self.role};
        """)
        self.table_oid = await self.admin.fetchval("SELECT to_regclass($1)::oid", self.table)
        self.pool = await asyncpg.create_pool(_PROXY_DSN, min_size=1, max_size=1,
                                              statement_cache_size=0, timeout=5, command_timeout=10)
        self.addAsyncCleanup(self.pool.close)
        self.peer = await asyncpg.connect(_PROXY_DSN, statement_cache_size=0, timeout=5, command_timeout=5)
        self.addAsyncCleanup(self.peer.close)
        self.evidence = {
            "unlocked_columns": {self.table: {"id": "PUBLIC"}},
            "committed_contract": {"calculation_type": "sum", "cohort_filters": [], "join_path": []},
        }
        self.sql = f"SELECT id FROM {self.table}"
        self.alice = Identity(user_id="alice", roles=(), allowed_org_ids=("north",))
        self.bob = Identity(user_id="bob", roles=(), allowed_org_ids=("south",))

    async def idle_scope(self):
        async with self.pool.acquire(timeout=5) as connection:
            state = dict(await connection.fetchrow(_SCOPE))
            # The first client is still connected. A second client can obtain the same
            # server connection only when the former relinquishes it after its transaction.
            self.assertEqual(dict(await self.peer.fetchrow(_SCOPE)), state)
        self.assertEqual(self.pool.get_idle_size(), self.pool.get_size())
        self.assertEqual(state["active_role"], state["login_role"])
        self.assertIsNone(state["actor"])
        self.assertIsNone(state["orgs"])
        self.assertEqual(state["read_only"], "off")
        return state

    async def blocked_backend(self):
        async with asyncio.timeout(5):
            while True:
                pid = await self.admin.fetchval("""
                    SELECT pid FROM pg_catalog.pg_locks
                    WHERE locktype = 'relation' AND relation = $1
                      AND mode = 'AccessShareLock' AND NOT granted
                """, self.table_oid)
                if pid is not None:
                    return pid
                await asyncio.sleep(0.02)

    async def test_tenant_scope_does_not_leak_after_timeout_and_cancellation(self):
        original = await self.idle_scope()
        executor = PostgresExecutor(self.pool, self.role, lock_timeout_ms=100)
        zone = "America/New_York" if original["timezone"] == "Asia/Shanghai" else "Asia/Shanghai"
        alice = self.alice.model_copy(update={"timezone": zone})
        async with executor.read_transaction(alice) as connection:
            active = await connection.fetchrow(_SCOPE)
            self.assertEqual(active["pid"], original["pid"])
            self.assertEqual(active["timezone"], zone)
        first = await executor.execute(alice, self.evidence, self.sql)
        self.assertEqual(first["rows"], [[1]])
        self.assertEqual(await self.idle_scope(), original)

        async with self.admin.transaction():
            await self.admin.execute(f"LOCK TABLE {self.table} IN ACCESS EXCLUSIVE MODE")
            with self.assertRaises(AgentError) as raised:
                await executor.execute(alice, self.evidence, self.sql)
            self.assertEqual(raised.exception.code, "COST_EXCEEDED")

        self.assertEqual(await self.idle_scope(), original)
        recovered = await executor.execute(self.bob, self.evidence, self.sql)
        self.assertEqual(recovered["rows"], [[2]])

        cancellable = PostgresExecutor(self.pool, self.role, lock_timeout_ms=9_000)
        async with self.admin.transaction():
            await self.admin.execute(f"LOCK TABLE {self.table} IN ACCESS EXCLUSIVE MODE")
            task = asyncio.create_task(cancellable.execute(alice, self.evidence, self.sql))
            try:
                self.assertEqual(await self.blocked_backend(), original["pid"])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertEqual(await self.idle_scope(), original)
        recovered = await executor.execute(self.bob, self.evidence, self.sql)
        self.assertEqual(recovered["rows"], [[2]])
        self.assertEqual(await self.idle_scope(), original)
