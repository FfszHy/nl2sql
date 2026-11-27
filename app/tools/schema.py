"""On-demand, authorized schema and knowledge disclosure."""

import asyncio
from collections.abc import Iterator, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db.pg_pool import canonical_table_name, fetch_dicts
from app.retrieval.embedder import TextEmbedder, vector_parameter
from app.retrieval.tokenizer import disjunctive_tsquery
from app.tools.discovery import Catalog, CatalogIdentity, _ROLES, _VISIBLE_ANCHORS, _VISIBLE_TABLES


_TABLE = text(f"""
WITH visible_tables AS ({_VISIBLE_TABLES})
SELECT vt.table_name, vt.schema_name, vt.relation_name, vt.domain_id, vt.summary, vt.grain,
       CASE WHEN exists (
           SELECT 1 FROM public.meta_columns c WHERE c.table_name = vt.table_name
             AND c.column_name = vt.time_partition_col AND c.security_level = 'PUBLIC'
       ) THEN vt.time_partition_col END AS time_partition_col,
       vt.estimated_rows,
       (SELECT count(*) FROM public.meta_columns c
        WHERE c.table_name = vt.table_name AND c.security_level <> 'FORBIDDEN') AS visible_column_count
FROM visible_tables vt
WHERE vt.table_name = :table_name
""")

_COLUMNS = text(f"""
WITH visible_tables AS ({_VISIBLE_TABLES}), inputs AS (
    SELECT CASE WHEN :tokens = '' THEN NULL ELSE to_tsquery('simple', :tokens) END AS query,
           CASE WHEN EXISTS (
               SELECT 1 FROM public.meta_catalog_revision
               WHERE singleton AND embedding_fingerprint = :embedding_fingerprint
           ) THEN CAST(CAST(:vector AS text) AS vector) END AS embedding
)
SELECT c.column_name, c.data_type,
       CASE WHEN c.security_level = 'PUBLIC' THEN c.column_comment ELSE '' END AS column_comment,
       CASE WHEN c.security_level = 'PUBLIC' THEN c.aliases ELSE '' END AS aliases,
       c.is_pk, c.is_fk, c.is_time_key, c.security_level, c.is_enum_like, c.ordinal,
       -- Score only currently public columns, even if old search indexes remain.
       coalesce(CASE WHEN c.security_level = 'PUBLIC' THEN ts_rank_cd(c.col_tsv, i.query) END, 0) AS lexical_score,
       CASE WHEN c.security_level = 'PUBLIC' THEN c.col_vec <=> i.embedding END AS semantic_distance
FROM public.meta_columns c
JOIN visible_tables vt USING (table_name)
CROSS JOIN inputs i
WHERE c.table_name = :table_name AND c.security_level <> 'FORBIDDEN'
ORDER BY c.ordinal
""")

_KNOWLEDGE = text(f"""
WITH visible_tables AS ({_VISIBLE_TABLES})
SELECT asset_id, asset_type, version, title, summary, content, anchor_tables, time_field,
       required_filters, source_policies, intent_aliases, intent_patterns, calculation
FROM public.meta_knowledge_assets
WHERE acl_roles && {_ROLES} AND asset_id = ANY(CAST(:ids AS text[]))
  AND ({_VISIBLE_ANCHORS})
ORDER BY asset_id
""")


def _requested_public_columns(columns: list[dict], keywords: Sequence[str]) -> Iterator[dict]:
    if not keywords:
        return
    by_name = {column["column_name"]: column for column in columns}
    by_folded_name = {}
    for name, column in by_name.items():
        folded = name.casefold()
        by_folded_name[folded] = None if folded in by_folded_name else column
    for keyword in keywords:
        candidate = by_name.get(keyword) or by_folded_name.get(keyword.casefold())
        if candidate and candidate["security_level"] == "PUBLIC":
            yield candidate


