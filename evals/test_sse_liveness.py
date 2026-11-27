import asyncio
import unittest
from contextlib import aclosing
from unittest.mock import patch

from starlette.requests import ClientDisconnect

from app.main import QueryStreamingResponse, with_heartbeats


class StreamLivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_asgi_send_failure_closes_source_before_disconnect_returns(self):
        entered, closed = asyncio.Event(), asyncio.Event()

        async def source():
            try:
                yield "data: first\n\n"
                entered.set()
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                closed.set()

        async def send(message):
            if message["type"] == "http.response.body":
                await entered.wait()
                raise OSError("simulated client disconnection")

        async def receive():
            return {"type": "http.disconnect"}

        response = QueryStreamingResponse(source())
        try:
            async with asyncio.timeout(1):
                with self.assertRaises(ClientDisconnect):
                    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
                self.assertTrue(closed.is_set())
        finally:
            await response.events.aclose()

    async def test_producer_cancellation_closes_response_after_buffered_frames(self):
        cancelled = asyncio.Event()

        async def source():
            yield "first"
            yield "last"
            cancelled.set()
            raise asyncio.CancelledError()

        async with aclosing(with_heartbeats(source())) as stream, asyncio.timeout(1):
            self.assertEqual(await anext(stream), "first")
            await cancelled.wait()
            self.assertEqual(await anext(stream), "last")
            with self.assertRaises(StopAsyncIteration):
                await anext(stream)

    async def test_producer_error_is_propagated_after_queued_frame(self):
        async def source():
            yield "first"
            raise ValueError("source stopped")

        async with aclosing(with_heartbeats(source())) as stream, asyncio.timeout(1):
            self.assertEqual(await anext(stream), "first")
            with self.assertRaisesRegex(ValueError, "source stopped"):
                await anext(stream)

    async def test_heartbeat_preserves_an_open_source(self):
        release = asyncio.Event()

        async def source():
            await release.wait()
            yield "data"

        with patch("app.main._HEARTBEAT_SECONDS", 0.01):
            async with aclosing(with_heartbeats(source())) as stream, asyncio.timeout(1):
                self.assertEqual(await anext(stream), ": keepalive\n\n")
                release.set()
                self.assertEqual(await anext(stream), "data")
                with self.assertRaises(StopAsyncIteration):
                    await anext(stream)

    async def test_consumer_cancellation_closes_and_cancels_source(self):
        entered, closed = asyncio.Event(), asyncio.Event()

        async def source():
            try:
                entered.set()
                await asyncio.Future()
                yield "unreachable"
            finally:
                closed.set()

        stream = with_heartbeats(source())
        consume = asyncio.create_task(anext(stream))
        async with asyncio.timeout(1):
            await entered.wait()
            consume.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await consume
            self.assertTrue(closed.is_set())
