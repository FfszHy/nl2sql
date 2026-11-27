"""Implicit bridge acceptance over synthetic authorized catalog graphs."""

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core.graph import AnalyticsGraph
from app.core.errors import AgentError
from app.core.state import JoinEdge, SemanticContract, initial_evidence
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine
from app.middleware.tool_guard import authorize_contract
from app.tools.discovery import Catalog, _MAX_RETURNED_PLANS, _bounded_tree_choices, join_plan_candidates
from evals.test_catalog import edge


_TEST_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def _graph(nodes):
    return [
        edge(role, f"network.{source}", f"network.{target}", weight=weight)
        for role, source, target, weight in nodes
    ]


def _oracle(roles, *bridges):
    return frozenset(roles.split()), frozenset(f"network.{name}" for name in bridges)


def _independent_arms(branch_count):
    terminals = ["network.root"] + [f"network.target_{i}" for i in range(branch_count)]
    rows = _graph([
        (f"root_{index}_{branch}", "root", f"arm_{index}_{branch}", branch + 1)
        for index in range(branch_count) for branch in range(2)
    ] + [
        (f"target_{index}_{branch}", f"arm_{index}_{branch}", f"target_{index}", branch + 1)
        for index in range(branch_count) for branch in range(2)
    ])
    return terminals, rows


def _case_matrix():
    yield "chain", ["network.a", "network.z"], _graph([
        ("a_x", "a", "x", 1), ("x_y", "x", "y", 1), ("y_w", "y", "w", 1), ("w_z", "w", "z", 1),
    ]), dict([_oracle("a_x x_y y_w w_z", "x", "y", "w")])
    yield "shared hub", ["network.a", "network.b", "network.c"], _graph([
        ("a_h", "a", "hub", 1), ("b_h", "b", "hub", 1),
        ("c_p", "c", "spur", 1), ("p_h", "spur", "hub", 1),
    ]), dict([_oracle("a_h b_h c_p p_h", "hub", "spur")])
    yield "four branches", ["network.a", "network.b", "network.c", "network.d"], _graph([
        ("a_h", "a", "hub", 1), ("b_l", "b", "left", 1), ("c_l", "c", "left", 1),
        ("l_h", "left", "hub", 1), ("d_r", "d", "right", 1), ("r_h", "right", "hub", 1),
    ]), dict([_oracle("a_h b_l c_l l_h d_r r_h", "hub", "left", "right")])

    composite = _graph([
        ("assigned", "event", "direct", 1), ("direct_site", "direct", "site", 1),
        ("fallback", "event", "secondary", 1), ("secondary_site", "secondary", "site", 1),
    ])
    composite.append(edge("assigned", "network.event", "network.direct", "tenant", "tenant", position=2))
    yield "role and composite key", ["network.event", "network.site"], composite, dict([
        _oracle("assigned direct_site", "direct"),
        _oracle("fallback secondary_site", "secondary"),
    ])

    terminals, rows = _independent_arms(2)
    yield "independent role combinations", terminals, rows, dict([
        _oracle("root_0_0 target_0_0 root_1_0 target_1_0", "arm_0_0", "arm_1_0"),
        _oracle("root_0_0 target_0_0 root_1_1 target_1_1", "arm_0_0", "arm_1_1"),
        _oracle("root_0_1 target_0_1 root_1_0 target_1_0", "arm_0_1", "arm_1_0"),
        _oracle("root_0_1 target_0_1 root_1_1 target_1_1", "arm_0_1", "arm_1_1"),
    ])


def _assert_bridge_slots(test, actual, expected):
    test.assertEqual(actual["status"], "ok")
    test.assertFalse(actual["alternatives_truncated"])
    paths = {frozenset(item["relation_key"] for item in plan["edges"]): plan for plan in actual["paths"]}
    test.assertEqual(paths.keys(), expected.keys())
    count = 0
    for roles, bridge_tables in expected.items():
        recovered = frozenset(paths[roles]["bridge_tables"])
        test.assertEqual(recovered, bridge_tables)
        count += len(recovered)
    return count, sum(map(len, expected.values()))


