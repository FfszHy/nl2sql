"""Build and atomically publish a catalog from PostgreSQL and approved business metadata."""

import argparse
import hashlib
import asyncio
import json
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_serializer, model_validator
from sqlglot import exp, parse_one
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import EmbeddingSettings
from app.core.errors import AgentError
from app.core.grounding import normalize_alias
from app.db.pg_pool import (
    canonical_table_name, create_metadata_engine, fetch_dicts, lock_catalog_revision, qualified_table_name,
    split_qualified_table_name,
)
from app.middleware.ast_checker import metric_expression_signature, validate_metric_filters
from app.retrieval.embedder import TextEmbedder, vector_parameter
from app.retrieval.tokenizer import bilingual_tokenize


class _ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Domain(_ManifestEntry):
    domain_id: str
    domain_name_zh: str
    domain_name_en: str
    description: str
    acl_roles: list[str] = Field(min_length=1)


class SubjectCluster(_ManifestEntry):
    cluster_id: str
    domain_id: str
    cluster_name: str
    description: str
    core_tables: list[str] = Field(min_length=1, max_length=10)
    acl_roles: list[str] = Field(min_length=1)


SecurityLevel = Literal["PUBLIC", "PII", "FORBIDDEN"]


def _validated_intent_aliases(values: list[str]) -> list[str]:
    normalized = set()
    for value in values:
        alias = normalize_alias(value)
        if not alias or not any(char.isalnum() for char in alias):
            raise ValueError("An intent alias must contain a word or number")
        if any(unicodedata.category(char) in {"Cc", "Cf"} and not char.isspace() for char in value):
            raise ValueError("An intent alias must not contain hidden characters")
        if alias in normalized:
            raise ValueError("Intent aliases must be distinct after normalization")
        normalized.add(alias)
    return [" ".join(value.split()) for value in values]


IntentTerm = Annotated[str, Field(min_length=1, max_length=128)]
IntentAliases = Annotated[list[IntentTerm], Field(max_length=16), AfterValidator(_validated_intent_aliases)]


def _normalized_pattern_terms(values: list[str]) -> list[str]:
    terms = [normalize_alias(value) for value in _validated_intent_aliases(values)]
    if any(len(term) > 128 for term in terms):
        raise ValueError("An intent pattern term must fit the normalized length limit")
    return terms


IntentPatternTerms = Annotated[list[IntentTerm], Field(max_length=16), AfterValidator(_normalized_pattern_terms)]


class MetricIntentPattern(_ManifestEntry):
    all_of: IntentPatternTerms = Field(min_length=1)
    none_of: IntentPatternTerms = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_disjoint_terms(self):
        if set(self.all_of).intersection(self.none_of):
            raise ValueError("A term cannot be both required and excluded in the same intent pattern")
        return self


class ColumnPolicy(_ManifestEntry):
    security_level: SecurityLevel = "FORBIDDEN"
    aliases: str = ""
    comment: str | None = None
    is_time_key: bool = False
    is_enum_like: bool = False


class DeclaredTable(_ManifestEntry):
    table_name: str
    domain_id: str
    summary: str
    grain: str
    acl_roles: list[str] = Field(min_length=1)
    aliases: str = ""
    time_partition_col: str | None = None
    default_column_security: SecurityLevel = "FORBIDDEN"
    columns: dict[str, ColumnPolicy] = Field(default_factory=dict)


class SnapshotWindow(_ManifestEntry):
    valid_from: str = Field(min_length=1, max_length=63)
    valid_until: str = Field(min_length=1, max_length=63)

    @model_validator(mode="after")
    def _validate_distinct_fields(self):
        if self.valid_from == self.valid_until:
            raise ValueError("A relationship snapshot requires two distinct date fields")
        return self


