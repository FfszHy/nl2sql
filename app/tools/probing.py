"""Use scoped dictionary entries, safe statistics, or bounded live probes."""

import hashlib
import json

from sqlalchemy import text

from app.core.errors import AgentError
from app.middleware.ast_checker import qualified_parts
from app.middleware.pii_masker import OBSERVATION_BYTE_LIMIT, mask_pii, observation_value, observed_scalars
from app.tools.pg_executor import business_timezone, quote_identifier


_VALUE_LIMIT = 30
_SAMPLE_LIMIT = 10_000

_ENUM_QUERY = """
    SELECT enum_values
    FROM public.meta_enum_dict
    WHERE table_name = :table_name AND column_name = :column_name
      AND scope_key IN ('', :scope_key)
    ORDER BY (scope_key = :scope_key) DESC
    LIMIT 1
"""

_STATS = f"""
    SELECT sample.value
    FROM pg_catalog.pg_stats AS stats
    CROSS JOIN LATERAL pg_catalog.unnest((stats.most_common_vals::text)::text[]) AS sample(value)
    WHERE stats.schemaname = $1 AND stats.tablename = $2 AND stats.attname = $3
      AND NOT stats.inherited AND pg_catalog.octet_length(sample.value) <= {OBSERVATION_BYTE_LIMIT}
    LIMIT 30
"""


def scope_key(identity):
    payload = json.dumps([identity.user_id, sorted(set(identity.allowed_org_ids)), business_timezone(identity)],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _label(evidence, table, column):
    label = evidence.get("unlocked_columns", {}).get(table, {}).get(column)
    if label not in {"PUBLIC", "PII"}:
        raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Inspect the requested field before probing it.", 422)
    return label


def _quoted_table(parts):
    return ".".join(map(quote_identifier, parts))


class ProbeTools:
    def __init__(self, business_executor, catalog_pool):
        self.business = business_executor
        self.catalog_pool = catalog_pool

    async def probe_column_values(self, identity, evidence, table_name, column_name):
        label = _label(evidence, table_name, column_name)
        if label == "PII":
            return {"source": "classification", "values": [], "value_format": "PII; only a masked preview is available."}
        raw_table = qualified_parts(table_name)
        async with self.catalog_pool.connect() as connection:
            params = {"table_name": table_name, "column_name": column_name, "scope_key": scope_key(identity)}
            result = await connection.execute(text(_ENUM_QUERY), params)
            dictionary = result.scalar_one_or_none()
        if dictionary is not None:
            if isinstance(dictionary, str):
                dictionary = json.loads(dictionary)
            if isinstance(dictionary, list):
                scalars = (item for item in dictionary if isinstance(item, (str, int, float, bool)))
                return {"source": "enum_dictionary", "values": self._observed(scalars)}

        async with self.business.read_transaction(identity) as connection:
            relations = await self.business.verify_relations(connection, [raw_table])
            if not any(source["rls_configured"] for source in relations.values()):
                rows = await connection.fetch(_STATS, *raw_table, column_name)
                if rows:
                    return {"source": "pg_stats", "values": self._observed(row["value"] for row in rows)}
            field = quote_identifier(column_name)
            table = _quoted_table(raw_table)
            sql = f"""
                SELECT DISTINCT sampled.value
                FROM (
                    SELECT {field}::text AS value
                    FROM {table}
                    LIMIT {_SAMPLE_LIMIT}
                ) AS sampled
                WHERE sampled.value IS NOT NULL
                  AND pg_catalog.octet_length(sampled.value) <= {OBSERVATION_BYTE_LIMIT}
                ORDER BY sampled.value
                LIMIT {_VALUE_LIMIT}
            """
            await self.business.preflight(connection, sql, relations, bounded_probe=True)
            rows = await connection.fetch(sql)
        return {"source": "bounded_sample", "values": self._observed(row["value"] for row in rows)}

    @staticmethod
    def _observed(items):
        values = []
        for value in observed_scalars(items):
            if value not in values:
                values.append(value)
                if len(values) == _VALUE_LIMIT:
                    break
        return values

    async def preview_sample_rows(self, identity, evidence, table_name, columns, limit=3):
        if not (1 <= len(columns) <= 12 and len(set(columns)) == len(columns)):
            raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Choose between one and twelve disclosed fields.", 422)
        if type(limit) is not int or not 1 <= limit <= 3:
            raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "A sample is limited to three rows.", 422)
        parts = qualified_parts(table_name)
        labels = [_label(evidence, table_name, field) for field in columns]
        fields = [
            # Read one overflow character so an oversized text value cannot expose a truncated contact.
            f"pg_catalog.left({quote_identifier(field)}::text, {OBSERVATION_BYTE_LIMIT + 1})"
            for field in columns
        ]
        sql = f"SELECT {', '.join(fields)} FROM {_quoted_table(parts)} LIMIT {limit}"
        async with self.business.read_transaction(identity) as connection:
            relations = await self.business.verify_relations(connection, [parts])
            await self.business.preflight(connection, sql, relations, bounded_probe=True)
            sample = await connection.fetch(sql)
        return {
            "columns": list(columns),
            "rows": [
                [mask_pii(value) if label == "PII" else observation_value(value) for label, value in zip(labels, row)]
                for row in sample
            ],
            "source": "bounded_sample",
        }