def _terminal_role_fixture():
    entry, account, area, history = (f"network.{name}" for name in ("events", "accounts", "regions", "account_history"))
    definitions = (
        ("event_account", entry, account, "account_id", "id", ["event account"]),
        ("delivery", entry, area, "delivery_id", "id", ["delivery area", "交付区域"]),
        ("residence", account, area, "residence_id", "id", ["resident area", "常住区域"]),
        ("history_account", history, account, "account_id", "id", ["historical account"]),
        ("observation_history", entry, history, "account_id", "account_id", ["history at each observation"]),
        ("snapshot_history", entry, history, "account_id", "account_id", ["reporting snapshot"]),
    )
    rows = [
        {**edge(role, source, target, source_key, target_key, cardinality="many_to_one"),
         "semantic_desc": aliases[0], "role_aliases": aliases}
        for role, source, target, source_key, target_key, aliases in definitions
    ]
    rows[-2]["on_predicates"] = [
        f"{entry}.observed_on >= {history}.valid_from",
        f"({history}.valid_until IS NULL OR {entry}.observed_on < {history}.valid_until)",
    ]
    rows[-1]["snapshot_window"] = {"valid_from": "valid_from", "valid_until": "valid_until"}
    for row in rows[1:3]:
        row["exclusive_group"] = "region_basis"
    for row in rows[-2:]:
        row["requires_target_terminal"] = True
    return sorted([entry, account, area]), history, rows


def _plan_roles(path):
    return frozenset(item["relation_key"] for item in path["edges"])


