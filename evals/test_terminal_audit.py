import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
from sqlalchemy.engine import make_url

from app.api.runtime import Runtime
from app.audit.store import AuditStore
from app.core.errors import AgentError
from app.core.state import Identity
from app.db.pg_pool import create_metadata_engine
from app.main import create_app


OWNER = Identity(user_id="analyst", roles=["reader"], allowed_org_ids=["org-a"])
PRIVATE_ERROR = "synthetic private driver detail"


def events(response):
    frames = (frame.splitlines() for frame in response.text.split("\n\n"))
    return [(lines[0][7:], json.loads(lines[1][6:])) for lines in frames
            if lines and lines[0].startswith("event: ")]


class Audit:
    def __init__(self):
        self.generation = 3
        self.records = {}
        self.fail_write = False
        self.lock_busy = False
        self.locked_traces = set()
        self.claimed_traces = set()

    @asynccontextmanager
    async def lock(self, trace_id):
        if self.lock_busy or trace_id in self.locked_traces:
            raise AgentError("QUERY_IN_PROGRESS", "Already running.", 409)
        self.locked_traces.add(trace_id)

        async def claim_slot():
            if self.claimed_traces:
                return False
            self.claimed_traces.add(trace_id)
            return True

        try:
            yield claim_slot
        finally:
            self.claimed_traces.discard(trace_id)
            self.locked_traces.remove(trace_id)

    async def catalog_generation(self):
        return self.generation

    async def terminal_record(self, trace_id, identity, generation):
        if trace_id not in self.records or generation != self.generation:
            return None
        _, scope, payload = self.records[trace_id]
        if scope == identity.scope_fingerprint:
            return payload
        return None

    async def finish(self, trace_id, identity, question, payload, *, expected_generation=None):
        if self.fail_write:
            raise OSError(PRIVATE_ERROR)
        if trace_id in self.records or expected_generation not in (None, self.generation):
            return False
        self.records[trace_id] = (question, identity.scope_fingerprint, deepcopy(payload))
        return True


class Graph:
    def __init__(self, audit):
        self.audit = audit
        self.checkpoints = {}
        self.mode = "error"
        self.calls = 0
        self.waiting = asyncio.Event()

    async def aupdate_state(self, config, state, *, as_node):
        self.checkpoints[config["configurable"]["thread_id"]] = SimpleNamespace(values=state, next=("reason",))

    async def aget_state(self, config):
        return self.checkpoints.get(config["configurable"]["thread_id"], SimpleNamespace(values={}, next=()))

    async def astream(self, command, config, *, stream_mode, durability):
        self.calls += 1
        yield {"stage": "discovery"}
        snapshot = await self.aget_state(config)
        snapshot.values["repair_attempts"] = 1
        if self.mode == "wait":
            self.waiting.set()
            await asyncio.Future()
        if self.mode == "catalog_change":
            self.audit.generation += 1
        if self.mode == "result":
            snapshot.values["evidence"]["committed_contract"] = {
                "calculation_type": "sum", "grain": "all readings", "metric_ref": None, "join_path": [],
            }
            snapshot.values["execution"] = {
                "result_id": str(uuid4()), "row_count": 1, "sql": "SELECT 1", "is_truncated": False,
            }
            snapshot.next = ()
            return
        if self.mode != "finished":
            raise RuntimeError(PRIVATE_ERROR)
        snapshot.next = ()
        snapshot.values["terminal_error"] = {"code": "NO_VERIFIED_RESULT", "message": "No verified result."}


class Verifier:
    async def verify(self, token):
        if token == "owner":
            return OWNER
        return OWNER.model_copy(update={"allowed_org_ids": ("org-b",)})


class TerminalAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.audit = Audit()
        self.graph = Graph(self.audit)
        self.agent = Runtime(self.graph, None, self.audit, Verifier(), 20)
        self.app = create_app(self.agent)

    def client(self, app=None):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app or self.app),
                                 base_url="http://testserver", headers={"Authorization": "Bearer owner"})

    async def test_admitted_timeout_audit_and_replay_share_one_terminal_disposition(self):
        self.graph.mode = "wait"
        self.agent.timeout = 0.05
        async with self.client() as client:
            response = await client.post("/api/query", json={"question": "How many readings are available?"})
            trace = response.headers["x-trace-id"]
            framed = events(response)
            error = next(body for kind, body in framed if kind == "error")
            self.assertEqual(error["code"], "QUERY_TIMEOUT")
            self.assertEqual([kind for kind, _ in framed][-3:], ["error", "audit_summary", "done"])
            payload = self.audit.records[trace][2]
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["execution"]["repair_attempts"], 1)
            self.assertEqual(payload["terminal_failure"], {key: error[key] for key in ("code", "message")})

        restarted = create_app(Runtime(self.graph, None, self.audit, Verifier(), 20))
        async with self.client(restarted) as client:
            path = f"/api/query/{trace}"
            status = await client.get(path)
            self.assertEqual(status.json(), {
                "trace_id": trace, "status": "failed", "error": payload["terminal_failure"],
            })
            replay = await client.post(path + "/continue")
            self.assertEqual(events(replay), framed[-3:])
            self.assertEqual((await client.post(path + "/resume", json={"answers": {"month": ["one"]}})).status_code, 409)
            other = {"Authorization": "Bearer other"}
            self.assertEqual((await client.get(path, headers=other)).status_code, 404)
            self.assertEqual((await client.post(path + "/continue", headers=other)).status_code, 404)
        self.assertEqual(self.graph.calls, 1)
        self.assertEqual(len(self.audit.records), 1)

    async def test_unexpected_failure_redacts_driver_details_and_is_immutable(self):
        async with self.client() as client:
            response = await client.post("/api/query", json={"question": "How many readings are available?"})
            trace = response.headers["x-trace-id"]
            self.assertEqual(dict(events(response))["error"]["code"], "QUERY_UNAVAILABLE")
            self.assertNotIn(PRIVATE_ERROR, response.text)
            audit = self.audit.records[trace][2]
            self.assertNotIn(PRIVATE_ERROR, json.dumps(audit))
            self.assertFalse(await self.audit.finish(trace, OWNER, "replacement", {"status": "completed"}))
            self.assertEqual(self.audit.records[trace][2], audit)

    async def test_failed_audit_write_leaves_checkpoint_recoverable(self):
        self.audit.fail_write = True
        async with self.client() as client:
            first = await client.post("/api/query", json={"question": "How many readings are available?"})
            path = f"/api/query/{first.headers['x-trace-id']}"
            error = dict(events(first))["error"]
            self.assertEqual(error["code"], "QUERY_UNAVAILABLE")
            self.assertTrue(error["recoverable"])
            self.assertNotIn("done", dict(events(first)))
            self.assertNotIn(PRIVATE_ERROR, first.text)
            self.assertFalse(self.audit.records)
            self.assertEqual((await client.get(path)).json()["status"], "running")
            self.audit.fail_write = False
            self.graph.mode = "finished"
            resumed = await client.post(path + "/continue")
            self.assertEqual(dict(events(resumed))["error"]["code"], "NO_VERIFIED_RESULT")
            self.assertIn("audit_summary", dict(events(resumed)))
        self.assertEqual(self.graph.calls, 2)
        self.assertEqual(len(self.audit.records), 1)

    async def test_completed_query_releases_admission_before_terminal_sse_delivery(self):
        self.graph.mode = "result"
        self.agent.slots = asyncio.Semaphore(1)
        blocked, release = asyncio.Event(), asyncio.Event()

        async def slow_client(scope, receive, send):
            async def stalled_send(message):
                if message.get("body", b"").startswith(b"event: data_ready\n"):
                    blocked.set()
                    await release.wait()
                await send(message)

            await self.app(scope, receive, stalled_send)

        async with self.client(slow_client) as slow, self.client() as fast:
            first = asyncio.create_task(slow.post("/api/query", json={"question": "Show the first total."}))
            try:
                await asyncio.wait_for(blocked.wait(), timeout=2)
                [trace] = self.audit.records
                self.assertEqual(self.audit.records[trace][2]["status"], "completed")
                self.assertFalse(first.done())
                self.assertNotIn(trace, self.audit.locked_traces)
                self.assertNotIn(trace, self.audit.claimed_traces)
                self.assertFalse(self.agent.slots.locked())

                second = await asyncio.wait_for(fast.post("/api/query", json={"question": "Show the next total."}), timeout=2)
                self.assertIn("data_ready", dict(events(second)))
                self.assertEqual(self.audit.records[second.headers["x-trace-id"]][2]["status"], "completed")
                replay = await asyncio.wait_for(fast.post(f"/api/query/{trace}/continue"), timeout=2)
                self.assertFalse(first.done())
            finally:
                release.set()
                original = await asyncio.wait_for(first, timeout=2)

        self.assertEqual(original.headers["x-trace-id"], trace)
        frames = events(original)
        self.assertEqual([kind for kind, _ in frames], [
            "stage_progress", "stage_progress", "data_ready", "narrative_delta", "audit_summary", "done",
        ])
        self.assertEqual(frames[2:], events(replay))
        self.assertEqual(self.graph.calls, 2)
        self.assertEqual(len(self.audit.records), 2)

    async def test_cancellation_keeps_checkpoint_and_does_not_write_terminal_audit(self):
        self.graph.mode = "wait"
        trace = uuid4()
        await self.agent.create_state(trace, OWNER, "How many readings are available?")

        async def read_stream():
            async for _ in self.agent.stream(trace, OWNER, None):
                pass

        task = asyncio.create_task(read_stream())
        await asyncio.wait_for(self.graph.waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.audit.records)
        async with self.client() as client:
            self.assertEqual((await client.get(f"/api/query/{trace}")).json()["status"], "running")

    async def test_auth_lock_and_catalog_preconditions_do_not_write_terminal_audit(self):
        async with self.client() as client:
            denied = await client.post("/api/query", json={"question": "How many readings are available?"},
                                       headers={"Authorization": ""})
            self.assertEqual(denied.status_code, 401)
            self.audit.lock_busy = True
            busy = await client.post("/api/query", json={"question": "How many readings are available?"})
            self.assertEqual(dict(events(busy))["error"]["code"], "QUERY_IN_PROGRESS")
            self.assertFalse(self.audit.records)
            self.assertEqual(self.graph.calls, 0)

            self.audit.lock_busy = False
            self.graph.mode = "catalog_change"
            changed = await client.post("/api/query", json={"question": "How many readings are available?"})
            self.assertEqual(dict(events(changed))["error"]["code"], "CATALOG_CHANGED")
            self.assertEqual((await client.get(f"/api/query/{changed.headers['x-trace-id']}")).status_code, 409)
        self.assertFalse(self.audit.records)


