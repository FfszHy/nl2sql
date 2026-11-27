"""Provision disposable PostgreSQL resources for local golden evaluations."""

import ipaddress
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urlsplit
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


_INVALID_DSN = (
    "EDA_EVAL_PG_ADMIN_DSN must be a PostgreSQL URL with a user, database, and explicit local endpoint."
)


@dataclass(frozen=True)
class SyntheticDatabase:
    dsn: str = field(repr=False)
    role: str


def _local_connection_uri(admin_dsn: str) -> str:
    if any(os.getenv(key) for key in ("PGHOSTADDR", "PGSERVICE")):
        raise ValueError("Unset PGHOSTADDR and PGSERVICE before running the local golden evaluation.")
    try:
        parts = urlsplit(admin_dsn)
        if parts.scheme not in {"postgresql", "postgres"} or "#" in admin_dsn or any(
            ord(char) < 33 or ord(char) == 127 for char in admin_dsn
        ):
            raise ValueError
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        keys = {key for key, _ in query}
        if keys - {"host", "port"} or len(keys) != len(query) or (
            "host" in keys and parts.netloc.rpartition("@")[2]
        ):
            raise ValueError
        params = conninfo_to_dict(admin_dsn)
        host, user, database = (params[key] for key in ("host", "user", "dbname"))
        port_value = params.get("port", "5432")
        if not port_value.isascii() or not port_value.isdecimal() or not 1 <= int(port_value) <= 65535:
            raise ValueError
        port = int(port_value)
        if not user or not database or any(ord(char) < 32 or ord(char) == 127 for char in host):
            raise ValueError
        if host.startswith("/") and "," not in host:
            endpoint = f"?host={quote(host, safe='')}&port={port}"
            authority = ""
        else:
            address = ipaddress.ip_address("127.0.0.1" if host.lower() == "localhost" else host)
            if not address.is_loopback or getattr(address, "scope_id", None) is not None:
                raise ValueError
            authority = str(address) if address.version == 4 else f"[{address}]"
            authority = f"{authority}:{port}"
            endpoint = ""
        credentials = quote(user, safe="")
        if params.get("password"):
            credentials += ":" + quote(params["password"], safe="")
        return f"postgresql://{credentials}@{authority}/{quote(database, safe='')}{endpoint}"
    except (KeyError, ValueError, psycopg.Error):
        raise ValueError(_INVALID_DSN) from None


@asynccontextmanager
async def synthetic_database(admin_dsn: str):
    """Yield a fresh database URI and limited executor role on one local cluster."""
    controller_dsn = _local_connection_uri(admin_dsn)
    suffix = uuid4().hex
    database = f"eda_eval_{suffix}"
    role = f"eda_eval_reader_{suffix}"
    database_id = sql.Identifier(database)
    role_id = sql.Identifier(role)
    try:
        connection = await psycopg.AsyncConnection.connect(controller_dsn, autocommit=True)
    except psycopg.Error:
        raise RuntimeError("Could not connect to the local PostgreSQL administrator database.") from None
    async with connection, AsyncExitStack() as cleanup:
        await connection.execute(sql.SQL(
            "CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
        ).format(role_id))
        cleanup.push_async_callback(connection.execute, sql.SQL("DROP ROLE {}").format(role_id))
        await connection.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(role_id))
        await connection.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(database_id))
        cleanup.push_async_callback(connection.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database_id))
        await connection.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(database_id))

        dsn = urlsplit(controller_dsn)._replace(path=f"/{database}").geturl()
        yield SyntheticDatabase(dsn, role)