class Relationship(_ManifestEntry):
    relation_key: str
    src_table: str
    dst_table: str
    column_pairs: list[tuple[str, str]] = Field(min_length=1)
    semantic_desc: str
    acl_roles: list[str] = Field(min_length=1)
    join_type: Literal["INNER", "LEFT"] = "INNER"
    weight: int = Field(default=1, ge=1, le=100)
    on_predicates: list[Annotated[str, Field(min_length=1, max_length=2048)]] = Field(
        default_factory=list, max_length=8,
    )
    cardinality: Literal["unknown", "one_to_one", "many_to_one", "one_to_many", "many_to_many"] = "unknown"
    role_aliases: IntentAliases = Field(default_factory=list)
    snapshot_window: SnapshotWindow | None = None
    requires_target_terminal: bool = False
    exclusive_group: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | None = None


class MetricField(_ManifestEntry):
    table_name: str
    column_name: str


class PartitionOffsets(_ManifestEntry):
    min_days: int = Field(strict=True)
    max_days: int = Field(strict=True)

    @model_validator(mode="after")
    def ordered(self):
        if self.min_days > self.max_days:
            raise ValueError("Partition offsets must be ordered")
        return self


class MetricTimeField(MetricField):
    partition_offsets: PartitionOffsets | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if self.partition_offsets is None:
            result.pop("partition_offsets", None)
        return result


MetricFilter = Annotated[str, Field(min_length=1, max_length=3000)]


class MetricSourcePolicy(_ManifestEntry):
    table_name: str
    required_filters: list[MetricFilter] = Field(default_factory=list, max_length=20)
    aggregate_by: list[str] = Field(min_length=1, max_length=12)
    join_type: Literal["LEFT", "INNER"] | None = None


AggregateExpression = Annotated[str, Field(min_length=1, max_length=2000)]


class MetricCalculation(_ManifestEntry):
    calculation_type: Literal["ratio", "sum", "count", "average", "other"]
    numerator: AggregateExpression
    denominator: AggregateExpression | None = None
    population_keys: list[MetricField] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def _validate_denominator(self):
        if (self.calculation_type == "ratio") != (self.denominator is not None):
            raise ValueError("A metric denominator is required for ratios and only for ratios")
        if self.population_keys and self.calculation_type != "ratio":
            raise ValueError("Only a ratio can declare population keys")
        return self


class Knowledge(_ManifestEntry):
    asset_id: str
    asset_type: Literal["METRIC", "DOC", "DIALECT_RULE"]
    version: str = "v1.0"
    title: str
    summary: str = ""
    content: str = Field(min_length=1, max_length=24000)
    anchor_tables: list[str] = Field(default_factory=list)
    time_field: MetricTimeField | None = None
    required_filters: list[MetricFilter] = Field(default_factory=list, max_length=20)
    source_policies: list[MetricSourcePolicy] = Field(default_factory=list, max_length=12)
    intent_aliases: IntentAliases = Field(default_factory=list)
    intent_patterns: list[MetricIntentPattern] = Field(default_factory=list, max_length=16)
    calculation: MetricCalculation | None = None
    acl_roles: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _require_metric_configuration(self):
        if (self.intent_aliases or self.intent_patterns or self.calculation is not None) and self.asset_type != "METRIC":
            raise ValueError("Only a metric can declare intent aliases, intent patterns or a calculation")
        return self


class CertifiedEnum(_ManifestEntry):
    table_name: str
    column_name: str
    scope_key: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    scope_invariant: bool = False
    enum_values: list[str | int | float | bool | None] = Field(max_length=100)


class CatalogManifest(_ManifestEntry):
    # Existing manifests may include this digest from an earlier setup version.
    source_markdown_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    domains: list[Domain] = Field(min_length=1)
    tables: list[DeclaredTable] = Field(min_length=1)
    clusters: list[SubjectCluster] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)
    knowledge: list[Knowledge] = Field(default_factory=list)
    enums: list[CertifiedEnum] = Field(default_factory=list)


class OnboardingSettings(EmbeddingSettings):
    metadata_dsn: SecretStr
    migration_dsn: SecretStr | None = None
    business_dsn: SecretStr | None = None
    catalog_business_dsn: SecretStr | None = None


