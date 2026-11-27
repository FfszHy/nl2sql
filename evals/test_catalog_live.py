"""Opt-in PostgreSQL catalog integration with a disposable database.

EDA_TEST_POSTGRES_DSN must point at a test cluster whose role can create
databases and enable pgvector and pg_trgm. Embeddings use an HTTP mock.
"""

import json
import os
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import httpx
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.core.grounding import matches_metric_intent
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine
from app.retrieval.embedder import DIMENSIONS, EmbeddingError, TextEmbedder, vector_parameter
from app.tools.discovery import Catalog
from app.tools.schema import SchemaTools


_TEST_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
_EMBEDDING_URL = "https://catalog-provider.example/v1"
_EMBEDDING_MODEL = "catalog-fixture"
_STRUCTURAL_FIELDS = {"id", "hub_id", "hub_region", "customer_city_id", "ordered_at"}
_WIDE_SCENARIOS = {
    "return": {
        "questions": ("follow-up cadence", "复访节奏"),
        "lexical_fields": (
            "touch_count", "renewal_intent", "last_seen_at", "message_clicks", "notification_opens",
            "reminder_delay", "channel_preference", "second_visit_at", "response_slot", "account_age", "usage_delta",
        ),
        "semantic_fields": (
            "active_weeks", "inactivity_streak", "return_probability", "retained_units", "session_gap_median",
            "membership_window", "engagement_band", "activation_lag", "outreach_depth", "visit_span", "frequency_index",
        ),
    },
    "fulfillment": {
        "questions": ("dispatch compliance", "分拨合规"),
        "lexical_fields": (
            "safety_check", "route_deviation", "destination_scan", "operator_shift", "load_verification",
            "container_grade", "carrier_license", "shipment_class", "protocol_version", "receipt_offset", "gate_access",
        ),
        "semantic_fields": (
            "outbound_notice", "incident_probability", "yard_dwell_time", "depot_capacity", "dock_clearance",
            "weather_adjustment", "handover_window", "packaging_quality", "manifest_lag", "queue_density", "arrival_risk",
        ),
    },
}
_RELATION_CONDITIONS = [
    "sales.orders.ordered_at >= sales.hub.active_from",
    "sales.hub.active_until IS NULL OR sales.orders.ordered_at < sales.hub.active_until",
]


def _reclassified_fields(scenario):
    return tuple(f"{scenario}_restricted_{index}" for index in range(6))


def _wide_policies():
    profiles = {}
    for scenario, fixture in _WIDE_SCENARIOS.items():
        vocabulary = " ".join(fixture["questions"])
        profiles.update({name: {"security_level": "PUBLIC", "aliases": vocabulary}
                         for name in fixture["lexical_fields"]})
        profiles.update({name: {"security_level": "PUBLIC", "comment": f"embedding cue {scenario} related"}
                         for name in fixture["semantic_fields"]})
        profiles.update({name: {"security_level": "PUBLIC", "comment": f"embedding cue {scenario} exact",
                                "aliases": vocabulary}
                         for name in _reclassified_fields(scenario)})
    return profiles


def _declared(name, summary, *, roles=("analyst",), **fields):
    return {
        "table_name": name, "domain_id": "catalog", "summary": summary,
        "grain": "row", "acl_roles": list(roles), "default_column_security": "PUBLIC",
        **fields,
    }


