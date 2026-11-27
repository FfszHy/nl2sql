from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from cryptography.fernet import Fernet
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import START
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import text

from app.api.auth import OIDCVerifier
from app.audit.store import AuditStore, ResultStore, json_text
from app.core.config import DEFAULT_READINESS_TIMEOUT_SECONDS, Settings
from app.core.errors import AgentError
from app.core.graph import AnalyticsGraph, error_record
from app.core.model import ChatAttempt, ToolCallingModel
from app.core.state import Identity, QueryState, ToolValidation, initial_evidence
from app.tools.contract import verify_clarification


LOGGER = logging.getLogger(__name__)
_READINESS_IDENTITY = Identity(user_id="readiness", roles=(), allowed_org_ids=())
STAGES = {
    "start": ("已开始分析问题。", "Analyzing your question."),
    "discovery": ("正在定位业务域与问数资产。", "Locating relevant data assets."),
    "relationships": ("正在核对业务关联与桥表。", "Checking relationships and bridge tables."),
    "schema": ("正在核对字段与指标定义。", "Checking fields and metric definitions."),
    "probing": ("正在核实取值与数据格式。", "Checking values and data formats."),
    "clarification": ("正在准备业务口径选项。", "Preparing clarification options."),
    "contract": ("正在校验业务语义契约。", "Validating the business contract."),
    "execution": ("正在进行 PostgreSQL 预检与执行。", "Preflighting and running the PostgreSQL query."),
    "diagnostics": ("正在逐项核对空结果的过滤条件。", "Checking which filters produced the empty result."),
}


class CheckpointCipher:
    def __init__(self, key: str) -> None:
        self.fernet = Fernet(key.encode())

    def encrypt(self, data: bytes) -> tuple[str, bytes]:
        return "fernet", self.fernet.encrypt(data)

    def decrypt(self, ciphername: str, data: bytes) -> bytes:
        if ciphername != "fernet":
            raise ValueError("unknown checkpoint cipher")
        return self.fernet.decrypt(data)


def checkpoint_serializer(key: str) -> EncryptedSerializer:
    return EncryptedSerializer(CheckpointCipher(key), JsonPlusSerializer(allowed_msgpack_modules=None))


def query_config(trace_id: UUID | str) -> dict:
    return {"configurable": {"thread_id": str(trace_id)}, "recursion_limit": 64}


def language(state: QueryState) -> int:
    return 0 if any("\u3400" <= char <= "\u9fff" for char in state["request"]["question"]) else 1


def terminal_error_notice(state: QueryState) -> dict | None:
    error = state.get("terminal_error")
    if error and error.get("code") == "COST_EXCEEDED":
        message = ("The query exceeded the database execution limits. Shorten the date range or add a more specific "
                   "filter, then submit the query again." if language(state)
                   else "查询超过数据库执行限制。请缩短查询时间范围，或添加更具体的筛选条件后重新提交。")
        return {**error, "message": message}
    return error


def sse_event(event: str, trace_id: str, payload: dict | None = None) -> str:
    return f"event: {event}\ndata: {json_text({'trace_id': trace_id, **(payload or {})})}\n\n"


def unavailable_query(*, english: bool = False) -> AgentError:
    return AgentError("QUERY_UNAVAILABLE", "The query is temporarily unavailable." if english
                      else "本次查询暂时无法完成。", 503)


def validate_resume(snapshot: Any, answers: dict[str, list[str]], failure: dict | None) -> None:
    questions = snapshot.values.get("pending_questions")
    if failure is not None or not questions or "clarify" not in snapshot.next:
        raise AgentError("QUERY_NOT_WAITING", "该查询目前没有待回答的澄清问题。", 409)
    verify_clarification(questions, answers)


def failure_events(trace: str, payload: dict) -> tuple[str, str, str]:
    return (
        sse_event("error", trace, payload["terminal_failure"]),
        sse_event("audit_summary", trace, {**payload, "sql": None}),
        sse_event("done", trace),
    )