def _relationship_on_columns(
    source: str, target: str, predicates: list[str], public_by_table: dict,
) -> tuple[list[str], list[str]]:
    if not predicates:
        return [], []
    if source == target:
        raise ValueError("Conditional relationships require distinct physical endpoints")
    public_columns = {name: public_by_table.get(name, {}) for name in (source, target)}
    validate_metric_filters({"unlocked_columns": public_columns}, predicates)
    fields = {source: set(), target: set()}
    for predicate in predicates:
        expression = parse_one(predicate, read="postgres")
        if expression.find(exp.AggFunc, exp.Window, exp.CurrentDate, exp.CurrentTimestamp):
            raise ValueError("Relationship predicates must be deterministic row-level conditions")
        for column in expression.find_all(exp.Column):
            schema, table, field = (
                part.name if part.quoted else part.name.lower() for part in column.parts
            )
            fields[qualified_table_name(schema, table)].add(field)
    return sorted(fields[source]), sorted(fields[target])


def _published_snapshot_window(entry: Relationship, target: str, columns: dict) -> str | None:
    window = entry.snapshot_window
    if window is None:
        return None
    for field in (window.valid_from, window.valid_until):
        column = columns.get((target, field), {})
        if column.get("security_level") != "PUBLIC" or column.get("data_type") != "date":
            raise ValueError(f"Relationship {entry.relation_key} snapshot requires PUBLIC destination date fields")
    return window.model_dump_json()


def _metric_source_policies(entry: Knowledge, anchors: list[str], public_by_table: dict) -> list[dict]:
    if entry.source_policies and entry.asset_type != "METRIC":
        raise ValueError("Only a metric can specify source policies")
    policies = {}
    for policy in entry.source_policies:
        table = canonical_table_name(policy.table_name)
        if table not in anchors or table in policies:
            raise ValueError(f"Metric {entry.asset_id} source policies require distinct anchored tables")
        public_columns = public_by_table.get(table, {})
        if len(set(policy.aggregate_by)) != len(policy.aggregate_by) or set(policy.aggregate_by) - public_columns.keys():
            raise ValueError(f"Metric {entry.asset_id} source aggregation requires distinct PUBLIC fields")
        filters = list(dict.fromkeys(policy.required_filters))
        try:
            validate_metric_filters({"unlocked_columns": {table: public_columns}}, filters)
        except AgentError as error:
            raise ValueError(f"Invalid filters on metric {entry.asset_id} source {table}: {error.message}") from error
        if any(parse_one(predicate, read="postgres").find(exp.AggFunc, exp.Window) for predicate in filters):
            raise ValueError(f"Metric {entry.asset_id} source filters must apply to individual rows")
        policies[table] = {"table_name": table, "required_filters": filters, "aggregate_by": policy.aggregate_by}
        if policy.join_type is not None:
            policies[table]["join_type"] = policy.join_type
    return list(policies.values())


def _published_calculation(entry: Knowledge, anchors: list[str], public_by_table: dict) -> str | None:
    calculation = entry.calculation
    if calculation is None:
        return None
    evidence = {"unlocked_columns": {name: public_by_table.get(name, {}) for name in anchors}}
    for formula in (calculation.numerator, calculation.denominator):
        if formula is None:
            continue
        try:
            metric_expression_signature(evidence, formula, require_qualified=True)
        except AgentError as error:
            raise ValueError(f"Invalid calculation for metric {entry.asset_id}: {error.message}") from error
        expression = parse_one(formula, read="postgres")
        if (not expression.find(exp.Column) or not expression.find(exp.AggFunc)
                or expression.find(exp.Window)):
            raise ValueError(f"Metric {entry.asset_id} needs an aggregate over qualified public fields")
        expected = {"sum": exp.Sum, "count": exp.Count, "average": exp.Avg}.get(calculation.calculation_type)
        if expected is not None and not expression.find(expected):
            raise ValueError(f"Metric {entry.asset_id} formula does not use its declared aggregate")
    if not calculation.population_keys:
        return calculation.model_dump_json(exclude={"population_keys"})
    keys = {}
    for binding in calculation.population_keys:
        table = canonical_table_name(binding.table_name)
        key = table, binding.column_name
        if table not in anchors or public_by_table.get(table, {}).get(binding.column_name) != "PUBLIC" or key in keys:
            raise ValueError(f"Metric {entry.asset_id} population keys require distinct PUBLIC anchor fields")
        keys[key] = {"table_name": table, "column_name": binding.column_name}
    return json.dumps({
        **calculation.model_dump(exclude={"population_keys"}), "population_keys": list(keys.values()),
    }, ensure_ascii=False)


