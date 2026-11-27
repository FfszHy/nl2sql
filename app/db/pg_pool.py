"""PostgreSQL metadata connections and canonical catalog identifiers."""

import re

import asyncpg
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine


def create_metadata_engine(dsn: str) -> AsyncEngine:
    url = make_url(dsn)
    if url.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        raise ValueError("The metadata DSN must use PostgreSQL with asyncpg")
    postgres_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)

    async def connect():
        return await asyncpg.connect(postgres_dsn)

    return create_async_engine("postgresql+asyncpg://", async_creator=connect, pool_pre_ping=True)


CATALOG_PUBLICATION_LOCK = 0x454443


async def lock_catalog_revision(connection: AsyncConnection, *, shared: bool) -> None:
    # The generation read must get a fresh snapshot after the lock is granted.
    await connection.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    operation = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await connection.execute(text(f"SELECT pg_catalog.{operation}(:namespace, 0)"),
                             {"namespace": CATALOG_PUBLICATION_LOCK})


_UNQUOTED = re.compile(r"[a-z_][a-z0-9_$]*\Z")
_QUALIFIED = re.compile(
    r'([a-z_][a-z0-9_$]*|"(?:[^"]|"")+")\.([a-z_][a-z0-9_$]*|"(?:[^"]|"")+")\Z'
)


def qualified_table_name(schema: str, table: str) -> str:
    def component(identifier: str) -> str:
        if not identifier or "\x00" in identifier:
            raise ValueError("Invalid PostgreSQL identifier")
        if _UNQUOTED.fullmatch(identifier):
            return identifier
        return '"' + identifier.replace('"', '""') + '"'

    return f"{component(schema)}.{component(table)}"


def split_qualified_table_name(table_name: str) -> tuple[str, str]:
    match = _QUALIFIED.fullmatch(table_name)
    if match is None:
        raise ValueError("Use the schema-qualified table identifier from the catalog")

    def raw(part: str) -> str:
        return part[1:-1].replace('""', '"') if part.startswith('"') else part

    return raw(match[1]), raw(match[2])


def canonical_table_name(table_name: str) -> str:
    return qualified_table_name(*split_qualified_table_name(table_name))


async def fetch_dicts(connection, statement, parameters=None) -> list[dict]:
    result = await connection.execute(statement, parameters or {})
    return [dict(row) for row in result.mappings()]
