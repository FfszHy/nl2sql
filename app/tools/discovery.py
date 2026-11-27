"""Role-filtered business catalog discovery and weighted relation paths."""

import asyncio
import hashlib
import json
from collections.abc import Sequence
from heapq import heappop, heappush
from itertools import combinations, groupby, islice
from typing import Protocol

import networkx as nx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.grounding import conflicting_relationships, metric_intent_match
from app.db.pg_pool import canonical_table_name, fetch_dicts
from app.retrieval.embedder import EmbeddingError, TextEmbedder, vector_parameter
from app.retrieval.tokenizer import disjunctive_tsquery


class CatalogIdentity(Protocol):
    roles: Sequence[str]
    locale: str


_ROLES = "CAST(:roles AS text[])"
_MAX_ASSET_RESULTS = 30
_VISIBLE_TABLES = f"""
SELECT t.table_name, t.schema_name, t.relation_name, t.domain_id,
       t.summary, t.grain, t.time_partition_col, t.estimated_rows
FROM public.meta_tables AS t
JOIN public.meta_domains AS d USING (domain_id)
WHERE t.acl_roles && {_ROLES} AND d.acl_roles && {_ROLES}
"""
_VISIBLE_ANCHORS = """
NOT EXISTS (
    SELECT 1 FROM unnest(anchor_tables) AS anchors(table_name)
    WHERE NOT EXISTS (
        SELECT 1 FROM visible_tables vt WHERE vt.table_name = anchors.table_name
    )
)
"""
_PERMITTED_ASSETS = f"""
visible_tables AS ({_VISIBLE_TABLES}), permitted_assets AS NOT MATERIALIZED (
    SELECT id, kind, asset_id, title, summary, domain_id, grain, anchor_tables, raw_text, tsv, vec
    FROM public.v_searchable_assets
    WHERE acl_roles && {_ROLES}
      AND (domain_roles IS NULL OR domain_roles && {_ROLES})
      AND ({_VISIBLE_ANCHORS})
      AND (:scope = 'all' OR (kind = 'TABLE') = (:scope = 'tables'))
)
"""
_SEARCH = text(f"""
WITH {_PERMITTED_ASSETS}, inputs AS (
    SELECT CASE WHEN :tokens = '' THEN NULL ELSE to_tsquery('simple', :tokens) END AS query,
           CASE WHEN EXISTS (
               SELECT 1 FROM public.meta_catalog_revision
               WHERE singleton AND embedding_fingerprint = :embedding_fingerprint
           ) THEN CAST(CAST(:vector AS text) AS vector) END AS embedding
), lexical_candidates AS (
    SELECT a.id,
           coalesce(ts_rank_cd(a.tsv, i.query), 0) + similarity(a.raw_text, :raw) AS score
    FROM permitted_assets a CROSS JOIN inputs i
    WHERE a.tsv @@ i.query OR a.raw_text % :raw
    ORDER BY score DESC, a.id
    LIMIT {_MAX_ASSET_RESULTS}
), semantic_candidates AS (
    SELECT a.id, a.vec <=> i.embedding AS distance
    FROM permitted_assets a CROSS JOIN inputs i
    WHERE i.embedding IS NOT NULL AND a.vec IS NOT NULL
      AND (a.vec <=> i.embedding) < 1
    ORDER BY distance, a.id
    LIMIT {_MAX_ASSET_RESULTS}
), candidates AS (
    SELECT id, 1.2 / (60 + row_number() OVER (ORDER BY score DESC, id)) AS score
    FROM lexical_candidates
    UNION ALL
    SELECT id, 0.8 / (60 + row_number() OVER (ORDER BY distance, id))
    FROM semantic_candidates
), fused AS (
    SELECT id, CAST(sum(score) AS double precision) AS score
    FROM candidates GROUP BY id
), nearest_semantic AS (
    SELECT id FROM semantic_candidates ORDER BY distance, id LIMIT 1
), ranked_ids AS (
    (SELECT id FROM fused ORDER BY score DESC, id LIMIT :limit)
    UNION
    SELECT id FROM nearest_semantic WHERE :limit > 1
)
SELECT a.kind, a.asset_id, a.title, a.summary, a.domain_id, a.grain, a.anchor_tables, f.score,
       m.version AS metric_version, m.intent_aliases, m.intent_patterns,
       s.id IS NOT NULL AS is_nearest_semantic
FROM ranked_ids JOIN fused f USING (id) JOIN permitted_assets a USING (id)
LEFT JOIN nearest_semantic s USING (id)
LEFT JOIN public.meta_knowledge_assets m
    ON :include_metric_intent AND a.kind = 'METRIC' AND m.asset_id = a.asset_id AND m.asset_type = 'METRIC'
ORDER BY f.score DESC, f.id
""")

