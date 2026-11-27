from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.types import Command
from pydantic import Field
from starlette.types import Send

from app.api.auth import require_identity
from app.api.runtime import Runtime, open_runtime, terminal_error_notice
from app.core.config import Settings
from app.core.errors import AgentError
from app.core.state import Identity, StrictModel
from app.tools.contract import ResumeInput


class QueryInput(StrictModel):
    question: str = Field(min_length=1, max_length=3000)


Principal = Annotated[Identity, Depends(require_identity)]
_HEARTBEAT_SECONDS = 10


async def with_heartbeats(events: AsyncIterator[str]) -> AsyncIterator[str]:
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1)

    async def produce() -> None:
        try:
            async for event in events:
                await queue.put(event)
        finally:
            await events.aclose()

    producer = asyncio.create_task(produce())
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait((pending, producer), timeout=_HEARTBEAT_SECONDS,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                yield ": keepalive\n\n"
                continue
            # The producer may finish before the getter wakes for its last frame.
            if pending in done or not queue.empty():
                event = await pending
                pending = None
                yield event
                continue
            if not producer.cancelled():
                producer.result()
            return
    finally:
        producer.cancel()
        cancelled_tasks = [producer]
        if pending is not None:
            pending.cancel()
            cancelled_tasks.append(pending)
        # Starlette's disconnect scope keeps cancelling awaits until cleanup is shielded.
        with CancelScope(shield=True):
            await asyncio.gather(*cancelled_tasks, return_exceptions=True)


class QueryStreamingResponse(StreamingResponse):
    def __init__(self, events: AsyncIterator[str]) -> None:
        self.events = with_heartbeats(events)
        super().__init__(self.events, media_type="text/event-stream", headers={
            "Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no",
        })

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            # A disconnect can occur during send, while the body iterator is paused at yield.
            with CancelScope(shield=True):
                await self.events.aclose()


def create_app(runtime: Runtime | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if runtime is not None:
            app.state.agent = runtime
            yield
            return
        async with open_runtime(Settings()) as agent:
            app.state.agent = agent
            yield

    app = FastAPI(title="Enterprise Data Agent", version="0.1.0", lifespan=lifespan)
    if runtime is not None:
        app.state.agent = runtime

    @app.exception_handler(AgentError)
    async def agent_error(request: Request, error: AgentError) -> JSONResponse:
        headers = {"Cache-Control": "no-store"}
        if error.status_code == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse({"code": error.code, "message": error.message}, error.status_code, headers=headers)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readiness(request: Request) -> JSONResponse:
        agent: Runtime | None = getattr(request.app.state, "agent", None)
        ready = agent is not None and await agent.is_ready()
        return JSONResponse({"status": "ready" if ready else "unavailable"}, 200 if ready else 503,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/config")
    async def auth_config(request: Request) -> JSONResponse:
        return JSONResponse(request.app.state.agent.verifier.browser_config(), headers={"Cache-Control": "no-store"})

    @app.post("/api/query")
    async def start_query(body: QueryInput, identity: Principal, request: Request) -> StreamingResponse:
        trace = uuid4()
        agent: Runtime = request.app.state.agent
        await agent.create_state(trace, identity, body.question)
        response = QueryStreamingResponse(agent.stream(trace, identity, None))
        response.headers["X-Trace-ID"] = str(trace)
        return response

    @app.get("/api/query/{trace_id}")
    async def query_status(trace_id: UUID, identity: Principal, request: Request) -> JSONResponse:
        agent: Runtime = request.app.state.agent
        snapshot = await agent.authorized_snapshot(trace_id, identity)
        state = snapshot.values
        record = await agent.terminal_record(trace_id, identity, state)
        if record is not None and "terminal_failure" in record:
            body = {"status": "failed", "error": record["terminal_failure"]}
        elif snapshot.next:
            waiting = state.get("pending_questions")
            body = {"status": "clarification" if waiting else "running", "questions": waiting or []}
        elif state.get("execution"):
            if record is not None and record.get("status") == "completed":
                body = {"status": "completed", "result_id": state["execution"]["result_id"]}
            else:
                body = {"status": "running", "questions": []}
        else:
            body = {"status": "failed", "error": terminal_error_notice(state)}
        return JSONResponse({"trace_id": str(trace_id), **body}, headers={"Cache-Control": "no-store"})

    @app.post("/api/query/{trace_id}/resume")
    async def resume_query(trace_id: UUID, body: ResumeInput, identity: Principal, request: Request) -> StreamingResponse:
        agent: Runtime = request.app.state.agent
        await agent.ensure_resume(trace_id, identity, body.answers)
        return QueryStreamingResponse(agent.stream(trace_id, identity, Command(resume=body.answers)))

    @app.post("/api/query/{trace_id}/continue")
    async def continue_query(trace_id: UUID, identity: Principal, request: Request) -> StreamingResponse:
        agent: Runtime = request.app.state.agent
        await agent.authorized_snapshot(trace_id, identity)
        return QueryStreamingResponse(agent.stream(trace_id, identity, None))

    @app.get("/api/results/{result_id}")
    async def query_result(result_id: UUID, identity: Principal, request: Request) -> JSONResponse:
        result = await request.app.state.agent.results.read(result_id, identity)
        return JSONResponse(result, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    web_dist = Path(__file__).resolve().parent.parent / "web" / "dist"
    if (web_dist / "index.html").is_file():
        @app.get("/", include_in_schema=False)
        async def frontend(request: Request) -> FileResponse:
            config = request.app.state.agent.verifier.browser_config()
            token_origin = urlsplit(config.get("token_endpoint") or "")
            connection_sources = "'self'"
            if token_origin.hostname:
                connection_sources += f" {token_origin.scheme}://{token_origin.netloc}"
            return FileResponse(web_dist / "index.html", headers={
                "Cache-Control": "no-cache", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                f"form-action 'self'; connect-src {connection_sources}",
            })

        app.mount("/assets", StaticFiles(directory=web_dist / "assets"), name="frontend-assets")
    return app