class BridgeAcceptanceTests(unittest.TestCase):
    def test_recovers_all_hand_oracled_bridge_slots_for_five_topologies(self):
        recovered = expected = 0
        for name, terminals, rows, oracle in _case_matrix():
            with self.subTest(name=name):
                result = join_plan_candidates(terminals, rows)
                found, slots = _assert_bridge_slots(self, result, oracle)
                recovered += found
                expected += slots
                for path in result["paths"]:
                    roles = {item["relation_key"] for item in path["edges"]}
                    self.assertCountEqual(path["edges"], [item for item in rows if item["relation_key"] in roles])
                self.assertEqual(result, join_plan_candidates(terminals, list(reversed(rows))))
        self.assertEqual((recovered, expected), (18, 18))

    def test_independent_variants_are_bounded_and_expose_ordered_truncation(self):
        terminals, rows = _independent_arms(6)
        relation_groups = {item["relation_key"]: [item] for item in rows}
        alternatives = [
            [(f"root_{index}_{branch}", f"target_{index}_{branch}") for branch in range(2)]
            for index in range(6)
        ]
        choices, truncated = _bounded_tree_choices(alternatives, relation_groups)
        costs = [sum(relation_groups[key][0]["weight"] for arm in choice for key in arm) for choice in choices]
        self.assertEqual(len(choices), _MAX_RETURNED_PLANS)
        self.assertEqual(costs, sorted(costs))
        self.assertTrue(truncated)  # Six binary arms yield 64 combinations before the output cap.

        result = join_plan_candidates(terminals, rows)
        self.assertEqual(len(result["paths"]), _MAX_RETURNED_PLANS)
        self.assertTrue(result["ambiguous"])
        self.assertTrue(result["alternatives_truncated"])
        self.assertEqual({len(path["bridge_tables"]) for path in result["paths"]}, {6})
        self.assertEqual(result, join_plan_candidates(terminals, list(reversed(rows))))

    def test_duplicate_routes_do_not_obscure_explicit_terminal_role(self):
        terminals, _, rows = _terminal_role_fixture()
        residence = frozenset({"event_account", "residence"})
        delivery = frozenset({"event_account", "delivery"})
        found = join_plan_candidates(terminals, rows)
        self.assertCountEqual([_plan_roles(path) for path in found["paths"]], [residence, delivery])
        self.assertTrue(found["ambiguous"])
        unconfigured = [{key: value for key, value in row.items()
                         if key not in {"exclusive_group", "requires_target_terminal"}} for row in rows]
        self.assertEqual(len(join_plan_candidates(terminals, unconfigured)["paths"]), 5)

        # This exercises only the graph's interpretation of a local planner result.
        graph = AnalyticsGraph(model=None, catalog=None, schema=None, probes=None, executor=None, results=None)
        for question, expected in (
            ("Total measured usage by resident–area", residence),
            ("按常住区域统计用量", residence),
            ("Total measured usage by delivery area", delivery),
        ):
            with self.subTest(question=question):
                found = join_plan_candidates(terminals, rows)
                state = {"request": {"question": question}, "evidence": initial_evidence()}
                updates = {"evidence": state["evidence"]}
                graph.record_path_choices(found, state, updates)
                self.assertFalse(found["ambiguous"])
                [selected] = found["paths"]
                self.assertEqual(_plan_roles(selected), expected)
                self.assertFalse(selected["bridge_tables"])
                [intent] = updates["evidence"]["relationship_intents"].values()
                self.assertEqual(intent["path_id"], selected["path_id"])

    def test_requested_history_endpoint_keeps_its_dated_relationship_roles(self):
        terminals, history, rows = _terminal_role_fixture()
        found = join_plan_candidates(sorted([*terminals, history]), rows)
        self.assertEqual(found["status"], "ok")
        self.assertTrue(all(history in path["tables"] and history not in path["bridge_tables"] for path in found["paths"]))
        visible_roles = set().union(*(_plan_roles(path) for path in found["paths"]))
        self.assertTrue({"observation_history", "snapshot_history"} <= visible_roles)

    def test_contract_cannot_combine_exclusive_roles_from_separate_searches(self):
        terminals, _, rows = _terminal_role_fixture()
        first, second = rows[1:3]
        evidence = initial_evidence()
        evidence["join_paths"] = [{"path_id": edge["relation_key"], "edges": [edge]} for edge in (first, second)]
        evidence["unlocked_columns"] = {
            table: {row[f"{side}_col"]: "PUBLIC"
                    for row in (first, second) for side in ("src", "dst") if row[f"{side}_table"] == table}
            for table in terminals
        }
        contract = {"metric_ref": None, "calculation_type": "other", "grain": "event",
                    "numerator": None, "time_anchor": None, "point_in_time_rule": None, "cohort_filters": []}
        edges = [{key: edge[key] for key in JoinEdge.model_fields} for edge in (first, second)]
        authorize_contract(evidence, SemanticContract.model_validate({**contract, "join_path": edges[:1]}))
        with self.assertRaisesRegex(AgentError, "exclusive group"):
            authorize_contract(evidence, SemanticContract.model_validate({**contract, "join_path": edges}))


def _pg_manifest():
    definitions = (
        ("assigned", "network.a", "network.hub", "link_id"),
        ("backup", "network.a", "network.hub", "backup_id"),
        ("branch_b", "network.b", "network.hub", "link_id"),
        ("branch_c", "network.c", "network.spur", "link_id"),
        ("branch_d", "network.d", "network.hub", "link_id"),
        ("spur_hub", "network.spur", "network.hub", "link_id"),
        ("restricted_a", "network.a", "restricted.hub", "link_id"),
        ("restricted_b", "network.b", "restricted.hub", "link_id"),
    )
    tables = sorted({name for _, source, target, _ in definitions for name in (source, target)})
    return CatalogManifest.model_validate({
        "domains": [{
            "domain_id": "network", "domain_name_zh": "网络", "domain_name_en": "Network",
            "description": "Synthetic bridge topology", "acl_roles": ["analyst", "steward"],
        }],
        "tables": [{
            "table_name": name, "domain_id": "network", "summary": name, "grain": "one object",
            "default_column_security": "PUBLIC",
            "acl_roles": ["steward"] if name.startswith("restricted.") else ["analyst", "steward"],
        } for name in tables],
        "relationships": [{
            "relation_key": role, "src_table": source, "dst_table": target,
            "column_pairs": [["tenant", "tenant"], [field, "id"]],
            "semantic_desc": role, "role_aliases": [role],
            "acl_roles": ["analyst", "steward"], "cardinality": "many_to_one",
        } for role, source, target, field in definitions],
    })