def audit_payload(state: QueryState) -> dict:
    evidence = state["evidence"]
    contract = evidence["committed_contract"]
    execution = state.get("execution") or {}
    failed_probes = state.get("diagnostics_failed_count", 0)
    return {
        "status": "completed" if execution else "failed",
        "metric_info": contract["metric_ref"] if contract else None,
        "knowledge_refs": [{key: doc[key] for key in ("asset_id", "version", "title")} for doc in evidence["knowledge_refs"]],
        "join_path": contract["join_path"] if contract else [],
        "probed_values": evidence["probed_values"],
        "clarifications": evidence["clarifications"],
        "relationship_intents": evidence.get("relationship_intents", {}),
        "semantic_contract": contract,
        "execution": {
            "sql_hash": execution.get("sql_hash"),
            "explain_total_cost": execution.get("explain_total_cost"),
            "returned_rows": execution.get("row_count"),
            "repair_attempts": state.get("repair_attempts", 0),
            "empty_diagnostics": state.get("diagnostics", []),
            **({"business_timezone": execution["business_timezone"]} if "business_timezone" in execution else {}),
            **({"empty_diagnostics_incomplete": True} if state.get("diagnostics_incomplete") else {}),
            **({"empty_diagnostics_failed_count": failed_probes} if failed_probes else {}),
        },
        "error_code": (state.get("terminal_error") or {}).get("code"),
        "catalog_generation": state["catalog_generation"],
    }


def final_narrative(state: QueryState) -> Iterator[str]:
    execution = state["execution"]
    evidence = state["evidence"]
    contract = evidence["committed_contract"]
    rows = execution["row_count"]
    english = language(state)
    if english:
        count = "The original query returned no rows." if not rows else f"The query returned {rows} {'row' if rows == 1 else 'rows'}."
        if execution["is_truncated"]:
            count += f" Only the first {rows:,} rows are shown."
        yield f"{count} Reporting grain is {contract['grain']}."
    else:
        count = "原有口径下查询返回 0 行。" if not rows else f"查询返回 {rows} 行。"
        if execution["is_truncated"]:
            count += f"结果仅展示前 {rows:,} 行。"
        yield f"{count}统计粒度为{contract['grain']}。"

    if metric := contract.get("metric_ref"):
        title = next((doc.get("title") for doc in evidence["knowledge_refs"]
                      if (doc["asset_id"], doc["version"]) == (metric["asset_id"], metric["version"])), None)
        label = title or metric["asset_id"]
        version = metric["version"]
        yield f"The query uses {label} (version {version})." if english else f"本次使用{label}（版本 {version}）。"
    if dimensions := contract.get("group_by"):
        columns = (", " if english else "、").join(item["output_column"] for item in dimensions)
        yield f"The result groups by {columns}." if english else f"结果按{columns}分组。"
    if anchor := contract.get("time_anchor"):
        field = f"{anchor['table_name']}.{anchor['column_name']}"
        start, end = anchor.get("start_date"), anchor.get("end_date_exclusive")
        if english:
            window = f" from {start} (inclusive)" if start else ""
            if end:
                window += f" to {end} (exclusive)" if start else f" before {end}"
            yield f"The business date uses {field}{window}."
        else:
            window = f"，起始日为 {start}（含）" if start else ""
            if end:
                window += f"，截止日为 {end}（不含）"
            yield f"业务日期按 {field} 统计{window}。"
    if snapshot := contract.get("snapshot_date"):
        yield f"The report snapshot uses {snapshot}." if english else f"报告使用 {snapshot} 的快照。"
    if contract["calculation_type"] == "ratio":
        yield ("The result includes the numerator and denominator. A zero denominator has no eligible sample."
               if english else "结果包含分子和分母，分母为零时标记为无有效样本。")

    diagnostics = state.get("diagnostics", [])
    matches = [item["removed_condition"] for item in diagnostics if item["matched"] and item.get("removed_condition")]
    if matches:
        if english:
            yield "The diagnostics found rows when they removed each of these filters individually (" + ", ".join(matches) + ")."
        else:
            yield "单独放宽下列任一条件时可找到数据（" + "、".join(matches) + "）。"
    elif diagnostics:
        yield ("Relaxing each tested filter individually still returned no rows."
               if english else "逐项放宽已测试的条件后仍无结果。")
    if failed_probes := state.get("diagnostics_failed_count"):
        if english:
            label = "probe" if failed_probes == 1 else "probes"
            yield f"The diagnostics could not complete {failed_probes} {label}."
        else:
            yield f"有 {failed_probes} 项空结果诊断未完成。"
    elif state.get("diagnostics_incomplete"):
        yield "The diagnostic stage ended early." if english else "空结果诊断提前结束。"