@unittest.skipUnless(os.getenv("TEST_EDA_POSTGRES_DSN"), "requires the dedicated PostgreSQL test cluster")
class PostgresTerminalAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = os.environ["TEST_EDA_POSTGRES_DSN"]
        admin = await asyncpg.connect(dsn)
        self.addAsyncCleanup(admin.close)
        namespace = f"eda_terminal_{uuid4().hex}"
        await admin.execute(f'CREATE DATABASE "{namespace}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{namespace}" WITH (FORCE)')
        test_dsn = make_url(dsn).set(database=namespace).render_as_string(hide_password=False)
        self.db = await asyncpg.connect(test_dsn)
        self.addAsyncCleanup(self.db.close)
        await self.db.execute("""
            CREATE TABLE public.meta_catalog_revision (singleton boolean PRIMARY KEY, generation bigint NOT NULL);
            INSERT INTO public.meta_catalog_revision (singleton, generation) VALUES (true, 1);
        """)
        migration = Path(__file__).resolve().parents[1] / "migrations" / "002_runtime.sql"
        await self.db.execute(migration.read_text(encoding="utf-8"))
        self.engine = create_metadata_engine(test_dsn)
        self.addAsyncCleanup(self.engine.dispose)

    async def test_persisted_terminal_disposition_is_immutable_and_scoped_after_runtime_restart(self):
        audit = AuditStore(self.engine)
        graph = Graph(audit)
        runtime = Runtime(graph, None, audit, Verifier(), 5)
        headers = {"Authorization": "Bearer owner"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)),
                                     base_url="http://testserver", headers=headers) as client:
            first = await client.post("/api/query", json={"question": "How many readings are available?"})
        trace = first.headers["x-trace-id"]
        terminal = events(first)[-3:]
        self.assertEqual([kind for kind, _ in terminal], ["error", "audit_summary", "done"])
        self.assertEqual(terminal[0][1]["code"], "QUERY_UNAVAILABLE")
        stored = await audit.terminal_failure(trace, OWNER, 1)
        self.assertEqual(stored["terminal_failure"]["code"], "QUERY_UNAVAILABLE")
        altered = OWNER.model_copy(update={"allowed_org_ids": ("org-b",)})
        self.assertIsNone(await audit.terminal_failure(trace, altered, 1))
        self.assertFalse(await audit.finish(trace, OWNER, "replacement", {"status": "completed"}, expected_generation=1))

        restarted = create_app(Runtime(graph, None, AuditStore(self.engine), Verifier(), 5))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://testserver",
                                     headers=headers) as client:
            path = f"/api/query/{trace}"
            self.assertEqual((await client.get(path)).json()["status"], "failed")
            self.assertEqual(events(await client.post(path + "/continue")), terminal)
            self.assertEqual((await client.post(path + "/continue", headers={"Authorization": "Bearer other"})).status_code, 404)
        self.assertEqual(graph.calls, 1)
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM public.audit_query_logs"), 1)
        with self.assertRaisesRegex(asyncpg.RaiseError, "append-only"):
            await self.db.execute("UPDATE public.audit_query_logs SET audit_payload = '{}'::jsonb")
        self.assertEqual(await audit.terminal_failure(trace, OWNER, 1), stored)
