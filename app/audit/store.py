import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.errors import AgentError
from app.core.state import Identity
from app.db.pg_pool import lock_catalog_revision


_QUERY_SLOT_NAMESPACE = 0x454441


def json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, float):
        return value if isfinite(value) else None
    if type(value) is int and abs(value) > 2**53 - 1:
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (UUID, timedelta)):
        return str(value)
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise AgentError("UNSUPPORTED_RESULT_TYPE", "查询结果包含无法安全展示的类型。", 422)


def json_text(value: Any) -> str:
    return json.dumps(json_value(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class ResultStore:
    def __init__(self, engine: AsyncEngine, key: str, ttl_seconds: int) -> None:
        self.engine = engine
        self.cipher = Fernet(key.encode())
        self.ttl_seconds = ttl_seconds

    async def remember(self, trace_id: str, identity: Identity, generation: int, result: dict[str, Any]) -> str:
        plaintext = json_text(result).encode()
        if len(plaintext) > 8 * 1024 * 1024:
            raise AgentError("RESULT_TOO_LARGE", "查询结果超过下载大小限制，请缩小查询范围。", 422)
        async with self.engine.begin() as conn:
            stored = await conn.execute(text("""
                INSERT INTO public.query_results (result_id, trace_id, user_id, scope_fingerprint, catalog_generation,
                                           ciphertext, expires_at)
                SELECT :result_id, :trace_id, :user_id, :scope, generation, :ciphertext,
                       clock_timestamp() + :ttl * interval '1 second'
                FROM public.meta_catalog_revision WHERE singleton AND generation = :generation
                ON CONFLICT (trace_id) DO UPDATE SET ciphertext = EXCLUDED.ciphertext,
                    expires_at = EXCLUDED.expires_at
                WHERE query_results.user_id = EXCLUDED.user_id
                  AND query_results.scope_fingerprint = EXCLUDED.scope_fingerprint
                  AND query_results.catalog_generation = EXCLUDED.catalog_generation
                RETURNING result_id
            """), {
                "result_id": uuid4(), "trace_id": UUID(trace_id), "user_id": identity.user_id,
                "scope": identity.scope_fingerprint, "ciphertext": self.cipher.encrypt(plaintext),
                "ttl": self.ttl_seconds, "generation": generation,
            })
            result_id = stored.scalar_one_or_none()
            if result_id is None:
                raise AgentError("RESULT_SCOPE_CHANGED", "查询权限已变化。", 409)
        return str(result_id)

    async def read(self, result_id: UUID, identity: Identity) -> dict[str, Any]:
        async with self.engine.connect() as conn:
            data = await conn.execute(text("""
                SELECT ciphertext FROM public.query_results
                WHERE result_id = :result_id AND user_id = :user_id AND scope_fingerprint = :scope
                  AND expires_at > clock_timestamp()
                  AND catalog_generation = (SELECT generation FROM public.meta_catalog_revision WHERE singleton)
            """), {"result_id": result_id, "user_id": identity.user_id, "scope": identity.scope_fingerprint})
            ciphertext = data.scalar_one_or_none()
        if ciphertext is None:
            raise AgentError("RESULT_NOT_FOUND", "结果不存在、已过期或不在当前访问范围内。", 404)
        try:
            return json.loads(self.cipher.decrypt(bytes(ciphertext)))
        except (InvalidToken, json.JSONDecodeError) as error:
            raise AgentError("RESULT_UNAVAILABLE", "查询结果暂时不可用。", 503) from error

    async def purge_expired(self) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM public.query_results WHERE expires_at <= clock_timestamp()"))


class AuditStore:
    def __init__(self, engine: AsyncEngine, *, max_concurrent_queries: int = 5) -> None:
        self.engine = engine
        self.max_concurrent_queries = max_concurrent_queries

    async def catalog_generation(self) -> int:
        async with self.engine.connect() as conn:
            value = await conn.scalar(text("SELECT generation FROM public.meta_catalog_revision WHERE singleton"))
        if value is None:
            raise AgentError("CATALOG_UNAVAILABLE", "业务目录尚不可用。", 503)
        return value

    @asynccontextmanager
    async def lock(self, trace_id: str) -> AsyncIterator[Callable[[], Awaitable[bool]]]:
        async with self.engine.begin() as conn:
            acquired = await conn.scalar(text("""
                SELECT pg_try_advisory_xact_lock(hashtextextended(CAST(:trace_id AS text), 2781))
            """), {"trace_id": trace_id})
            if not acquired:
                raise AgentError("QUERY_IN_PROGRESS", "该查询正在处理中。", 409)

            async def claim_slot() -> bool:
                # Use the two-integer lock space, separate from the trace's bigint key.
                for slot in range(self.max_concurrent_queries):
                    claimed = await conn.scalar(text("""
                        SELECT pg_catalog.pg_try_advisory_xact_lock(CAST(:namespace AS integer), CAST(:slot AS integer))
                    """), {"namespace": _QUERY_SLOT_NAMESPACE, "slot": slot})
                    if claimed:
                        return True
                return False

            yield claim_slot

    async def finish(
        self, trace_id: str, identity: Identity, question: str, payload: dict[str, Any],
        *, expected_generation: int | None = None,
    ) -> bool:
        async with self.engine.begin() as conn:
            if expected_generation is not None:
                await lock_catalog_revision(conn, shared=True)
            result = await conn.execute(text("""
                INSERT INTO public.audit_query_logs (trace_id, user_id, user_roles, rls_scope, user_query, audit_payload)
                SELECT :trace, :user_id, CAST(:roles AS text[]), CAST(:orgs AS jsonb),
                       :question, CAST(:payload AS jsonb)
                WHERE CAST(:generation AS bigint) IS NULL OR CAST(:generation AS bigint) = (
                    SELECT generation FROM public.meta_catalog_revision WHERE singleton
                )
                ON CONFLICT (trace_id) DO NOTHING
            """), {
                "trace": UUID(trace_id), "user_id": identity.user_id, "roles": list(identity.roles),
                "orgs": json_text({"allowed_org_ids": identity.allowed_org_ids}),
                "question": question, "payload": json_text(payload), "generation": expected_generation,
            })
        return result.rowcount == 1

    async def terminal_failure(self, trace_id: str, identity: Identity, generation: int) -> dict[str, Any] | None:
        payload = await self.terminal_record(trace_id, identity, generation)
        return payload if payload is not None and "terminal_failure" in payload else None

    async def terminal_record(self, trace_id: str, identity: Identity, generation: int) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            return await conn.scalar(text("""
                SELECT audit_payload FROM public.audit_query_logs
                WHERE trace_id = :trace AND user_id = :user_id
                  AND user_roles @> CAST(:roles AS text[]) AND user_roles <@ CAST(:roles AS text[])
                  AND (rls_scope->'allowed_org_ids') @> CAST(:orgs AS jsonb)
                  AND (rls_scope->'allowed_org_ids') <@ CAST(:orgs AS jsonb)
                  AND audit_payload->>'catalog_generation' = CAST(CAST(:generation AS bigint) AS text)
                  AND CAST(:generation AS bigint) = (
                      SELECT generation FROM public.meta_catalog_revision WHERE singleton
                  )
            """), {
                "trace": UUID(trace_id), "user_id": identity.user_id, "roles": list(identity.roles),
                "orgs": json_text(identity.allowed_org_ids), "generation": generation,
            })