_VISIBLE_METRIC_INTENTS = text(f"""
WITH {_PERMITTED_ASSETS}
SELECT a.kind, a.asset_id, a.title, a.summary, a.domain_id, a.grain, a.anchor_tables,
       m.version, m.intent_aliases, m.intent_patterns
FROM permitted_assets a JOIN public.meta_knowledge_assets m
  ON a.asset_id = m.asset_id AND a.kind = 'METRIC' AND m.asset_type = 'METRIC'
WHERE (cardinality(m.intent_aliases) > 0 OR m.intent_patterns <> '[]'::jsonb)
  AND (NOT :require_definition OR jsonb_typeof(m.calculation) = 'object'
       OR jsonb_typeof(m.time_field) = 'object' OR cardinality(m.required_filters) > 0
       OR m.source_policies <> '[]'::jsonb)
ORDER BY a.asset_id
""")

_DOMAINS = text(f"""
SELECT d.domain_id, d.domain_name_zh, d.domain_name_en, d.description
FROM public.meta_domains d
WHERE d.acl_roles && {_ROLES}
ORDER BY d.domain_id
LIMIT 100
""")

_CLUSTERS = text(f"""
WITH visible_tables AS ({_VISIBLE_TABLES})
SELECT c.cluster_id, c.cluster_name, c.description,
       ARRAY(
           SELECT anchor.table_name
           FROM unnest(c.core_tables) WITH ORDINALITY AS anchor(table_name, ordinal)
           JOIN visible_tables vt ON vt.table_name = anchor.table_name AND vt.domain_id = c.domain_id
           ORDER BY anchor.ordinal
           LIMIT 10
       ) AS core_tables
FROM public.meta_subject_clusters c
JOIN public.meta_domains d USING (domain_id)
WHERE c.domain_id = :domain_id AND c.acl_roles && {_ROLES} AND d.acl_roles && {_ROLES}
ORDER BY c.cluster_id
LIMIT 50
""")

_RELATIONS = text(f"""
WITH visible_tables AS ({_VISIBLE_TABLES}), visible_edges AS (
    SELECT e.*, on_policy.fields AS on_fields
    FROM public.meta_relations e
    JOIN visible_tables src ON src.table_name = e.src_table
    JOIN visible_tables dst ON dst.table_name = e.dst_table
    JOIN public.meta_columns s ON (s.table_name, s.column_name) = (e.src_table, e.src_col)
    JOIN public.meta_columns d ON (d.table_name, d.column_name) = (e.dst_table, e.dst_col)
    CROSS JOIN LATERAL (
        SELECT coalesce(jsonb_agg(
            jsonb_build_object('table_name', refs.table_name, 'column_name', refs.column_name)
            ORDER BY refs.table_name, refs.column_name
        ), '[]'::jsonb) AS fields,
        count(*) FILTER (
            WHERE c.security_level IS DISTINCT FROM 'PUBLIC'
               OR (refs.table_name = e.dst_table
                   AND refs.column_name IN (e.snapshot_window->>'valid_from', e.snapshot_window->>'valid_until')
                   AND c.data_type IS DISTINCT FROM 'date')
        ) AS denied_fields
        FROM (
            SELECT e.src_table AS table_name, unnest(e.on_src_columns) AS column_name
            UNION
            SELECT e.dst_table, unnest(
                e.on_dst_columns || CASE WHEN e.snapshot_window IS NULL THEN ARRAY[]::text[]
                ELSE ARRAY[e.snapshot_window->>'valid_from', e.snapshot_window->>'valid_until'] END
            )
        ) refs
        LEFT JOIN public.meta_columns c USING (table_name, column_name)
    ) on_policy
    WHERE e.acl_roles && {_ROLES} AND s.security_level <> 'FORBIDDEN' AND d.security_level <> 'FORBIDDEN'
      AND on_policy.denied_fields = 0
), visible_groups AS (
    SELECT relation_key FROM visible_edges
    GROUP BY relation_key
    HAVING count(*) = (SELECT count(*) FROM public.meta_relations r
                       WHERE r.relation_key = visible_edges.relation_key)
)
SELECT e.relation_key, e.position, e.src_table, e.src_col, e.dst_table, e.dst_col,
       e.join_type, e.weight, e.semantic_desc, e.on_predicates, e.on_fields, e.cardinality, e.role_aliases,
       e.snapshot_window, e.requires_target_terminal, e.exclusive_group
FROM visible_edges e JOIN visible_groups g USING (relation_key)
ORDER BY e.relation_key, e.position
""")