_PG_TABLES = text("""
SELECT n.nspname AS schema_name, c.relname AS relation_name,
       greatest(0, c.reltuples)::bigint AS estimated_rows
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(CAST(:schemas AS text[])) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
ORDER BY n.nspname, c.relname
""")

_PG_COLUMNS = text("""
SELECT n.nspname AS schema_name, c.relname AS relation_name, a.attname AS column_name,
       pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type, a.attnum AS ordinal, a.attnotnull AS not_null,
       coalesce(pg_catalog.col_description(c.oid, a.attnum), '') AS column_comment,
       exists (SELECT 1 FROM pg_catalog.pg_constraint p WHERE p.conrelid = c.oid
               AND p.contype = 'p' AND a.attnum = ANY(p.conkey)) AS is_pk,
       exists (SELECT 1 FROM pg_catalog.pg_constraint f WHERE f.conrelid = c.oid
               AND f.contype = 'f' AND a.attnum = ANY(f.conkey)) AS is_fk
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(CAST(:schemas AS text[])) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum
""")

_PG_RELATIONS = text("""
SELECT s.nspname AS src_schema, st.relname AS src_name, sa.attname AS src_col,
       d.nspname AS dst_schema, dt.relname AS dst_name, da.attname AS dst_col,
       k.position, f.conname, coalesce(pg_catalog.obj_description(f.oid, 'pg_constraint'), '') AS description,
       EXISTS (
           SELECT 1 FROM pg_catalog.pg_index i
           WHERE i.indexrelid = f.conindid AND i.indrelid = f.confrelid
             AND i.indisunique AND i.indisvalid AND i.indpred IS NULL
             AND i.indnkeyatts = cardinality(f.confkey)
       ) AS target_unique
FROM pg_catalog.pg_constraint f
JOIN pg_catalog.pg_class st ON st.oid = f.conrelid
JOIN pg_catalog.pg_namespace s ON s.oid = st.relnamespace
JOIN pg_catalog.pg_class dt ON dt.oid = f.confrelid
JOIN pg_catalog.pg_namespace d ON d.oid = dt.relnamespace
CROSS JOIN LATERAL unnest(f.conkey, f.confkey) WITH ORDINALITY AS k(src_column, dst_column, position)
JOIN pg_catalog.pg_attribute sa ON (sa.attrelid, sa.attnum) = (st.oid, k.src_column)
JOIN pg_catalog.pg_attribute da ON (da.attrelid, da.attnum) = (dt.oid, k.dst_column)
WHERE f.contype = 'f' AND f.convalidated
  AND s.nspname = ANY(CAST(:schemas AS text[])) AND d.nspname = ANY(CAST(:schemas AS text[]))
ORDER BY s.nspname, st.relname, f.conname, k.position
""")


