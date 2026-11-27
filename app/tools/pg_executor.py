"""PostgreSQL read-only execution in a short-lived identity-bound transaction."""

import asyncio
import json
import math
from contextlib import asynccontextmanager

from asyncpg import InvalidParameterValueError

from app.core.errors import AgentError
from app.middleware.ast_checker import check_query, check_view_definition, diagnostic_candidates
from app.middleware.pii_masker import encode_value


_RELATION_SECURITY = """
    WITH RECURSIVE requested AS (
        SELECT cls.oid
        FROM pg_catalog.pg_class AS cls
        JOIN pg_catalog.pg_namespace AS ns ON ns.oid = cls.relnamespace
        JOIN ROWS FROM (pg_catalog.unnest($1::text[]), pg_catalog.unnest($2::text[]))
            AS inputs(schema_name, relation_name)
          ON (ns.nspname, cls.relname) = (inputs.schema_name, inputs.relation_name)
    ), sources(oid) AS (
        SELECT oid FROM requested
        UNION
        SELECT dependency.refobjid
        FROM sources
        JOIN pg_catalog.pg_class AS view ON view.oid = sources.oid AND view.relkind = 'v'
        JOIN pg_catalog.pg_rewrite AS rewrite ON rewrite.ev_class = view.oid
        JOIN pg_catalog.pg_depend AS dependency ON dependency.objid = rewrite.oid
        WHERE dependency.classid = 'pg_catalog.pg_rewrite'::regclass
          AND dependency.refclassid = 'pg_catalog.pg_class'::regclass
          AND dependency.refobjid <> view.oid
    )
    SELECT cls.oid, ns.nspname AS schema_name, cls.relname AS relation_name,
           cls.relkind, cls.relrowsecurity AS rls_configured,
           pg_catalog.row_security_active(cls.oid) AS rls_active,
           coalesce(cls.reloptions, ARRAY[]::text[]) AS options,
           cls.relowner = (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user) AS is_owner,
           CASE WHEN cls.reltuples < 0 THEN NULL ELSE cls.reltuples END AS estimated_rows,
           cls.relkind = 'v' AND EXISTS (
               SELECT 1
               FROM pg_catalog.pg_rewrite AS rewrite
               JOIN pg_catalog.pg_depend AS dependency ON dependency.objid = rewrite.oid
                 AND dependency.classid = 'pg_catalog.pg_rewrite'::regclass
               LEFT JOIN pg_catalog.pg_attribute AS attribute
                 ON dependency.refclassid = 'pg_catalog.pg_class'::regclass
                AND (attribute.attrelid, attribute.attnum) = (dependency.refobjid, dependency.refobjsubid)
               LEFT JOIN pg_catalog.pg_type AS column_type ON column_type.oid = attribute.atttypid
               WHERE rewrite.ev_class = cls.oid AND rewrite.rulename = '_RETURN'
                 AND (
                     dependency.refclassid <> 'pg_catalog.pg_class'::regclass
                     OR (dependency.refobjsubid > 0 AND column_type.typnamespace
                         IS DISTINCT FROM 'pg_catalog'::regnamespace::oid)
                 )
           ) AS has_opaque_view_dependencies
    FROM sources
    JOIN pg_catalog.pg_class AS cls ON cls.oid = sources.oid
    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = cls.relnamespace
"""

# First attest dependencies. Deparsing can invoke a constant's type output function.
_VIEW_DEFINITIONS = """
    SELECT pg_catalog.pg_get_viewdef(view_oid) AS definition
    FROM pg_catalog.unnest($1::oid[]) AS views(view_oid)
"""

_ROLE_CAN_ENFORCE_RLS = """
    SELECT NOT rolsuper AND NOT rolbypassrls
    FROM pg_catalog.pg_roles
    WHERE rolname = current_user
"""

_SESSION_CONTEXT = """
    SELECT pg_catalog.set_config('statement_timeout', $1, true),
           pg_catalog.set_config('lock_timeout', $2, true),
           pg_catalog.set_config('app.current_user_id', $3, true),
           pg_catalog.set_config('app.allowed_org_ids', $4, true),
           pg_catalog.set_config('TimeZone', $5, true),
           pg_catalog.set_config('row_security', 'on', true),
           pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true)
"""


def quote_identifier(value):
    if not isinstance(value, str) or not value or "\0" in value or len(value.encode()) > 63:
        raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Invalid PostgreSQL identifier.", 422)
    return '"' + value.replace('"', '""') + '"'