@unittest.skipUnless(_TEST_DSN, "set EDA_TEST_POSTGRES_DSN to a dedicated PostgreSQL test cluster")
class PostgresBridgeAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_routes_preserve_all_authorized_bridges_and_remove_partial_keys(self):
        admin = await asyncpg.connect(_TEST_DSN)
        self.addAsyncCleanup(admin.close)
        name = f"eda_bridge_{uuid4().hex}"
        await admin.execute(f'CREATE DATABASE "{name}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{name}" WITH (FORCE)')
        dsn = make_url(_TEST_DSN).set(database=name).render_as_string(hide_password=False)
        fixture = await asyncpg.connect(dsn)
        manifest = _pg_manifest()
        try:
            for migration in sorted(_MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
                await fixture.execute(migration.read_text())
            await fixture.execute("CREATE SCHEMA network; CREATE SCHEMA restricted")
            for table in manifest.tables:
                await fixture.execute(f"""
                    CREATE TABLE {table.table_name} (
                        tenant bigint, id bigint, link_id bigint, backup_id bigint,
                        PRIMARY KEY (tenant, id)
                    )
                """)
            await fixture.execute("""
                ALTER TABLE network.a ADD FOREIGN KEY (tenant, link_id) REFERENCES network.hub (tenant, id)
            """)
        finally:
            await fixture.close()
        engine = create_metadata_engine(dsn)
        self.addAsyncCleanup(engine.dispose)
        await refresh_catalog(engine, engine, manifest, embedder=None)
        catalog = Catalog(engine, None)
        analyst = SimpleNamespace(roles=["analyst"], locale="en-US")
        steward = SimpleNamespace(roles=["analyst", "steward"], locale="en-US")
        totals = []
        names = ["network.a", "network.b", "network.c", "network.d"]

        def expected(path, *bridges):
            return frozenset(f"logical:{role}" for role in path.split()), frozenset(bridges)

        visible = await catalog.find_join_paths(analyst, names)
        totals.append(_assert_bridge_slots(self, visible, dict([
            expected("assigned branch_b branch_c branch_d spur_hub", "network.hub", "network.spur"),
            expected("backup branch_b branch_c branch_d spur_hub", "network.hub", "network.spur"),
        ])))
        self.assertTrue(all(
            {edge["position"] for edge in path["edges"] if edge["relation_key"] == role} == {1, 2}
            for path in visible["paths"] for role in {edge["relation_key"] for edge in path["edges"]}
        ))

        pair = ["network.a", "network.b"]
        denied = await catalog.find_join_paths(analyst, [pair[0], "restricted.hub"])
        self.assertEqual(denied, {"status": "unavailable", "paths": [], "ambiguous": False})
        restricted = await catalog.find_join_paths(steward, pair)
        totals.append(_assert_bridge_slots(self, restricted, dict([
            expected("assigned branch_b", "network.hub"),
            expected("backup branch_b", "network.hub"),
            expected("restricted_a restricted_b", "restricted.hub"),
        ])))

        async with engine.begin() as connection:
            await connection.execute(text("""
                UPDATE public.meta_columns SET security_level = 'FORBIDDEN'
                WHERE table_name = 'network.a' AND column_name = 'backup_id'
            """))
        filtered = await catalog.find_join_paths(analyst, names)
        totals.append(_assert_bridge_slots(self, filtered, dict([
            expected("assigned branch_b branch_c branch_d spur_hub", "network.hub", "network.spur"),
        ])))
        self.assertEqual(tuple(map(sum, zip(*totals))), (9, 9))

        async with engine.begin() as connection:
            await connection.execute(text("""
                UPDATE public.meta_tables SET acl_roles = ARRAY['steward']
                WHERE table_name = 'network.spur'
            """))
        self.assertEqual(await catalog.find_join_paths(analyst, names),
                         {"status": "unconnected", "paths": [], "ambiguous": False})