async def _inspect_business(engine: AsyncEngine, tables: Sequence[str]) -> tuple[dict, dict, list]:
    schemas = sorted({split_qualified_table_name(name)[0] for name in tables})
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            parameters = {"schemas": schemas}
            table_rows = await fetch_dicts(connection, _PG_TABLES, parameters)
            column_rows = await fetch_dicts(connection, _PG_COLUMNS, parameters)
            relation_rows = await fetch_dicts(connection, _PG_RELATIONS, parameters)

    approved = set(tables)
    physical_tables = {}
    physical_columns = defaultdict(list)
    for row in table_rows:
        name = qualified_table_name(row["schema_name"], row["relation_name"])
        if name in approved:
            physical_tables[name] = row
    for row in column_rows:
        name = qualified_table_name(row.pop("schema_name"), row.pop("relation_name"))
        if name in approved:
            physical_columns[name].append(row)
    return physical_tables, physical_columns, relation_rows


def _catalog_rows(
    manifest: CatalogManifest, physical_tables: dict, physical_columns: dict, physical_relations: list[dict],
) -> dict[str, list[dict]]:
    domains = {entry.domain_id: entry.model_dump() for entry in manifest.domains}
    tables = {canonical_table_name(entry.table_name): entry for entry in manifest.tables}
    if len(domains) != len(manifest.domains) or len(tables) != len(manifest.tables):
        raise ValueError("Catalog domain and table identifiers must be unique")
    if set(tables) != physical_tables.keys():
        raise ValueError("Some declared tables were absent from PostgreSQL")
    if any(table.domain_id not in domains for table in tables.values()):
        raise ValueError("Tables must belong to a declared domain")

    table_rows = []
    column_rows = []
    column_index = {}
    public_by_table = defaultdict(dict)
    for name, table in tables.items():
        columns = physical_columns.get(name, [])
        names = {column["column_name"] for column in columns}
        if table.columns.keys() - names or (table.time_partition_col and table.time_partition_col not in names):
            raise ValueError(f"Catalog column policies do not match PostgreSQL for {name}")
        table_rows.append({
            "table_name": name, **physical_tables[name], "domain_id": table.domain_id,
            "aliases": table.aliases, "summary": table.summary, "grain": table.grain,
            "time_partition_col": table.time_partition_col, "acl_roles": table.acl_roles,
        })
        for physical_col in columns:
            col_name = physical_col["column_name"]
            policy = table.columns.get(col_name, ColumnPolicy(security_level=table.default_column_security))
            column = {
                **physical_col, "table_name": name, "security_level": policy.security_level,
                "column_comment": physical_col["column_comment"] if policy.comment is None else policy.comment,
                "aliases": policy.aliases, "is_enum_like": policy.is_enum_like,
                "is_time_key": policy.is_time_key or col_name == table.time_partition_col,
            }
            column_rows.append({key: value for key, value in column.items() if key != "not_null"})
            column_index[name, col_name] = column
            if column["security_level"] == "PUBLIC":
                public_by_table[name][col_name] = "PUBLIC"

    clusters = []
    for entry in manifest.clusters:
        anchors = [canonical_table_name(name) for name in entry.core_tables]
        if any(name not in tables or tables[name].domain_id != entry.domain_id for name in anchors):
            raise ValueError("Cluster tables must belong to their cluster's declared domain")
        clusters.append({**entry.model_dump(), "core_tables": anchors})

    knowledge = []
    for entry in manifest.knowledge:
        anchors = [canonical_table_name(name) for name in entry.anchor_tables]
        if set(anchors) - tables.keys():
            raise ValueError("Knowledge anchors must be declared tables")
        if entry.required_filters:
            if entry.asset_type != "METRIC":
                raise ValueError("Only a metric can specify mandatory filters")
            public_columns = {name: public_by_table[name] for name in anchors}
            try:
                validate_metric_filters({"unlocked_columns": public_columns}, entry.required_filters)
            except AgentError as error:
                raise ValueError(f"Invalid filters in metric {entry.asset_id}: {error.message}") from error
        time_field = None
        if entry.time_field:
            table_name = canonical_table_name(entry.time_field.table_name)
            column_name = entry.time_field.column_name
            column = column_index.get((table_name, column_name))
            if (entry.asset_type != "METRIC" or table_name not in anchors or not column
                    or column["security_level"] != "PUBLIC" or not column["data_type"].startswith(("date", "timestamp"))):
                raise ValueError("A metric time anchor needs a PUBLIC date or timestamp on an anchored table")
            time_field = {**entry.time_field.model_dump(), "table_name": table_name}
            if entry.time_field.partition_offsets is not None:
                partition_name = tables[table_name].time_partition_col
                partition = column_index.get((table_name, partition_name), {})
                if (partition_name == column_name or column["data_type"] != "date"
                        or partition.get("data_type") != "date" or partition.get("security_level") != "PUBLIC"
                        or not partition.get("not_null")):
                    raise ValueError("Partition offsets require a distinct PUBLIC NOT NULL DATE partition and a DATE business time")
            time_field = json.dumps(time_field, ensure_ascii=False)
        knowledge.append({
            **entry.model_dump(), "anchor_tables": anchors, "time_field": time_field,
            "source_policies": json.dumps(_metric_source_policies(entry, anchors, public_by_table), ensure_ascii=False),
            "calculation": _published_calculation(entry, anchors, public_by_table),
        })

    physical_groups = defaultdict(list)
    for row in physical_relations:
        source = qualified_table_name(row["src_schema"], row["src_name"])
        target = qualified_table_name(row["dst_schema"], row["dst_name"])
        if source not in tables or target not in tables:
            continue
        constraint = row["conname"]
        key = "fk:" + json.dumps([source, constraint], ensure_ascii=False, separators=(",", ":"))
        physical_groups[key].append({
            "relation_key": key, "position": row["position"], "src_table": source,
            "src_col": row["src_col"], "dst_table": target, "dst_col": row["dst_col"], "weight": 1,
            "join_type": "INNER", "semantic_desc": row["description"] or constraint,
            "acl_roles": sorted(set(tables[source].acl_roles) | set(tables[target].acl_roles)),
            "on_predicates": [], "on_src_columns": [], "on_dst_columns": [],
            "cardinality": "many_to_one" if row.get("target_unique") else "unknown",
            "role_aliases": [],
            "snapshot_window": None,
            "requires_target_terminal": False, "exclusive_group": None,
        })

    def relationship_signature(edges: list[dict]) -> tuple:
        first = edges[0]
        return (
            first["src_table"], first["dst_table"],
            frozenset((edge["src_col"], edge["dst_col"]) for edge in edges),
        )

    relation_groups = dict(physical_groups)
    for entry in manifest.relationships:
        source = canonical_table_name(entry.src_table)
        target = canonical_table_name(entry.dst_table)
        if any(
            (source, left) not in column_index or (target, right) not in column_index
            for left, right in entry.column_pairs
        ):
            raise ValueError("Logical relationship references an undeclared table or column")
        if len(set(entry.column_pairs)) != len(entry.column_pairs):
            raise ValueError("A logical relationship contains duplicate column pairs")
        key = f"logical:{entry.relation_key}"
        if key in relation_groups:
            raise ValueError("Logical relationship identifiers must be unique")
        predicates = list(dict.fromkeys(entry.on_predicates))
        try:
            source_fields, destination_fields = _relationship_on_columns(
                source, target, predicates, public_by_table,
            )
        except (AgentError, ValueError) as error:
            raise ValueError(f"Invalid ON predicates in relationship {entry.relation_key}: {error}") from error
        snapshot = _published_snapshot_window(entry, target, column_index)
        group = [
            {
                "relation_key": key, "position": position, "src_table": source, "src_col": left,
                "dst_table": target, "dst_col": right, "weight": entry.weight,
                "join_type": entry.join_type, "semantic_desc": entry.semantic_desc, "acl_roles": entry.acl_roles,
                "on_predicates": predicates, "on_src_columns": source_fields, "on_dst_columns": destination_fields,
                "cardinality": entry.cardinality,
                "role_aliases": entry.role_aliases,
                "snapshot_window": snapshot,
                "requires_target_terminal": entry.requires_target_terminal,
                "exclusive_group": entry.exclusive_group,
            }
            for position, (left, right) in enumerate(entry.column_pairs, start=1)
        ]
        # A curated policy overrides the same physical relationship, including its ACL.
        signature = relationship_signature(group)
        for physical_key, edges in physical_groups.items():
            edge_signature = relationship_signature(edges)
            reverse_signature = (
                edge_signature[1], edge_signature[0],
                frozenset((right, left) for left, right in edge_signature[2]),
            )
            if signature in {edge_signature, reverse_signature}:
                relation_groups.pop(physical_key, None)
        relation_groups[key] = group

    enums = []
    for entry in manifest.enums:
        name = canonical_table_name(entry.table_name)
        column = column_index.get((name, entry.column_name))
        if column is None or column["security_level"] != "PUBLIC" or not column["is_enum_like"]:
            raise ValueError("Enum dictionaries require a declared PUBLIC enum column")
        if bool(entry.scope_key) == entry.scope_invariant:
            raise ValueError("Certify a scope-invariant enum or supply an exact scope key")
        enums.append({
            "table_name": name, "column_name": entry.column_name, "scope_key": entry.scope_key,
            "enum_values": json.dumps(entry.enum_values, ensure_ascii=False, allow_nan=False),
        })

    return {
        "meta_domains": list(domains.values()),
        "meta_subject_clusters": clusters,
        "meta_tables": table_rows,
        "meta_columns": column_rows,
        "meta_relations": [edge for group in relation_groups.values() for edge in group],
        "meta_knowledge_assets": knowledge,
        "meta_enum_dict": enums,
    }