_MAX_PAIR_PATHS = 5
_MAX_RETURNED_PLANS = 12


class Catalog:
    def __init__(self, pool: AsyncEngine, embedder: TextEmbedder | None):
        self.pool = pool
        self.embedder = embedder

    async def generation(self) -> int:
        async with self.pool.connect() as connection:
            return (await connection.execute(text(
                "SELECT generation FROM public.meta_catalog_revision WHERE singleton",
            ))).scalar_one()

    async def list_domains_and_clusters(self, identity: CatalogIdentity, domain_id: str | None = None) -> dict:
        parameters = {"roles": list(identity.roles), "domain_id": domain_id}
        async with self.pool.connect() as connection:
            if domain_id is None:
                domains = await fetch_dicts(connection, _DOMAINS, parameters)
                return {"domains": domains, "clusters": []}
            clusters = await fetch_dicts(connection, _CLUSTERS, parameters)
            return {"domains": [], "clusters": clusters}

    async def has_matching_metric(self, identity: CatalogIdentity, question: str, *, require_definition: bool = False) -> bool:
        parameters = {"roles": list(identity.roles), "scope": "metrics_and_docs", "require_definition": require_definition}
        async with self.pool.connect() as connection:
            async with connection.stream(_VISIBLE_METRIC_INTENTS, parameters) as rows:
                async for row in rows.mappings():
                    if metric_intent_match(question, row) is True:
                        return True
        return False

    async def search_assets(
        self, identity: CatalogIdentity, query: str, scope: str = "all", limit: int = 12,
        *, original_question: str | None = None,
    ) -> dict:
        query = query.strip()
        if not 1 <= len(query) <= 2048:
            raise ValueError("Search text must contain 1–2048 characters")
        if scope not in {"all", "tables", "metrics_and_docs"} or not 1 <= limit <= _MAX_ASSET_RESULTS:
            raise ValueError("Invalid search scope or limit")
        tokens, (embedding, mode) = await asyncio.gather(
            asyncio.to_thread(disjunctive_tsquery, query),
            self.query_embedding(query),
        )
        include_intent = original_question is not None and scope != "tables"
        exact_metrics = []
        truncated = False
        async with self.pool.connect() as connection:
            if include_intent:
                await connection.execution_options(isolation_level="REPEATABLE READ")
            assets = await fetch_dicts(connection, _SEARCH, {
                "roles": list(identity.roles), "scope": scope, "limit": limit,
                "tokens": tokens, "raw": query, "vector": vector_parameter(embedding),
                "embedding_fingerprint": self.embedder.fingerprint if embedding is not None else None,
                "include_metric_intent": include_intent,
            })
            if include_intent:
                parameters = {"roles": list(identity.roles), "scope": scope, "require_definition": False}
                async with connection.stream(_VISIBLE_METRIC_INTENTS, parameters) as rows:
                    async for row in rows.mappings():
                        if metric_intent_match(original_question, row) is not True:
                            continue
                        if len(exact_metrics) >= _MAX_ASSET_RESULTS:
                            truncated = True
                            break
                        metric = dict(row)
                        metric.pop("intent_aliases")
                        metric.pop("intent_patterns")
                        exact_metrics.append({**metric, "score": 0.0, "matches_original_question": True})
        nearest = None
        for asset in assets:
            if asset.pop("is_nearest_semantic"):
                nearest = asset
            version = asset.pop("metric_version")
            aliases = asset.pop("intent_aliases")
            patterns = asset.pop("intent_patterns")
            if original_question is not None and version is not None:
                asset["version"] = version
                asset["matches_original_question"] = metric_intent_match(original_question, {
                    "intent_aliases": aliases, "intent_patterns": patterns,
                })
        ranked_matches = [asset for asset in assets if asset.get("matches_original_question") is True]
        ranked_ids = {asset["asset_id"] for asset in ranked_matches}
        matches = [*ranked_matches, *(metric for metric in exact_metrics if metric["asset_id"] not in ranked_ids)]
        remaining = [asset for asset in assets if asset.get("matches_original_question") is not True]
        selected = [*matches, *remaining][:limit]
        # Lexical ranks can otherwise exhaust the limit even when the vector lane has a close result.
        if nearest is not None and limit - len(matches) >= 2 and nearest not in selected:
            selected[-1] = nearest
        result = {"assets": selected, "retrieval_mode": mode}
        if len(matches) > limit:
            result["additional_metric_candidates"] = [
                {"asset_id": item["asset_id"], "version": item["version"]}
                for item in matches[limit:_MAX_ASSET_RESULTS]
            ]
        if truncated:
            result["metric_candidates_truncated"] = True
        return result

    async def query_embedding(self, query: str) -> tuple[list[float] | None, str]:
        if self.embedder is None or not query.strip():
            return None, "lexical"
        async with self.pool.connect() as connection:
            loaded_fingerprint = (await connection.execute(text(
                "SELECT embedding_fingerprint FROM public.meta_catalog_revision WHERE singleton",
            ))).scalar_one()
        if loaded_fingerprint != self.embedder.fingerprint:
            return None, "lexical_fallback"
        try:
            return await self.embedder.embed_query(query), "hybrid"
        except EmbeddingError:
            return None, "lexical_fallback"

    async def find_join_paths(self, identity: CatalogIdentity, tables: Sequence[str]) -> dict:
        terminals = sorted({canonical_table_name(table) for table in tables})
        if not 1 <= len(terminals) <= 10:
            raise ValueError("Provide 1–10 distinct catalog table identifiers")
        parameters = {"roles": list(identity.roles), "names": terminals}
        table_sql = text(f"""
            SELECT table_name FROM ({_VISIBLE_TABLES}) vt
            WHERE table_name = ANY(CAST(:names AS text[]))
        """)
        async with self.pool.connect() as connection:
            await connection.execution_options(isolation_level="REPEATABLE READ")
            targets = await fetch_dicts(connection, table_sql, parameters)
            if len(targets) != len(terminals):
                return {"status": "unavailable", "paths": [], "ambiguous": False}
            relations = await fetch_dicts(connection, _RELATIONS, parameters)

        return await asyncio.to_thread(join_plan_candidates, terminals, relations)