@dataclass
class Runtime:
    graph: Any
    results: ResultStore
    audit: AuditStore
    verifier: OIDCVerifier
    timeout: int
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(5))
    readiness_probe: Callable[[], Awaitable[None]] | None = None
    readiness_timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS

    async def is_ready(self) -> bool:
        if self.readiness_probe is None:
            return False
        try:
            async with asyncio.timeout(self.readiness_timeout_seconds):
                await self.readiness_probe()
        except Exception:
            return False
        return True

    async def create_state(self, trace_id: UUID, identity: Identity, question: str) -> QueryState:
        state: QueryState = {
            "trace_id": str(trace_id), "principal": identity.model_dump(mode="json"),
            "scope_fingerprint": identity.scope_fingerprint, "request": {"question": question},
            "catalog_generation": await self.audit.catalog_generation(),
            "as_of": datetime.now(ZoneInfo(identity.timezone)).isoformat(timespec="seconds"), "evidence": initial_evidence(),
            "trajectory": [], "steps": 0, "repair_attempts": 0,
        }
        await self.graph.aupdate_state(query_config(trace_id), state, as_node=START)
        return state

    async def authorized_snapshot(self, trace_id: UUID | str, identity: Identity) -> Any:
        try:
            snapshot = await self.graph.aget_state(query_config(trace_id))
            state = snapshot.values
            if (not state or not state.get("principal") or state["principal"]["user_id"] != identity.user_id
                    or state.get("scope_fingerprint") != identity.scope_fingerprint):
                raise AgentError("QUERY_NOT_FOUND", "查询不存在或不在当前访问范围内。", 404)
            if state["catalog_generation"] != await self.audit.catalog_generation():
                raise AnalyticsGraph.catalog_changed()
        except AgentError:
            raise
        except Exception as error:
            LOGGER.error("Could not read checkpoint %s: %s", trace_id, type(error).__name__)
            raise unavailable_query() from error
        return snapshot

    async def terminal_record(self, trace_id: UUID | str, identity: Identity, state: QueryState) -> dict | None:
        try:
            return await self.audit.terminal_record(str(trace_id), identity, state["catalog_generation"])
        except Exception as error:
            LOGGER.error("Could not read audit disposition %s: %s", trace_id, type(error).__name__)
            raise unavailable_query() from error

    async def terminal_failure(self, trace_id: UUID | str, identity: Identity, state: QueryState) -> dict | None:
        record = await self.terminal_record(trace_id, identity, state)
        return record if record is not None and "terminal_failure" in record else None

    async def ensure_resume(self, trace_id: UUID | str, identity: Identity, answers: dict[str, list[str]]) -> None:
        snapshot = await self.authorized_snapshot(trace_id, identity)
        failure = await self.terminal_failure(trace_id, identity, snapshot.values)
        validate_resume(snapshot, answers, failure)

    async def stream(self, trace_id: UUID, identity: Identity, command: Command | None) -> AsyncIterator[str]:
        trace = str(trace_id)
        try:
            frames = None
            async with self.slots, self.audit.lock(trace) as claim_slot:
                snapshot = await self.authorized_snapshot(trace, identity)
                state = snapshot.values
                failure = await self.terminal_failure(trace, identity, state)
                if command is not None:
                    validate_resume(snapshot, command.resume, failure)
                elif failure is not None:
                    frames = failure_events(trace, failure)
                elif not snapshot.next:
                    frames = [event async for event in self.final_events(trace, identity, state)]
                elif state.get("pending_questions"):
                    frames = (sse_event("clarification_required", trace, {"questions": state["pending_questions"]}),)
                if frames is None:
                    if not await claim_slot():
                        message = ("All query slots are in use. Reconnect to retry." if language(state)
                                   else "当前查询名额已满，请稍后重连。")
                        raise AgentError("QUERY_CAPACITY_EXCEEDED", message, 503)
                    yield sse_event("stage_progress", trace, {"stage": "start", "message": STAGES["start"][language(state)]})
                    try:
                        graph_events = self.graph.astream(command, query_config(trace), stream_mode="custom", durability="sync")
                        async with asyncio.timeout(self.timeout), aclosing(graph_events):
                            async for progress in graph_events:
                                stage = progress["stage"]
                                yield sse_event("stage_progress", trace, {"stage": stage, "message": STAGES[stage][language(state)]})
                            snapshot = await self.graph.aget_state(query_config(trace))
                    except Exception as error:
                        if isinstance(error, AgentError) and error.code == "CATALOG_CHANGED":
                            raise
                        frames = [event async for event in self.fail_admitted_query(trace, identity, error)]
                    else:
                        state = snapshot.values
                        if snapshot.next and state.get("pending_questions"):
                            frames = (sse_event("clarification_required", trace, {"questions": state["pending_questions"]}),)
                        else:
                            frames = [event async for event in self.final_events(trace, identity, state)]
            # Delivery may block on the client after the checkpoint/audit is durable.
            for event in frames:
                yield event
        except AgentError as error:
            record = error_record(error)
            if error.status_code >= 500 or error.code == "QUERY_IN_PROGRESS":
                record["recoverable"] = True
            yield sse_event("error", trace, record)
        except Exception as error:
            LOGGER.error("Query %s failed with %s", trace, type(error).__name__)
            yield sse_event("error", trace, {**error_record(unavailable_query()), "recoverable": True})

    async def fail_admitted_query(self, trace: str, identity: Identity, cause: Exception) -> AsyncIterator[str]:
        # The caller holds the trace lock. Re-read the last durable evidence before
        # deciding whether the failure interrupted a query or only its final delivery.
        snapshot = await self.authorized_snapshot(trace, identity)
        state = snapshot.values
        if not snapshot.next:
            async for event in self.final_events(trace, identity, state):
                yield event
            return
        if snapshot.next == ("diagnose",) and state.get("execution") and state["execution"]["row_count"] == 0:
            LOGGER.warning("Diagnostic stage ended early for query %s: %s", trace, type(cause).__name__)
            await self.graph.aupdate_state(query_config(trace), {"diagnostics_incomplete": True}, as_node="diagnose")
            completed = await self.authorized_snapshot(trace, identity)
            async for event in self.final_events(trace, identity, completed.values):
                yield event
            return

        if isinstance(cause, TimeoutError):
            failure = AgentError("QUERY_TIMEOUT", "The query reached its time limit." if language(state)
                                 else "查询已达到本次运行时限。")
        else:
            LOGGER.error("Query %s failed after admission with %s", trace, type(cause).__name__)
            failure = unavailable_query(english=bool(language(state)))

        payload = audit_payload(state)
        payload.update(status="failed", error_code=failure.code, terminal_failure=error_record(failure))
        async with asyncio.timeout(self.timeout):
            stored = await self.audit.finish(trace, identity, state["request"]["question"], payload,
                                             expected_generation=state["catalog_generation"])
        if not stored:
            if state["catalog_generation"] != await self.audit.catalog_generation():
                raise AnalyticsGraph.catalog_changed()
            persisted = await self.terminal_failure(trace, identity, state)
            if persisted is None:
                raise unavailable_query()
            payload = persisted
        for event in failure_events(trace, payload):
            yield event

    async def final_events(self, trace: str, identity: Identity, state: QueryState) -> AsyncIterator[str]:
        payload = audit_payload(state)
        generation = state["catalog_generation"]
        async with asyncio.timeout(self.timeout):
            stored = await self.audit.finish(trace, identity, state["request"]["question"], payload,
                                             expected_generation=generation)
        if not stored and generation != await self.audit.catalog_generation():
            payload.update(status="failed", error_code="CATALOG_CHANGED")
            await self.audit.finish(trace, identity, state["request"]["question"], payload)
            yield sse_event("error", trace, error_record(AnalyticsGraph.catalog_changed()))
            yield sse_event("done", trace)
            return
        execution = state.get("execution")
        if execution:
            contract = state["evidence"]["committed_contract"]
            result_event = {"result_id": execution["result_id"], "locale": identity.locale,
                            "is_truncated": execution["is_truncated"], "chart_spec": execution.get("chart_spec")}
            if measure := execution.get("summary_measure_column"):
                result_event["summary_measure_column"] = measure
            if contract["calculation_type"] == "ratio":
                result_event.update(numerator_column=contract["numerator"]["output_column"],
                                    denominator_column=contract["denominator"]["output_column"],
                                    ratio_column=contract["ratio_column"])
            yield sse_event("data_ready", trace, result_event)
            for index, part in enumerate(final_narrative(state)):
                yield sse_event("narrative_delta", trace, {"delta": "\n" + part if index else part})
        elif error := terminal_error_notice(state):
            yield sse_event("error", trace, error)
        yield sse_event("audit_summary", trace, {**payload, "sql": execution["sql"] if execution else None})
        yield sse_event("done", trace)


