"""Verify PostgreSQL metadata and access for tables declared in a catalog."""

from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.errors import AgentError
from app.core.state import Identity
from app.db.onboarding import _inspect_business
from app.db.pg_pool import canonical_table_name, fetch_dicts, qualified_table_name, split_qualified_table_name
from app.tools.pg_executor import PostgresExecutor


_DECLARED_RELATIONS = text("""
    SELECT namespace.nspname AS schema_name, relation.relname AS relation_name
    FROM pg_catalog.pg_class AS relation
    JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
    JOIN ROWS FROM (
        pg_catalog.unnest(CAST(:schemas AS text[])), pg_catalog.unnest(CAST(:relations AS text[]))
    ) AS requested(schema_name, relation_name)
        ON (namespace.nspname, relation.relname) = (requested.schema_name, requested.relation_name)
    WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
      AND namespace.nspname <> 'information_schema'
      AND (
        relation.relkind IN ('r', 'p')
        OR (relation.relkind = 'v' AND 'security_invoker=true' = ANY(relation.reloptions))
      )
""")
_ROLE_ACCESS = """
    SELECT pg_catalog.has_schema_privilege($1::text, 'USAGE')
       AND pg_catalog.has_table_privilege($2::text, 'SELECT')
"""


@dataclass(frozen=True)
class CatalogInventory:
    tables: dict[str, dict]
    columns: dict[str, list[dict]]
    relations: list[dict]

    def for_model(self) -> dict:
        """Expose only physical facts for the selected tables and their connecting keys."""
        foreign_keys: dict[tuple[str, str, str], dict] = {}
        for row in sorted(self.relations, key=lambda item: item["position"]):
            source = qualified_table_name(row["src_schema"], row["src_name"])
            target = qualified_table_name(row["dst_schema"], row["dst_name"])
            if source not in self.tables or target not in self.tables:
                continue
            key = source, target, row["conname"]
            record = foreign_keys.setdefault(key, {
                "src_table": source, "dst_table": target,
                "column_pairs": [], "target_unique": bool(row.get("target_unique")),
            })
            record["column_pairs"].append([row["src_col"], row["dst_col"]])

        field_names = ("column_name", "data_type", "not_null", "is_pk", "is_fk")
        return {
            "tables": [
                {
                    "table_name": name,
                    "columns": [
                        {key: column[key] for key in field_names} for column in self.columns.get(name, [])
                    ],
                }
                for name in self.tables
            ],
            "foreign_keys": list(foreign_keys.values()),
        }


async def _supported_relations(engine: AsyncEngine, names: list[str]) -> set[str]:
    schemas, relations = zip(*(split_qualified_table_name(name) for name in names))
    async with engine.begin() as connection:
        await connection.execute(text("SET TRANSACTION READ ONLY"))
        rows = await fetch_dicts(connection, _DECLARED_RELATIONS, {"schemas": list(schemas), "relations": list(relations)})
    return {qualified_table_name(row["schema_name"], row["relation_name"]) for row in rows}


@asynccontextmanager
async def _execution_transaction(settings: Settings):
    async with asyncpg.create_pool(
        dsn=settings.business_dsn.get_secret_value(), min_size=1, max_size=1,
        timeout=10, command_timeout=20, statement_cache_size=0,
    ) as pool:
        executor = PostgresExecutor(pool, settings.executor_role)
        identity = Identity(user_id="catalog-onboarding", roles=(), allowed_org_ids=())
        async with executor.read_transaction(identity) as connection:
            yield executor, connection


async def read_inventory(engine: AsyncEngine, tables: list[str]) -> CatalogInventory:
    names = list(dict.fromkeys(canonical_table_name(name) for name in tables))
    if not names:
        raise ValueError("请在目录中声明至少一张业务表。")
    supported = await _supported_relations(engine, names)
    unsupported = [name for name in names if name not in supported]
    if unsupported:
        raise ValueError(f"未找到可接入的 PostgreSQL 表或安全调用者视图：{', '.join(unsupported)}")
    physical_tables, physical_columns, physical_relations = await _inspect_business(engine, names)
    missing = [name for name in names if name not in physical_tables]
    if missing:
        raise ValueError(f"读取结构时表已变更，请核对目录：{', '.join(missing)}")
    return CatalogInventory(physical_tables, physical_columns, physical_relations)


async def check_execution_access(settings: Settings, names: list[str]) -> None:
    """Attest selected relations with the runtime role, without fetching business rows."""
    targets = {
        canonical_table_name(name): split_qualified_table_name(name) for name in names
    }
    async with _execution_transaction(settings) as (executor, connection):
        for name, target in targets.items():
            schema, _ = target
            if not await connection.fetchval(_ROLE_ACCESS, schema, name):
                raise AgentError(
                    "DATA_ACCESS_DENIED",
                    "执行角色需要目标 schema 的 USAGE 和业务表的 SELECT。",
                    403,
                    details={"relation": name},
                )
            try:
                await executor.verify_relations(connection, [target])
            except AgentError as error:
                error.details.setdefault("relation", name)
                raise