def _plan(terminals: list[str], groups: Sequence[str], relation_groups: dict[str, list[dict]]) -> dict:
    selected = set(groups)
    if len(terminals) > 2:
        # The union of shortest bridge routes can overlap or form a cycle.
        connected = nx.utils.UnionFind(terminals)
        adjacency = {}
        for key in sorted(selected, key=lambda key: (relation_groups[key][0]["weight"], key)):
            edge = relation_groups[key][0]
            source, target = edge["src_table"], edge["dst_table"]
            if connected[source] == connected[target]:
                continue
            connected.union(source, target)
            adjacency.setdefault(source, {})[target] = key
            adjacency.setdefault(target, {})[source] = key
        selected = {key for neighbors in adjacency.values() for key in neighbors.values()}
        terminals_set = set(terminals)
        leaves = [name for name, neighbors in adjacency.items() if len(neighbors) == 1 and name not in terminals_set]
        while leaves:
            leaf = leaves.pop()
            neighbor, key = adjacency[leaf].popitem()
            selected.remove(key)
            adjacency[neighbor].pop(leaf)
            if neighbor not in terminals_set and len(adjacency[neighbor]) == 1:
                leaves.append(neighbor)
    unique = sorted(selected)
    edges = [edge for key in unique for edge in relation_groups[key]]
    tables = sorted(set(terminals) | {edge[key] for edge in edges for key in ("src_table", "dst_table")})
    key = json.dumps([terminals, unique], ensure_ascii=False, separators=(",", ":"))
    return {
        "path_id": hashlib.sha256(key.encode()).hexdigest()[:24],
        "tables": tables,
        "bridge_tables": sorted(set(tables) - set(terminals)),
        "weight": sum(relation_groups[group][0]["weight"] for group in unique),
        "edges": edges,
    }