async def expire_results(store: ResultStore) -> None:
    while True:
        try:
            await store.purge_expired()
        except Exception as error:
            LOGGER.warning("Result eviction failed with %s", type(error).__name__)
        await asyncio.sleep(60)


@asynccontextmanager
async def open_runtime(
    settings: Settings, *, on_chat_attempt: Callable[[ChatAttempt], None] | None = None,
    on_tool_validation: Callable[[ToolValidation], None] | None = None,
) -> AsyncIterator[Runtime]:
    from app.db.pg_pool import create_metadata_engine
    from app.retrieval.embedder import TextEmbedder
    from app.tools.discovery import Catalog
    from app.tools.pg_executor import PostgresExecutor
    from app.tools.probing import ProbeTools
    from app.tools.schema import SchemaTools

    async with AsyncExitStack() as stack:
        metadata = create_metadata_engine(settings.metadata_dsn.get_secret_value())
        stack.push_async_callback(metadata.dispose)
        business = await stack.enter_async_context(asyncpg.create_pool(
            dsn=settings.business_dsn.get_secret_value(), min_size=1, max_size=15,
            command_timeout=20, statement_cache_size=0,
        ))
        checkpoint_pool = AsyncConnectionPool(
            settings.checkpoint_dsn.get_secret_value(),
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None},
            min_size=1, max_size=10, open=False,
        )
        await checkpoint_pool.open(wait=True)
        stack.push_async_callback(checkpoint_pool.close)
        data_key = settings.data_key.get_secret_value()
        checkpointer = AsyncPostgresSaver(checkpoint_pool, serde=checkpoint_serializer(data_key))
        client = await stack.enter_async_context(httpx.AsyncClient(
            timeout=httpx.Timeout(35.0, connect=5.0, read=settings.chat_read_timeout_seconds),
        ))
        embedder = None
        if settings.has_embeddings:
            embedder = TextEmbedder(
                settings.embedding_api_key.get_secret_value(), settings.embedding_base_url, settings.embedding_model,
                client=client, batch_size=settings.embedding_batch_size,
                request_dimensions=settings.embedding_request_dimensions,
            )
        executor = PostgresExecutor(
            business, settings.executor_role, cost_limit=settings.pg_cost_limit,
            large_relation_rows=settings.pg_large_relation_rows, nested_loop_rows=settings.pg_nested_loop_rows,
        )
        audit = AuditStore(metadata, max_concurrent_queries=settings.max_concurrent_queries)
        await audit.catalog_generation()
        results = ResultStore(metadata, data_key, settings.result_ttl_seconds)
        model = ToolCallingModel(
            client, settings.chat_base_url, settings.chat_api_key.get_secret_value(), settings.chat_model,
            max_tokens=settings.chat_max_tokens, temperature=settings.chat_temperature,
            thinking=settings.chat_thinking, reasoning_effort=settings.chat_reasoning_effort,
            on_attempt=on_chat_attempt,
        )
        graph = AnalyticsGraph(model, Catalog(metadata, embedder), SchemaTools(metadata, embedder),
                               ProbeTools(executor, metadata), executor, results, audit.catalog_generation,
                               strict_model_results=settings.strict_model_results,
                               on_tool_validation=on_tool_validation).compile(checkpointer)

        async def check_metadata() -> None:
            async with metadata.begin() as connection:
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                generation = await connection.scalar(text("SELECT generation FROM public.meta_catalog_revision WHERE singleton"))
                if generation is None:
                    raise RuntimeError("Catalog revision is unavailable")
                await connection.execute(text("SELECT asset_id FROM public.v_searchable_assets LIMIT 0"))
                await connection.execute(text("SELECT ciphertext FROM public.query_results LIMIT 0"))
                await connection.execute(text("SELECT audit_payload FROM public.audit_query_logs LIMIT 0"))

        async def check_business() -> None:
            async with executor.read_transaction(_READINESS_IDENTITY):
                pass

        async def check_checkpoints() -> None:
            async with checkpoint_pool.connection() as connection, connection.transaction():
                await connection.execute("SET TRANSACTION READ ONLY")
                # Exercise the runtime's table and column privileges without reading any checkpoints.
                await connection.execute(checkpointer.SELECT_SQL + " WHERE FALSE")

        async def check_readiness() -> None:
            async with asyncio.TaskGroup() as checks:
                checks.create_task(check_metadata())
                checks.create_task(check_business())
                checks.create_task(check_checkpoints())

        evictor = asyncio.create_task(expire_results(results))
        try:
            yield Runtime(graph, results, audit, OIDCVerifier(settings), settings.max_query_seconds,
                          asyncio.Semaphore(settings.max_concurrent_queries), readiness_probe=check_readiness,
                          readiness_timeout_seconds=settings.readiness_timeout_seconds)
        finally:
            evictor.cancel()
            await asyncio.gather(evictor, return_exceptions=True)