def select_columns(columns: list[dict], *, width: int = 40, column_keywords: Sequence[str] = ()) -> list[dict]:
    if len(columns) <= width:
        return columns
    structural = [c for c in columns if c["is_pk"] or c["is_fk"] or c["is_time_key"]]
    lexical = sorted(
        (c for c in columns if c["lexical_score"] > 0),
        key=lambda c: (-c["lexical_score"], c["ordinal"]),
    )
    semantic = sorted(
        (c for c in columns if c["semantic_distance"] is not None),
        key=lambda c: (c["semantic_distance"], c["ordinal"]),
    )[:15]
    chosen = {column["column_name"]: column for column in structural}
    for column in _requested_public_columns(columns, column_keywords):
        if len(chosen) >= 35:
            break
        chosen.setdefault(column["column_name"], column)
    # Reserve space for both recall lanes after the structural keys.
    lexical_reservation = max(0, 35 - len(chosen) - len(semantic))
    for column in [*lexical[:lexical_reservation], *semantic, *lexical]:
        if len(chosen) >= 35:
            break
        chosen.setdefault(column["column_name"], column)
    for column in columns:
        if len(chosen) >= 25:
            break
        chosen.setdefault(column["column_name"], column)
    return sorted(chosen.values(), key=lambda c: c["ordinal"])


class SchemaTools:
    def __init__(self, pool: AsyncEngine, embedder: TextEmbedder | None):
        self.pool = pool
        self.catalog = Catalog(pool, embedder)

    async def inspect_table_schema(
        self,
        identity: CatalogIdentity,
        table_name: str,
        sub_intent: str = "",
        column_keywords: Sequence[str] = (),
    ) -> dict:
        canonical = canonical_table_name(table_name)
        if len(sub_intent) > 2048 or len(column_keywords) > 40 or any(len(term) > 128 for term in column_keywords):
            raise ValueError("Column search exceeds the query budget")
        parameters = {"roles": list(identity.roles), "table_name": canonical}

        async with self.pool.connect() as connection:
            await connection.execution_options(isolation_level="REPEATABLE READ")
            table = await self._table(connection, parameters)
            if table is None or table["visible_column_count"] == 0:
                return {"status": "unavailable", "columns": []}
            if table["visible_column_count"] <= 40:
                return await self._schema(connection, parameters, table, "", None, "complete")

        keywords = " ".join(column_keywords) or sub_intent
        tokens, (embedding, mode) = await asyncio.gather(
            asyncio.to_thread(disjunctive_tsquery, keywords),
            self.catalog.query_embedding(sub_intent),
        )
        async with self.pool.connect() as connection:
            await connection.execution_options(isolation_level="REPEATABLE READ")
            table = await self._table(connection, parameters)
            if table is None or table["visible_column_count"] == 0:
                return {"status": "unavailable", "columns": []}
            return await self._schema(connection, parameters, table, tokens, embedding, mode, column_keywords)

    @staticmethod
    async def _table(connection: AsyncConnection, parameters: dict) -> dict | None:
        rows = await fetch_dicts(connection, _TABLE, parameters)
        return rows[0] if rows else None

    async def _schema(
        self,
        connection: AsyncConnection,
        parameters: dict,
        table: dict,
        tokens: str,
        embedding: list[float] | None,
        mode: str,
        column_keywords: Sequence[str] = (),
    ) -> dict:
        columns = await fetch_dicts(connection, _COLUMNS, {
            **parameters, "tokens": tokens, "vector": vector_parameter(embedding),
            "embedding_fingerprint": self.catalog.embedder.fingerprint if embedding is not None else None,
        })
        disclosed = []
        for column in select_columns(columns, column_keywords=column_keywords):
            disclosed.append({
                key: value for key, value in column.items()
                if key not in {"lexical_score", "semantic_distance", "ordinal"}
            })
        return {
            "status": "ok", **table, "columns": disclosed,
            "is_partial": len(disclosed) < len(columns),
            "retrieval_mode": "complete" if len(columns) <= 40 else mode,
        }

    async def read_knowledge_doc(self, identity: CatalogIdentity, asset_ids: Sequence[str]) -> dict:
        ids = list(dict.fromkeys(asset_ids))
        if not 1 <= len(ids) <= 8 or any(not identifier or len(identifier) > 256 for identifier in ids):
            raise ValueError("Provide 1–8 valid knowledge asset identifiers")
        async with self.pool.connect() as connection:
            assets = await fetch_dicts(connection, _KNOWLEDGE, {
                "roles": list(identity.roles), "ids": ids,
            })
        return {"assets": assets}