_FANOUT_COUNTS = {
    "one_to_one": (0, 0),
    "many_to_one": (0, 1),
    "one_to_many": (1, 0),
    "many_to_many": (1, 1),
}


def _route_fanout(route: list, relation_groups: dict[str, list[dict]]) -> tuple[int, int] | None:
    forward = backward = 0
    for index in range(1, len(route), 2):
        edge = relation_groups[route[index][1]][0]
        counts = _FANOUT_COUNTS.get(edge.get("cardinality"))
        if counts is None:
            return None
        step_forward, step_backward = counts if edge["src_table"] == route[index - 1] else counts[::-1]
        forward += step_forward
        backward += step_backward
    minimum = min(forward, backward)
    # A nonexpanding chain in either direction can represent a legitimate bridge role.
    return minimum, max(forward, backward) if minimum else 0


def _minimum_fanout_routes(routes: list[list], relation_groups: dict[str, list[dict]]) -> list[list]:
    ranked = [(route, _route_fanout(route, relation_groups)) for route in routes]
    best = min((rank for _, rank in ranked if rank is not None), default=None)
    return [route for route, rank in ranked if rank is None or rank == best]


def _bounded_tree_choices(options, relation_groups):
    ranked = [
        sorted((sum(relation_groups[key][0]["weight"] for key in route), route) for route in choices)
        for choices in options
    ]
    initial = (0,) * len(ranked)
    pending = [(sum(choices[0][0] for choices in ranked), initial)]
    seen = {initial}
    plans = []

    # Advance one independent choice at a time in additive cost order.
    while pending and len(plans) < _MAX_RETURNED_PLANS:
        cost, indexes = heappop(pending)
        plans.append([choices[index][1] for choices, index in zip(ranked, indexes)])
        for position, (choices, index) in enumerate(zip(ranked, indexes)):
            if index + 1 == len(choices):
                continue
            following = (*indexes[:position], index + 1, *indexes[position + 1:])
            if following not in seen:
                seen.add(following)
                heappush(pending, (cost - choices[index][0] + choices[index + 1][0], following))
    return plans, bool(pending)