def _manifest():
    return CatalogManifest.model_validate({
        "domains": [{
            "domain_id": "catalog", "domain_name_zh": "交易", "domain_name_en": "Sales",
            "description": "Sales data", "acl_roles": ["analyst", "finance"],
        }],
        "clusters": [{
            "cluster_id": "sales", "domain_id": "catalog", "cluster_name": "订单",
            "description": "Order sources", "acl_roles": ["analyst"],
            "core_tables": ["sales.orders", "restricted.orders"],
        }],
        "tables": [
            _declared("sales.orders", "复购率 customer order", time_partition_col="ordered_at", columns={
                "private_note": {"security_level": "PII", "comment": "sensitive descriptive example"},
                "internal_code": {"security_level": "FORBIDDEN", "comment": "never embed forbidden metadata",
                                  "aliases": "follow-up cadence 复访节奏 dispatch compliance 分拨合规"},
                "repurchase_flag": {"security_level": "PUBLIC", "is_enum_like": True},
                **_wide_policies(),
            }),
            _declared("sales.hub", "store bridge"),
            _declared("geo.city", "sales city"),
            _declared("restricted.orders", "复购率 restricted order", roles=("finance",), columns={
                "confidential_signal": {"security_level": "PUBLIC", "comment": "embedding cue return exact",
                                        "aliases": "follow-up cadence 复访节奏"},
            }),
            _declared("restricted.hub", "secret path", roles=("finance",)),
            *[_declared(f"aux.aux_{i}", "Archived batch inventory") for i in range(995)],
        ],
        "knowledge": [
            {
                "asset_id": "metric.repurchase", "asset_type": "METRIC", "title": "复购率",
                "summary": "复购率", "content": "returning customers / paying customers",
                "acl_roles": ["analyst"], "anchor_tables": ["sales.orders"],
                "required_filters": ["sales.orders.id > 0"],
                "intent_aliases": ["customer recurrence index", "重复购买比率"],
                "intent_patterns": [
                    {"all_of": ["Recurrence Telemetry", "second cohort"], "none_of": ["ultramarineoverride"]},
                    {"all_of": ["资源体征"]},
                ],
                "calculation": {
                    "calculation_type": "ratio", "numerator": "SUM(sales.orders.repurchase_flag)",
                    "denominator": "COUNT(sales.orders.id)",
                    "population_keys": [{"table_name": '"sales"."orders"', "column_name": "id"}],
                },
                "source_policies": [{
                    "table_name": '"sales"."orders"', "required_filters": ["sales.orders.ordered_at IS NOT NULL"],
                    "aggregate_by": ["id"], "join_type": "LEFT",
                }],
            },
            {
                "asset_id": "doc.hidden", "asset_type": "DOC", "title": "复购率",
                "content": "restricted content", "acl_roles": ["analyst"],
                "anchor_tables": ["restricted.orders"],
            },
            {
                "asset_id": "metric.hidden", "asset_type": "METRIC", "title": "Restricted recurrence",
                "content": "Restricted metric", "acl_roles": ["analyst"],
                "anchor_tables": ["restricted.orders"], "intent_aliases": ["customer recurrence index"],
            },
            {
                "asset_id": "metric.inventory", "asset_type": "METRIC", "title": "Closing inventory balance",
                "content": "Closing inventory balance", "acl_roles": ["analyst"],
                "anchor_tables": ["sales.orders"],
            },
        ],
        "relationships": [{
            "relation_key": "active_hub", "src_table": "sales.orders", "dst_table": "sales.hub",
            "column_pairs": [["hub_id", "id"], ["hub_region", "region"]],
            "semantic_desc": "Pickup hub active when the order was submitted",
            "acl_roles": ["analyst"], "on_predicates": _RELATION_CONDITIONS,
            "cardinality": "many_to_one",
            "role_aliases": ["order pickup hub", "订单取货分拨中心"],
            "snapshot_window": {"valid_from": "active_from", "valid_until": "active_until"},
        }, {
            "relation_key": "hub_city", "src_table": "sales.hub", "dst_table": "geo.city",
            "column_pairs": [["city_id", "id"]], "semantic_desc": "City registered at snapshot date",
            "acl_roles": ["analyst"], "cardinality": "many_to_one",
            "snapshot_window": {"valid_from": "registered_from", "valid_until": "registered_until"},
        }],
        "enums": [{
            "table_name": "sales.orders", "column_name": "repurchase_flag",
            "scope_invariant": True, "enum_values": [0, 1],
        }],
    })