async def _enrich(rows: dict[str, list[dict]], embedder: TextEmbedder | None) -> None:
    batches = (
        (
            "meta_tables", ("table_name", "aliases", "summary", "grain"),
            "search_tokens", "summary_vec",
        ),
        (
            "meta_columns", ("column_name", "aliases", "column_comment", "data_type"),
            "col_tokens", "col_vec",
        ),
        (
            "meta_knowledge_assets", ("title", "summary", "intent_aliases", "intent_patterns", "content"),
            "asset_tokens", "asset_vec",
        ),
    )
    for table, fields, token_field, vector_field in batches:
        eligible = []
        documents = []
        for row in rows[table]:
            row[vector_field] = None
            if row.get("security_level") in {"FORBIDDEN", "PII"}:
                row[token_field] = ""
                continue
            terms = []
            for field in fields:
                value = row.get(field)
                if field == "intent_patterns":
                    terms.extend(term for pattern in value or [] for term in pattern["all_of"])
                elif isinstance(value, list):
                    terms.extend(value)
                elif value:
                    terms.append(value)
            document = " ".join(terms).strip() or "unnamed"
            eligible.append(row)
            documents.append(document)
        tokenized = await asyncio.to_thread(lambda: [bilingual_tokenize(doc) for doc in documents])
        for row, tokens in zip(eligible, tokenized, strict=True):
            row[token_field] = tokens
        if embedder is not None:
            # A byte bound also covers BPE fallback on atypically tokenized Unicode.
            embedding_texts = [doc.encode()[:8000].decode(errors="ignore") for doc in documents]
            vectors = await embedder.embed(embedding_texts)
            for row, vector in zip(eligible, vectors, strict=True):
                row[vector_field] = vector_parameter(vector)


