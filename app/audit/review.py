from datetime import datetime

import psycopg
from psycopg.rows import dict_row


REVIEW_STATUSES = ("completed", "failed", "unknown")
MAX_SAMPLE_SIZE = 200


async def sample_audit(dsn: str, since: datetime, until: datetime, *, limit: int, status: str | None = None) -> list[dict]:
    if since.utcoffset() is None or until.utcoffset() is None or since >= until:
        raise ValueError("Use an increasing interval with timezone-aware timestamps.")
    if not 1 <= limit <= MAX_SAMPLE_SIZE or (status is not None and status not in REVIEW_STATUSES):
        raise ValueError("Use a valid audit status and sample size.")

    async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=5, row_factory=dict_row) as conn:
        await conn.execute("SET TRANSACTION READ ONLY")
        await conn.execute("SET LOCAL statement_timeout = '5000ms'")
        await conn.execute("SET LOCAL TIME ZONE 'UTC'")
        cursor = await conn.execute("""
            SELECT trace_id, created_at, status, catalog_generation, error_code, sql_hash,
                   explain_total_cost, returned_rows, repair_attempts, has_contract,
                   knowledge_ref_count, clarification_count, diagnostic_count
            FROM public.v_query_audit_review
            WHERE created_at >= %s AND created_at < %s AND (%s::text IS NULL OR status = %s)
            ORDER BY created_at DESC, trace_id DESC
            LIMIT %s
        """, (since, until, status, status, limit))
        return await cursor.fetchall()