async def _create_fixture(dsn):
    connection = await asyncpg.connect(dsn)
    try:
        for name in (
            "001_metadata.sql", "003_metric_filters.sql", "004_relationship_on_predicates.sql",
            "005_relationship_cardinality.sql", "006_metric_source_policies.sql",
            "007_intent_aliases.sql", "008_metric_calculation.sql", "009_relationship_snapshot_window.sql",
            "010_metric_population_keys.sql", "011_embedding_provenance.sql", "013_metric_intent_patterns.sql",
            "014_relationship_applicability.sql",
        ):
            await connection.execute((_MIGRATIONS / name).read_text())
        named = _wide_policies()
        # Eight base columns, including one forbidden column, plus the late-position targets.
        extra = ",".join([*(f"col_{i} integer" for i in range(301 - 8 - len(named))),
                          *(f"{column} integer" for column in named)])
        await connection.execute(f"""
            CREATE SCHEMA sales;
            CREATE SCHEMA geo;
            CREATE SCHEMA restricted;
            CREATE SCHEMA aux;
            CREATE TABLE geo.city (id bigint PRIMARY KEY, registered_from date, registered_until date);
            CREATE TABLE sales.hub (
                id bigint, region bigint, city_id bigint REFERENCES geo.city,
                active_from date, active_until date, PRIMARY KEY (id, region)
            );
            CREATE TABLE sales.orders (
                id bigint PRIMARY KEY, hub_id bigint, hub_region bigint, customer_city_id bigint REFERENCES geo.city,
                ordered_at timestamp, repurchase_flag integer, private_note text, internal_code text,
                {extra},
                FOREIGN KEY (hub_id, hub_region) REFERENCES sales.hub
            );
            CREATE TABLE restricted.orders (id bigint PRIMARY KEY, confidential_signal integer);
            CREATE TABLE restricted.hub (id bigint REFERENCES geo.city);
            ALTER TABLE sales.orders ADD CONSTRAINT order_secret_route FOREIGN KEY (id) REFERENCES restricted.orders;
        """)
        await connection.execute(
            "".join(f"CREATE TABLE aux.aux_{i} (id bigint PRIMARY KEY);" for i in range(995))
        )
        await connection.execute("ANALYZE sales.orders")
    finally:
        await connection.close()