_VECTOR_FIELDS = {"summary_vec", "col_vec", "asset_vec"}


async def _insert(connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    fields = list(rows[0])
    values = []
    for field in fields:
        if field in _VECTOR_FIELDS:
            values.append(f"CAST(CAST(:{field} AS text) AS vector)")
        elif field in {"enum_values", "time_field", "source_policies", "calculation", "snapshot_window"}:
            values.append(f"CAST(CAST(:{field} AS text) AS jsonb)")
        else:
            values.append(f":{field}")
    statement = text(f"INSERT INTO public.{table} ({', '.join(fields)}) VALUES ({', '.join(values)})")
    if "intent_patterns" in fields:
        statement = statement.bindparams(bindparam("intent_patterns", type_=JSONB))
    for start in range(0, len(rows), 500):
        await connection.execute(statement, rows[start : start + 500])


def catalog_fingerprint(rows: dict[str, list[dict]]) -> str:
    # A changed row estimate alone does not require a new business catalog.
    content = {
        table: [{key: value for key, value in row.items() if key != "estimated_rows"} for row in records]
        for table, records in rows.items()
    }
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


async def refresh_catalog(
    metadata: AsyncEngine, business: AsyncEngine, manifest: CatalogManifest, embedder: TextEmbedder | None,
    *, expected_generation: int | None = None, expected_fingerprint: str | None = None,
) -> dict[str, int]:
    generation = expected_generation
    if generation is None:
        async with metadata.connect() as connection:
            generation = (await connection.execute(text(
                "SELECT generation FROM public.meta_catalog_revision WHERE singleton",
            ))).scalar_one()
    declared = [canonical_table_name(table.table_name) for table in manifest.tables]
    tables, columns, relationships = await _inspect_business(business, declared)
    rows = _catalog_rows(manifest, tables, columns, relationships)
    fingerprint = catalog_fingerprint(rows)
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise RuntimeError("业务库结构在确认后发生变化，请重新运行接入命令并核对目录。")
    await _enrich(rows, embedder)

    async with metadata.begin() as connection:
        await lock_catalog_revision(connection, shared=False)
        changed = await connection.execute(text("""
            UPDATE public.meta_catalog_revision
            SET generation = generation + 1, refreshed_at = now(), embedding_model = :embedding_model,
                embedding_fingerprint = :embedding_fingerprint, catalog_fingerprint = :catalog_fingerprint
            WHERE singleton AND generation = :generation
            RETURNING generation
        """), {
            "generation": generation,
            "embedding_model": embedder.model if embedder else None,
            "embedding_fingerprint": embedder.fingerprint if embedder else None,
            "catalog_fingerprint": fingerprint,
        })
        if changed.scalar_one_or_none() is None:
            raise RuntimeError("Another catalog refresh published first; re-read and try again")
        for table in reversed(rows):
            await connection.execute(text(f"DELETE FROM public.{table}"))
        for table, records in rows.items():
            await _insert(connection, table, records)
    return {table: len(records) for table, records in rows.items()}


async def _run(path: Path, lexical_only: bool) -> None:
    manifest = CatalogManifest.model_validate_json(path.read_bytes())
    settings = OnboardingSettings()
    business_dsn = settings.catalog_business_dsn or settings.business_dsn
    if business_dsn is None:
        raise ValueError("Configure EDA_CATALOG_BUSINESS_DSN or EDA_BUSINESS_DSN")
    if not lexical_only and not settings.has_embeddings:
        raise ValueError("Configure the embedding provider or explicitly publish with --lexical-only")
    metadata = create_metadata_engine((settings.migration_dsn or settings.metadata_dsn).get_secret_value())
    business = create_metadata_engine(business_dsn.get_secret_value())
    embedder = None
    try:
        if not lexical_only:
            embedder = TextEmbedder(
                settings.embedding_api_key.get_secret_value(),
                settings.embedding_base_url,
                settings.embedding_model,
                batch_size=settings.embedding_batch_size,
                request_dimensions=settings.embedding_request_dimensions,
            )
        counts = await refresh_catalog(metadata, business, manifest, embedder)
        print(json.dumps(counts, ensure_ascii=False))
    finally:
        if embedder:
            await embedder.aclose()
        await business.dispose()
        await metadata.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Approved catalog manifest in JSON format")
    parser.add_argument("--lexical-only", action="store_true", help="Publish without embedding vectors")
    args = parser.parse_args()
    asyncio.run(_run(args.manifest, args.lexical_only))


if __name__ == "__main__":
    main()
