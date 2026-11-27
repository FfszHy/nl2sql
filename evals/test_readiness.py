import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import psycopg
from cryptography.fernet import Fernet
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from sqlalchemy.engine import make_url

from app.api.runtime import Runtime
from app.core.config import Settings
from app.main import create_app


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_liveness_stays_healthy_when_probe_fails(self):
        probe = AsyncMock()
        runtime = Runtime(None, None, None, None, 60, readiness_probe=probe)
        async with client_for(create_app(runtime)) as client:
            health = await client.get("/healthz")
            self.assertEqual((health.status_code, health.json()), (200, {"status": "ok"}))
            probe.assert_not_awaited()
            ready = await client.get("/readyz")
            self.assertEqual((ready.status_code, ready.json()), (200, {"status": "ready"}))
            self.assertEqual(ready.headers["Cache-Control"], "no-store")
            probe.assert_awaited_once()

            probe.side_effect = RuntimeError("private connection details")
            unavailable = await client.get("/readyz")
            self.assertEqual((unavailable.status_code, unavailable.json()), (503, {"status": "unavailable"}))
            self.assertEqual(unavailable.headers["Cache-Control"], "no-store")
            self.assertEqual((await client.get("/healthz")).status_code, 200)

    async def test_missing_probe_and_timeout_are_unavailable(self):
        cancelled = asyncio.Event()

        async def blocked_dependency():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        runtime = Runtime(None, None, None, None, 60, readiness_timeout_seconds=0.02)
        async with client_for(create_app(runtime)) as client:
            self.assertEqual((await client.get("/readyz")).status_code, 503)
            runtime.readiness_probe = blocked_dependency
            unavailable = await client.get("/readyz")
            self.assertEqual((unavailable.status_code, unavailable.json()), (503, {"status": "unavailable"}))
            self.assertTrue(cancelled.is_set())


_ADMIN_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class PostgresReadinessTest(unittest.IsolatedAsyncioTestCase):
    async def test_reachable_checkpoint_requires_schema_and_recovers_after_migration(self):
        admin = await psycopg.AsyncConnection.connect(_ADMIN_DSN, autocommit=True)
        self.addAsyncCleanup(admin.close)
        suffix = uuid4().hex[:12]
        executor_role = f"eda_ready_{suffix}"
        await admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS").format(sql.Identifier(executor_role)))
        self.addAsyncCleanup(admin.execute, sql.SQL("DROP ROLE {}").format(sql.Identifier(executor_role)))

        dsns = {}
        for purpose in ("metadata", "warehouse", "checkpoint"):
            name = f"eda_ready_{purpose}_{suffix}"
            identifier = sql.Identifier(name)
            await admin.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
            self.addAsyncCleanup(admin.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(identifier))
            dsns[purpose] = make_url(_ADMIN_DSN).set(database=name).render_as_string(hide_password=False)

        migrations = Path(__file__).resolve().parent.parent / "migrations"
        async with await psycopg.AsyncConnection.connect(dsns["metadata"]) as metadata:
            for path in sorted(migrations.glob("[0-9][0-9][0-9]_*.sql")):
                await metadata.execute(path.read_text())

        settings = Settings(
            _env_file=None, metadata_dsn=dsns["metadata"], checkpoint_dsn=dsns["checkpoint"],
            business_dsn=dsns["warehouse"], executor_role=executor_role, data_key=Fernet.generate_key().decode(),
            oidc_issuer="https://sso.example.test", oidc_jwks_url="https://sso.example.test/jwks",
            oidc_audience="analytics", chat_base_url="https://provider.example.test/v1", chat_model="fixture-model",
            chat_api_key="fixture-key",
        )
        app = create_app()
        with patch("app.main.Settings", return_value=settings), patch("app.core.model.ToolCallingModel.complete") as model:
            async with app.router.lifespan_context(app), client_for(app) as client:
                self.assertEqual((await client.get("/healthz")).status_code, 200)
                unavailable = await client.get("/readyz")
                self.assertEqual((unavailable.status_code, unavailable.json()), (503, {"status": "unavailable"}))
                async with AsyncPostgresSaver.from_conn_string(dsns["checkpoint"]) as checkpoint:
                    await checkpoint.setup()

                ready = await client.get("/readyz")
                self.assertEqual((ready.status_code, ready.json()), (200, {"status": "ready"}))
                async with await psycopg.AsyncConnection.connect(dsns["checkpoint"]) as checkpoint:
                    count = await (await checkpoint.execute("SELECT count(*) FROM checkpoints")).fetchone()
                self.assertEqual(count, (0,))
            model.assert_not_called()