@unittest.skipUnless(_TEST_DSN, "set EDA_TEST_POSTGRES_DSN to a dedicated PostgreSQL test cluster")
class LiveCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        admin = await asyncpg.connect(_TEST_DSN)
        self.addAsyncCleanup(admin.close)
        name = f"eda_catalog_{uuid.uuid4().hex}"
        await admin.execute(f'CREATE DATABASE "{name}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{name}" WITH (FORCE)')
        dsn = make_url(_TEST_DSN).set(database=name).render_as_string(hide_password=False)
        await _create_fixture(dsn)
        self.engine = create_metadata_engine(dsn)
        self.addAsyncCleanup(self.engine.dispose)

    async def test_original_question_prioritizes_visible_published_metric_before_result_limit(self):
        declared = _manifest().model_dump()
        hidden_only_alias = "restricted recurrence measure"
        hidden = next(asset for asset in declared["knowledge"] if asset["asset_id"] == "metric.hidden")
        hidden["intent_aliases"].append(hidden_only_alias)
        declared["knowledge"].extend({
            "asset_id": f"metric.telemetry_copy_{index}", "asset_type": "METRIC", "title": f"Telemetry copy {index}",
            "content": "Duplicate synthetic metric", "intent_aliases": ["inventory reconciliation cohort"],
            "anchor_tables": ["sales.orders"], "acl_roles": ["analyst"],
        } for index in range(31))
        manifest = CatalogManifest.model_validate(declared)
        await refresh_catalog(self.engine, self.engine, manifest, embedder=None)
        catalog = Catalog(self.engine, None)
        analyst = SimpleNamespace(roles=["analyst"], locale="en-US")
        unrelated_search = "Closing inventory balance"
        legacy = await catalog.search_assets(analyst, unrelated_search, scope="metrics_and_docs", limit=1)
        [ordinary] = legacy["assets"]
        self.assertEqual(ordinary["asset_id"], "metric.inventory")
        self.assertNotIn("matches_original_question", ordinary)

        for original, scope in (
            ("What is the customer recurrence index?", "all"),
            ("Recurrence telemetry for the second cohort", "metrics_and_docs"),
        ):
            with self.subTest(original=original):
                result = await catalog.search_assets(analyst, unrelated_search, scope=scope, limit=1,
                                                     original_question=original)
                [metric] = result["assets"]
                self.assertEqual(metric["asset_id"], "metric.repurchase")
                self.assertEqual(metric["kind"], "METRIC")
                self.assertIs(metric["matches_original_question"], True)
                self.assertTrue(metric["version"])
                self.assertFalse({"intent_aliases", "intent_patterns", "calculation", "content",
                                  "required_filters", "source_policies", "time_field"} & metric.keys())

        for original in ("Recurrence telemetry for the second cohort ultramarineoverride", hidden_only_alias):
            below_limit = await catalog.search_assets(analyst, unrelated_search, scope="metrics_and_docs", limit=1,
                                                      original_question=original)
            self.assertEqual([row["asset_id"] for row in below_limit["assets"]], [ordinary["asset_id"]])

        tables = await catalog.search_assets(analyst, "store bridge", scope="tables", limit=1,
                                             original_question="customer recurrence index")
        [table] = tables["assets"]
        self.assertEqual((table["kind"], table["asset_id"]), ("TABLE", "sales.hub"))
        self.assertNotIn("matches_original_question", table)

        finance_analyst = SimpleNamespace(roles=["analyst", "finance"], locale="en-US")
        authorized = await catalog.search_assets(finance_analyst, unrelated_search, scope="metrics_and_docs", limit=1,
                                                 original_question=hidden_only_alias)
        [restricted] = authorized["assets"]
        self.assertEqual(restricted["asset_id"], "metric.hidden")
        self.assertIs(restricted["matches_original_question"], True)
        limited = await catalog.search_assets(finance_analyst, unrelated_search, scope="metrics_and_docs", limit=1,
                                              original_question="customer recurrence index")
        [first] = limited["assets"]
        [additional] = limited["additional_metric_candidates"]
        self.assertEqual({first["asset_id"], additional["asset_id"]}, {"metric.repurchase", "metric.hidden"})
        self.assertEqual(set(additional), {"asset_id", "version"})
        self.assertNotIn("metric_candidates_truncated", limited)

        overflow = await catalog.search_assets(analyst, "store bridge", scope="metrics_and_docs", limit=1,
                                               original_question="inventory reconciliation cohort")
        self.assertTrue(overflow["metric_candidates_truncated"])
        self.assertEqual(len(overflow["assets"]), 1)
        self.assertEqual(len(overflow["additional_metric_candidates"]), 29)

    async def test_bilingual_wide_table_recall_covers_three_lanes_and_scope(self):
        def provider(request):
            rows = []
            for index, value in enumerate(json.loads(request.content)["input"]):
                self.assertNotIn("never embed forbidden metadata", value)
                self.assertNotIn("sensitive descriptive example", value)
                vector = [0.0] * DIMENSIONS
                for direction, (scenario, fixture) in enumerate(_WIDE_SCENARIOS.items(), start=1):
                    if value in fixture["questions"] or f"embedding cue {scenario} exact" in value:
                        vector[direction] = 1
                        break
                    if f"embedding cue {scenario} related" in value:
                        vector[direction] = 1
                        vector[-1] = 0.1
                        break
                else:
                    vector[0] = 1
                rows.append({"index": index, "embedding": vector})
            return httpx.Response(200, json={"data": rows})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            embedder = TextEmbedder("mock-key", _EMBEDDING_URL, _EMBEDDING_MODEL, client=client)
            await refresh_catalog(self.engine, self.engine, _manifest(), embedder)
            analyst = SimpleNamespace(roles=["analyst"], locale="zh-CN")
            finance = SimpleNamespace(roles=["finance"], locale="en-US")
            schema = SchemaTools(self.engine, embedder)
            lexical_schema = SchemaTools(self.engine, None)
            reclassified = [name for scenario in _WIDE_SCENARIOS for name in _reclassified_fields(scenario)]
            async with self.engine.begin() as connection:
                # Reclassifying previously indexed fields must not let their stale ranks displace PUBLIC targets.
                await connection.execute(text("""
                    UPDATE public.meta_columns SET security_level = 'PII'
                    WHERE table_name = 'sales.orders' AND column_name = ANY(CAST(:names AS text[]))
                """), {"names": reclassified})
                stale = await connection.scalar(text("""
                    SELECT count(*) FROM public.meta_columns
                    WHERE table_name = 'sales.orders' AND security_level = 'PII' AND col_vec IS NOT NULL
                """))
                self.assertEqual(stale, len(reclassified))

            self.assertEqual(await schema.inspect_table_schema(analyst, "restricted.orders", "复访节奏"),
                             {"status": "unavailable", "columns": []})
            authorized = await schema.inspect_table_schema(finance, "restricted.orders", "follow-up cadence")
            self.assertIn("confidential_signal", {column["column_name"] for column in authorized["columns"]})

            for scenario, fixture in _WIDE_SCENARIOS.items():
                lexical = set(fixture["lexical_fields"])
                semantic = set(fixture["semantic_fields"])
                expected = _STRUCTURAL_FIELDS | lexical | semantic
                for query in fixture["questions"]:
                    with self.subTest(scenario=scenario, query=query):
                        result = await schema.inspect_table_schema(analyst, "sales.orders", query)
                        disclosed = {column["column_name"] for column in result["columns"]}
                        self.assertEqual(result["visible_column_count"], 300)
                        self.assertTrue(25 <= len(disclosed) <= 35 and result["is_partial"])
                        self.assertEqual(result["retrieval_mode"], "hybrid")
                        self.assertGreater(len(expected & disclosed) / len(expected), 0.95,
                                           f"{len(expected & disclosed)}/{len(expected)} targets recalled")
                        self.assertFalse(disclosed & {"internal_code", "confidential_signal", *reclassified})

                        lexical_only = await lexical_schema.inspect_table_schema(analyst, "sales.orders", query)
                        lexical_columns = {column["column_name"] for column in lexical_only["columns"]}
                        self.assertTrue(_STRUCTURAL_FIELDS | lexical <= lexical_columns)
                        self.assertFalse(semantic & lexical_columns)
                        vector_only = await schema.inspect_table_schema(analyst, "sales.orders", query, ["zyxwvunfillable"])
                        vector_columns = {column["column_name"] for column in vector_only["columns"]}
                        self.assertTrue(_STRUCTURAL_FIELDS | semantic <= vector_columns)
                        self.assertFalse(lexical & vector_columns)

            # Fill the wide table's budget with 20 structural fields and fifteen exact vector neighbors.
            structural = _STRUCTURAL_FIELDS | {f"col_{index}" for index in range(60, 75)}
            neighbors = {f"col_{index}" for index in range(15)}
            vector = [0.0, 1.0, *([0.0] * (DIMENSIONS - 2))]
            async with self.engine.begin() as connection:
                await connection.execute(text("""
                    UPDATE public.meta_columns SET is_fk = true
                    WHERE table_name = 'sales.orders' AND column_name = ANY(CAST(:names AS text[]))
                """), {"names": list(structural - _STRUCTURAL_FIELDS)})
                await connection.execute(text("""
                    UPDATE public.meta_columns SET col_vec = CAST(:vector AS vector)
                    WHERE table_name = 'sales.orders' AND column_name = ANY(CAST(:names AS text[]))
                """), {"names": list(neighbors), "vector": vector_parameter(vector)})

            explicit = await schema.inspect_table_schema(
                analyst, "sales.orders", "复访节奏", ["RENEWAL_INTENT", "internal_code", reclassified[0]],
            )
            names = {column["column_name"] for column in explicit["columns"]}
            self.assertEqual(explicit["retrieval_mode"], "hybrid")
            self.assertEqual(explicit["visible_column_count"], 300)
            self.assertEqual(len(names), 35)
            self.assertTrue(structural | {"renewal_intent"} <= names)
            self.assertEqual(len(names & neighbors), 14)
            self.assertFalse(names & {"internal_code", reclassified[0]})

    async def test_publish_search_disclose_and_join_against_real_postgresql(self):
        batches = []
        metric_documents = []

        def provider(request):
            payload = json.loads(request.content)
            batches.append(len(payload["input"]))
            rows = []
            for index, value in enumerate(payload["input"]):
                if "returning customers / paying customers" in value:
                    metric_documents.append(value)
                targeted = "复购" in value or "repurchase" in value.lower()
                vector = ([1, 0] if targeted else [0, 1]) + [0] * 1022
                rows.append({"index": index, "embedding": vector})
            return httpx.Response(200, json={"data": rows})

        manifest = _manifest()
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            embedder = TextEmbedder("mock-key", _EMBEDDING_URL, _EMBEDDING_MODEL, client=client)
            counts = await refresh_catalog(self.engine, self.engine, manifest, embedder)
            self.assertEqual(counts["meta_tables"], 1000)
            self.assertEqual(max(batches), 10)
            catalog = Catalog(self.engine, embedder)
            schema = SchemaTools(self.engine, embedder)
            analyst = SimpleNamespace(roles=["analyst"], locale="zh-CN")

            clustered = await catalog.list_domains_and_clusters(analyst, "catalog")
            self.assertEqual(clustered["clusters"][0]["core_tables"], ["sales.orders"])
            for query in ("复购率", "repurchase rate"):
                result = await catalog.search_assets(analyst, query, limit=8, original_question="customer recurrence index")
                self.assertEqual(result["retrieval_mode"], "hybrid")
                self.assertLess(len(result["assets"]), 10)
                assets = {item["asset_id"] for item in result["assets"]}
                self.assertTrue({"sales.orders", "metric.repurchase"} <= assets)
                self.assertFalse({"restricted.orders", "doc.hidden", "metric.hidden"} & assets)
                metric_summary = next(item for item in result["assets"] if item["asset_id"] == "metric.repurchase")
                self.assertIs(metric_summary["matches_original_question"], True)

            lexical = await Catalog(self.engine, None).search_assets(analyst, "customer recurrence index")
            self.assertIn("metric.repurchase", [item["asset_id"] for item in lexical["assets"]])
            self.assertNotIn("metric.hidden", [item["asset_id"] for item in lexical["assets"]])
            [metric_document] = metric_documents
            self.assertIn("recurrence telemetry", metric_document)
            self.assertIn("资源体征", metric_document)
            self.assertNotIn("ultramarineoverride", metric_document)
            lexical_catalog = Catalog(self.engine, None)
            positive = await lexical_catalog.search_assets(analyst, "telemetry")
            self.assertIn("metric.repurchase", [item["asset_id"] for item in positive["assets"]])
            exclusion = await lexical_catalog.search_assets(analyst, "ultramarineoverride")
            self.assertNotIn("metric.repurchase", [item["asset_id"] for item in exclusion["assets"]])

            documents = await schema.read_knowledge_doc(analyst, ["metric.repurchase", "doc.hidden", "metric.hidden"])
            self.assertEqual([item["asset_id"] for item in documents["assets"]], ["metric.repurchase"])
            self.assertEqual(documents["assets"][0]["intent_aliases"], ["customer recurrence index", "重复购买比率"])
            self.assertEqual(documents["assets"][0]["intent_patterns"], [
                {"all_of": ["recurrence telemetry", "second cohort"], "none_of": ["ultramarineoverride"]},
                {"all_of": ["资源体征"], "none_of": []},
            ])
            metric = documents["assets"][0]
            self.assertTrue(matches_metric_intent("Recurrence telemetry for the second cohort", metric))
            self.assertFalse(matches_metric_intent("Recurrence telemetry for the second cohort ultramarineoverride", metric))

            search_query = "复购率"
            legacy = await lexical_catalog.search_assets(analyst, search_query, limit=8)
            legacy_assets = {item["asset_id"]: item for item in legacy["assets"]}
            self.assertIn("sales.orders", legacy_assets)
            self.assertNotIn("version", legacy_assets["metric.repurchase"])
            self.assertNotIn("matches_original_question", legacy_assets["metric.repurchase"])
            for question, expected in (
                ("customer recurrence index", True),
                ("Recurrence telemetry for the second cohort", True),
                ("Recurrence telemetry for the second cohort ultramarineoverride", False),
            ):
                with self.subTest(question=question):
                    enriched = await lexical_catalog.search_assets(
                        analyst, search_query, limit=8, original_question=question,
                    )
                    expected_assets = [
                        {**item, "version": metric["version"], "matches_original_question": expected}
                        if item["asset_id"] == "metric.repurchase" else item for item in legacy["assets"]
                    ]
                    if expected:
                        expected_assets.sort(key=lambda item: item.get("matches_original_question") is not True)
                    self.assertEqual(enriched, {**legacy, "assets": expected_assets})
                    self.assertFalse({"restricted.orders", "doc.hidden", "metric.hidden"} & {
                        item["asset_id"] for item in enriched["assets"]
                    })

            finance_analyst = SimpleNamespace(roles=["analyst", "finance"], locale="zh-CN")
            scoped = await lexical_catalog.search_assets(
                finance_analyst, "customer recurrence index", original_question="customer recurrence index",
            )
            formerly_hidden = next(item for item in scoped["assets"] if item["asset_id"] == "metric.hidden")
            self.assertIs(formerly_hidden["matches_original_question"], True)
            self.assertFalse({"intent_aliases", "intent_patterns", "calculation", "content"} & formerly_hidden.keys())
            inventory = await lexical_catalog.search_assets(
                analyst, "Closing inventory balance", original_question="Closing inventory balance",
            )
            unconstrained = next(item for item in inventory["assets"] if item["asset_id"] == "metric.inventory")
            self.assertIsNone(unconstrained["matches_original_question"])
            for asset_id, invalid in (
                ("metric.repurchase", "not an array"), ("metric.repurchase", {}),
                ("metric.repurchase", [[{"all_of": ["term"]}]]), ("metric.repurchase", [{}]),
                ("metric.repurchase", [{"all_of": []}]), ("metric.repurchase", [{"all_of": 1}]),
                ("metric.repurchase", [{"all_of": [None]}]),
                ("metric.repurchase", [{"all_of": ["term"], "unknown": []}]),
                ("metric.repurchase", [{"all_of": ["term"], "none_of": "excluded"}]),
                ("metric.repurchase", [{"all_of": ["term"], "none_of": [["excluded"]]}]),
                ("doc.hidden", [{"all_of": ["term"]}]),
            ):
                with self.subTest(asset_id=asset_id, invalid=invalid), self.assertRaises(IntegrityError):
                    async with self.engine.begin() as connection:
                        await connection.execute(text("""
                            UPDATE public.meta_knowledge_assets SET intent_patterns = CAST(:payload AS jsonb)
                            WHERE asset_id = :asset_id
                        """), {"payload": json.dumps(invalid), "asset_id": asset_id})
            self.assertEqual(documents["assets"][0]["calculation"], {
                "calculation_type": "ratio", "numerator": "SUM(sales.orders.repurchase_flag)",
                "denominator": "COUNT(sales.orders.id)",
                "population_keys": [{"table_name": "sales.orders", "column_name": "id"}],
            })
            for invalid in ([], [{"table_name": "sales.orders", "column_name": None}], [{}] * 13):
                with self.assertRaises(IntegrityError):
                    async with self.engine.begin() as connection:
                        await connection.execute(text("""
                            UPDATE public.meta_knowledge_assets
                            SET calculation = jsonb_set(calculation, '{population_keys}', CAST(:payload AS jsonb))
                            WHERE asset_id = 'metric.repurchase'
                        """), {"payload": json.dumps(invalid)})
            self.assertEqual(documents["assets"][0]["required_filters"], ["sales.orders.id > 0"])
            self.assertEqual(documents["assets"][0]["source_policies"], [{
                "table_name": "sales.orders", "required_filters": ["sales.orders.ordered_at IS NOT NULL"],
                "aggregate_by": ["id"], "join_type": "LEFT",
            }])
            unavailable = await schema.inspect_table_schema(analyst, "restricted.orders")
            self.assertEqual(unavailable, {"status": "unavailable", "columns": []})

            relationships = await catalog.find_join_paths(analyst, ["sales.orders", "geo.city"])
            self.assertTrue(relationships["ambiguous"])
            bridge = next(path for path in relationships["paths"] if path["bridge_tables"] == ["sales.hub"])
            guarded = [edge for edge in bridge["edges"] if edge["dst_table"] == "sales.hub"]
            self.assertEqual(len(guarded), 2)
            for edge in guarded:
                self.assertEqual(edge["on_predicates"], _RELATION_CONDITIONS)
                self.assertEqual(edge["role_aliases"], ["order pickup hub", "订单取货分拨中心"])
                self.assertEqual(edge["snapshot_window"], {"valid_from": "active_from", "valid_until": "active_until"})
                self.assertEqual(edge["on_fields"], [
                    {"table_name": "sales.hub", "column_name": "active_from"},
                    {"table_name": "sales.hub", "column_name": "active_until"},
                    {"table_name": "sales.orders", "column_name": "ordered_at"},
                ])
            ordinary = next(path for path in relationships["paths"] if not path["bridge_tables"])
            self.assertTrue(all(edge["on_predicates"] == edge["on_fields"] == [] for edge in ordinary["edges"]))
            self.assertTrue(all(edge["role_aliases"] == [] for edge in ordinary["edges"]))
            self.assertTrue(all(edge["snapshot_window"] is None for edge in ordinary["edges"]))
            self.assertTrue(all(edge["cardinality"] == "many_to_one" for edge in ordinary["edges"]))
            snapshot = next(edge for edge in bridge["edges"] if edge["dst_table"] == "geo.city")
            self.assertEqual(snapshot["on_predicates"], [])
            self.assertEqual(snapshot["snapshot_window"], {
                "valid_from": "registered_from", "valid_until": "registered_until",
            })
            self.assertEqual(snapshot["on_fields"], [
                {"table_name": "geo.city", "column_name": "registered_from"},
                {"table_name": "geo.city", "column_name": "registered_until"},
            ])
            self.assertTrue(all(
                not table.startswith("restricted.")
                for path in relationships["paths"] for table in path["tables"]
            ))

            initial_count = len(batches)
            other_provider = TextEmbedder("mock-key", "https://other.example/v1", _EMBEDDING_MODEL, client=client)
            fallback = await Catalog(self.engine, other_provider).search_assets(analyst, "复购率")
            self.assertEqual(fallback["retrieval_mode"], "lexical_fallback")
            other_schema = await SchemaTools(self.engine, other_provider).inspect_table_schema(
                analyst, "sales.orders", "复购率",
            )
            self.assertEqual(other_schema["retrieval_mode"], "lexical_fallback")
            self.assertEqual(len(batches), initial_count)
            self.assertIn("sales.orders", {item["asset_id"] for item in fallback["assets"]})

            # Pre-migration catalogs keep their old model label and vectors without verified provenance.
            async with self.engine.begin() as connection:
                await connection.execute(text("UPDATE public.meta_catalog_revision SET embedding_fingerprint = NULL"))
            self.assertEqual((await catalog.search_assets(analyst, "复购率"))["retrieval_mode"], "lexical_fallback")
            self.assertEqual(len(batches), initial_count)
            await refresh_catalog(self.engine, self.engine, manifest, embedder)
            self.assertEqual((await catalog.search_assets(analyst, "复购率"))["retrieval_mode"], "hybrid")

            revision = await catalog.generation()
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(429),
            )) as unavailable_client:
                failed = TextEmbedder("mock-key", _EMBEDDING_URL, _EMBEDDING_MODEL, client=unavailable_client, max_retries=0)
                with self.assertRaises(EmbeddingError):
                    await refresh_catalog(self.engine, self.engine, manifest, failed)
            self.assertEqual(await catalog.generation(), revision)
            self.assertTrue((await catalog.search_assets(analyst, "复购率"))["assets"])

            async with self.engine.begin() as connection:
                await connection.execute(text("""
                    UPDATE public.meta_columns SET security_level = 'PII'
                    WHERE table_name = 'geo.city' AND column_name = 'registered_until'
                """))
            hidden_snapshot = await catalog.find_join_paths(analyst, ["sales.orders", "geo.city"])
            self.assertEqual(len(hidden_snapshot["paths"]), 1)
            self.assertEqual(hidden_snapshot["paths"][0]["bridge_tables"], [])

            async with self.engine.begin() as connection:
                await connection.execute(text("""
                    UPDATE public.meta_columns SET security_level = 'PUBLIC'
                    WHERE table_name = 'geo.city' AND column_name = 'registered_until'
                """))
                await connection.execute(text("""
                    UPDATE public.meta_columns SET security_level = 'PII'
                    WHERE table_name = 'sales.hub' AND column_name = 'active_until'
                """))
            filtered = await catalog.find_join_paths(analyst, ["sales.orders", "geo.city"])
            self.assertEqual(len(filtered["paths"]), 1)
            self.assertEqual(filtered["paths"][0]["bridge_tables"], [])