def _encode_org_scope(identity):
    return json.dumps(sorted(set(identity.allowed_org_ids)), ensure_ascii=False, separators=(",", ":"))


def business_timezone(identity):
    return getattr(identity, "timezone", "UTC")


class PostgresExecutor:
    def __init__(
        self, pool, executor_role, *, cost_limit=500_000, large_relation_rows=1_000_000,
        nested_loop_rows=10_000_000, max_rows=1000, statement_timeout_ms=15_000,
        lock_timeout_ms=2000, require_rls=True, shared_tables=(), max_result_bytes=8_000_000,
    ):
        self.pool = pool
        self.role = quote_identifier(executor_role)
        self.cost_limit = cost_limit
        self.large_relation_rows = large_relation_rows
        self.nested_loop_rows = nested_loop_rows
        self.max_rows = min(max(1, max_rows), 1000)
        self.statement_timeout = f"{statement_timeout_ms}ms"
        self.lock_timeout = f"{lock_timeout_ms}ms"
        self.require_rls = require_rls
        self.shared_tables = frozenset(shared_tables)
        self.max_result_bytes = max_result_bytes

    @asynccontextmanager
    async def read_transaction(self, identity):
        try:
            async with self.pool.acquire() as connection:
                async with connection.transaction(readonly=True):
                    # Set the timeout before switching role so the role check is also bounded.
                    try:
                        await connection.execute(_SESSION_CONTEXT, self.statement_timeout, self.lock_timeout,
                                                 identity.user_id, _encode_org_scope(identity), business_timezone(identity))
                    except InvalidParameterValueError:
                        raise AgentError(
                            "TIMEZONE_UNAVAILABLE", "The reporting time zone is unavailable in the business database.", 503,
                        ) from None
                    await connection.execute(f"SET LOCAL ROLE {self.role}")
                    if not await connection.fetchval(_ROLE_CAN_ENFORCE_RLS):
                        raise AgentError("RLS_UNAVAILABLE", "The business role does not enforce row security.", 503)
                    yield connection
        except AgentError:
            raise
        except (TimeoutError, OSError):
            raise AgentError("DATABASE_UNAVAILABLE", "The business database could not complete the query.", 503) from None
        except Exception as error:
            sqlstate = getattr(error, "sqlstate", None)
            if sqlstate in {"57014", "55P03"}:
                raise AgentError("COST_EXCEEDED", "The database time or lock limit was exceeded.", 422) from None
            if sqlstate in {"42501", "44000"}:
                raise AgentError("DATA_ACCESS_DENIED", "The database role cannot access the requested data.", 403) from None
            if sqlstate and (sqlstate.startswith(("22", "42")) or sqlstate == "42883"):
                raise AgentError("SYNTAX_OR_TYPE_ERROR", "PostgreSQL rejected the query syntax or types.", 422,
                                 details={"sqlstate": sqlstate}) from None
            if sqlstate:
                raise AgentError("DATABASE_UNAVAILABLE", "The business database could not complete the query.", 503) from None
            raise

    async def verify_relations(self, connection, tables):
        names = ", ".join(f"{quote_identifier(schema)}.{quote_identifier(table)}" for schema, table in tables)
        # Hold the same lock the SELECT needs while checking current RLS metadata and executing.
        await connection.execute(f"LOCK TABLE {names} IN ACCESS SHARE MODE")
        rows = await connection.fetch(_RELATION_SECURITY, [schema for schema, _ in tables],
                                      [table for _, table in tables])
        relations = {(row["schema_name"], row["relation_name"]): row for row in rows}
        if not set(tables) <= relations.keys():
            raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "A disclosed relation is no longer available.", 422)
        views = []
        for key, relation in relations.items():
            kind = relation["relkind"]
            if isinstance(kind, bytes):
                kind = kind.decode("ascii")
            if key[0].startswith("pg_") or key[0] == "information_schema":
                raise AgentError("RLS_UNAVAILABLE", "System relations cannot be exposed as business sources.", 503)
            if kind == "v" and "security_invoker=true" in relation["options"] and not relation["is_owner"]:
                # PostgreSQL omits dependencies for pinned built-ins. The AST still checks those.
                if relation["has_opaque_view_dependencies"]:
                    raise AgentError("RLS_UNAVAILABLE", "The business view has unsupported dependencies.", 503)
                views.append(relation["oid"])
                continue
            if kind not in {"r", "p"}:
                raise AgentError("RLS_UNAVAILABLE", "This business source does not enforce row security.", 503)
            if relation["is_owner"] or (
                relation["rls_configured"] and not relation["rls_active"]
            ) or (
                self.require_rls and not relation["rls_active"] and key not in self.shared_tables
            ):
                raise AgentError("RLS_UNAVAILABLE", "The requested relation lacks effective row security.", 503)
        if views:
            definitions = await connection.fetch(_VIEW_DEFINITIONS, views)
            for row in definitions:
                try:
                    check_view_definition(row["definition"])
                except AgentError:
                    raise AgentError("RLS_UNAVAILABLE", "The business view has an unsupported definition.", 503) from None
        return relations

    async def preflight(self, connection, sql, relations, *, bounded_probe=False):
        raw = await connection.fetchval("EXPLAIN (FORMAT JSON, VERBOSE TRUE) " + sql)
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            root = data[0]["Plan"]
            total_cost = float(root["Total Cost"])
        except (ValueError, TypeError, IndexError, KeyError):
            raise AgentError("DATABASE_UNAVAILABLE", "PostgreSQL did not return an execution plan.", 503) from None
        if not math.isfinite(total_cost) or total_cost < 0:
            raise AgentError("DATABASE_UNAVAILABLE", "PostgreSQL did not return a valid plan cost.", 503)
        if total_cost > self.cost_limit:
            self._reject_cost(root.get("Node Type"), total_cost)
        remaining = [root]
        while remaining:
            node = remaining.pop()
            children = node.get("Plans", [])
            remaining.extend(children)
            node_type = node.get("Node Type")
            if node_type == "Seq Scan" and not bounded_probe:
                key = node.get("Schema"), node.get("Relation Name")
                source = relations.get(key)
                estimated = max(
                    node.get("Plan Rows", 0), (source["estimated_rows"] or 0) if source else 0
                )
                if not node.get("Filter") and estimated > self.large_relation_rows:
                    self._reject_cost(node_type, total_cost)
            if node_type == "Nested Loop" and (
                node.get("Plan Rows", 0) >= self.nested_loop_rows or (
                    len(children) == 2 and math.prod(child.get("Plan Rows", 0) for child in children)
                    >= self.nested_loop_rows
                )
            ):
                self._reject_cost(node_type, total_cost)
        return total_cost

    def _reject_cost(self, node, cost):
        raise AgentError(
            "COST_EXCEEDED", "The query plan exceeds the configured execution limits.", 422,
            details={"node_type": node, "total_cost": cost},
        )

    async def execute(self, identity, evidence, sql, intent="main"):
        checked = check_query(sql, evidence, intent)
        cap = 1 if intent == "diagnostic" else self.max_rows + 1
        bounded_sql = f'SELECT * FROM ({checked.sql}) AS "_agent_result" LIMIT {cap}'
        async with self.read_transaction(identity) as connection:
            relations = await self.verify_relations(connection, checked.tables)
            cost = await self.preflight(connection, checked.sql, relations)
            if intent == "diagnostic":
                matched = await connection.fetchrow(bounded_sql) is not None
                return {
                    "matched": matched, "removed_condition": checked.removed_condition,
                    "explain_total_cost": cost, "sql": checked.sql,
                }
            prepared = await connection.prepare(bounded_sql, name="")
            attributes = prepared.get_attributes()
            columns = [attribute.name for attribute in attributes]
            column_types = [attribute.type.name for attribute in attributes]
            if columns != list(checked.columns):
                raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "PostgreSQL returned unexpected output fields.", 422)
            rows = []
            size = 0
            truncated = False
            async for record in prepared.cursor(prefetch=32):
                if len(rows) == self.max_rows:
                    truncated = True
                    break
                row = [encode_value(value) for value in record]
                size += len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
                if size > self.max_result_bytes:
                    raise AgentError("RESULT_TOO_LARGE", "The result exceeds the configured size limit.", 422)
                rows.append(row)
        return {
            "columns": columns,
            "column_types": column_types,
            "rows": rows,
            "row_count": len(rows),
            "is_truncated": truncated,
            "explain_total_cost": cost,
            "sql": checked.sql,
            "business_timezone": business_timezone(identity),
        }

    async def diagnose(self, identity, evidence) -> tuple[list[dict], int]:
        async def check(candidate):
            try:
                return await self.execute(identity, evidence, candidate, "diagnostic")
            except AgentError:
                return None

        candidates = diagnostic_candidates(evidence)
        async with asyncio.TaskGroup() as probes:
            pending = [probes.create_task(check(candidate)) for candidate in candidates]
        completed = [result for task in pending if (result := task.result()) is not None]
        return completed, len(candidates) - len(completed)