def join_plan_candidates(terminals: list[str], relations: list[dict]) -> dict:
    """Find bridges and preserve distinct roles, including parallel foreign keys."""
    graph = nx.Graph()
    graph.add_nodes_from(terminals)
    relation_groups = {
        key: list(rows)
        for key, rows in groupby(
            sorted(relations, key=lambda row: (row["relation_key"], row["position"])),
            key=lambda row: row["relation_key"],
        )
    }
    self_relations = []
    for key, rows in relation_groups.items():
        edge = rows[0]
        source, target = edge["src_table"], edge["dst_table"]
        if edge.get("requires_target_terminal") and target not in terminals:
            continue
        if source == target:
            if source in terminals:
                self_relations.append(_plan([source], [key], relation_groups))
            continue
        # Intermediate nodes keep parallel relationships distinct without splitting composite keys.
        relation = ("relation", key)
        graph.add_edge(source, relation, weight=edge["weight"] / 2)
        graph.add_edge(relation, target, weight=edge["weight"] / 2)

    if len(terminals) == 1:
        return {
            "status": "ok", "paths": [_plan(terminals, [], relation_groups)],
            "self_relationships": self_relations[:_MAX_RETURNED_PLANS], "ambiguous": False,
            "alternatives_truncated": len(self_relations) > _MAX_RETURNED_PLANS,
        }

    closure = nx.Graph()
    closure.add_nodes_from(terminals)
    alternatives_truncated = False
    for source, target in combinations(terminals, 2):
        try:
            routes = list(islice(
                nx.shortest_simple_paths(graph, source, target, weight="weight"),
                _MAX_PAIR_PATHS + 1,
            ))
        except nx.NetworkXNoPath:
            continue
        alternatives_truncated |= len(routes) > _MAX_PAIR_PATHS
        eligible = [route for route in routes[:_MAX_PAIR_PATHS] if not conflicting_relationships(
            relation_groups[node[1]][0] for node in route if isinstance(node, tuple)
        )]
        retained = _minimum_fanout_routes(eligible, relation_groups)
        if not retained:
            continue
        choices = [tuple(node[1] for node in route if isinstance(node, tuple)) for route in retained]
        cost = sum(relation_groups[key][0]["weight"] for key in choices[0])
        closure.add_edge(source, target, weight=cost, choices=choices)

    if not nx.is_connected(closure):
        result = {"status": "unconnected", "paths": [], "ambiguous": False}
        if alternatives_truncated:
            result["alternatives_truncated"] = True
        return result

    tree = nx.minimum_spanning_tree(closure)
    tree_choices = [data["choices"] for _, _, data in tree.edges(data=True)]
    base = [choices[0] for choices in tree_choices]
    variants = [base]
    for edge_index, (_, _, data) in enumerate(tree.edges(data=True)):
        variants.extend(
            base[:edge_index] + [alternative] + base[edge_index + 1:]
            for alternative in data["choices"][1:]
        )
    combined, combinations_truncated = _bounded_tree_choices(tree_choices, relation_groups)
    variants.extend(combined)
    alternatives_truncated |= combinations_truncated
    # Preserve alternatives between terminals that were not direct neighbors in the minimum tree.
    for source, target, data in closure.edges(data=True):
        if tree.has_edge(source, target):
            continue
        tree_route = nx.shortest_path(tree, source, target)
        for left, right in zip(tree_route, tree_route[1:]):
            remaining = [
                edge_data["choices"][0]
                for first, last, edge_data in tree.edges(data=True)
                if {first, last} != {left, right}
            ]
            variants.extend(remaining + [choice] for choice in data["choices"])

    pair_paths = [
        _plan([source, target], choice, relation_groups)
        for source, target, data in closure.edges(data=True) if len(data["choices"]) > 1
        for choice in data["choices"]
    ]
    plans = {}
    for paths in variants:
        plan = _plan(terminals, [key for path in paths for key in path], relation_groups)
        if not conflicting_relationships(plan["edges"]):
            plans[plan["path_id"]] = plan

    return {
        "status": "ok" if plans else "unconnected",
        "paths": sorted(plans.values(), key=lambda plan: (plan["weight"], plan["path_id"]))[:_MAX_RETURNED_PLANS],
        "pair_alternatives": pair_paths[:_MAX_RETURNED_PLANS],
        "self_relationships": self_relations[:_MAX_RETURNED_PLANS],
        "ambiguous": len(plans) > 1 or bool(plans and alternatives_truncated),
        "alternatives_truncated": (
            alternatives_truncated or len(plans) > _MAX_RETURNED_PLANS
            or len(pair_paths) > _MAX_RETURNED_PLANS or len(self_relations) > _MAX_RETURNED_PLANS
        ),
    }
