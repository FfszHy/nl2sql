import json
import unittest

import httpx
from pydantic import ValidationError

from app.core.errors import AgentError
from app.db.onboarding import (
    CatalogManifest, Knowledge, Relationship, _catalog_rows, _enrich,
    _metric_source_policies, _published_calculation, _published_snapshot_window, _relationship_on_columns,
)
from app.db.pg_pool import canonical_table_name, qualified_table_name
from app.retrieval.embedder import DIMENSIONS, EmbeddingError, TextEmbedder
from app.retrieval.tokenizer import bilingual_tokenize, disjunctive_tsquery
from app.tools.discovery import join_plan_candidates
from app.tools.schema import select_columns


def edge(relation, source, target, src_col="to_id", dst_col="id", *, position=1, weight=1,
         cardinality="unknown"):
    return {
        "relation_key": relation, "position": position, "src_table": source, "dst_table": target,
        "src_col": src_col, "dst_col": dst_col, "join_type": "INNER",
        "weight": weight, "semantic_desc": relation, "cardinality": cardinality,
    }


class CatalogTests(unittest.TestCase):
    def test_ratio_population_keys_are_canonical_and_limited_to_distinct_public_anchors(self):
        table = "sales.orders"
        fields = {
            table: {"order_id": "PUBLIC", "customer_id": "PUBLIC", "email": "PII"},
            "sales.hidden": {"customer_id": "PUBLIC"},
        }
        calculation = {
            "calculation_type": "ratio", "numerator": "COUNT(DISTINCT sales.orders.order_id)",
            "denominator": "COUNT(sales.orders.order_id)",
        }
        customer = {"table_name": table, "column_name": "customer_id"}
        quoted = {**customer, "table_name": '"sales"."orders"'}
        order = {"table_name": table, "column_name": "order_id"}

        def asset(overrides):
            return Knowledge(asset_id="test.ratio", asset_type="METRIC", title="Ratio", content="Ratio",
                             acl_roles=["analyst"], calculation={**calculation, **overrides})

        compiled = _published_calculation(asset({"population_keys": [quoted, order]}), [table], fields)
        self.assertEqual(json.loads(compiled), {**calculation, "population_keys": [customer, order]})
        legacy = _published_calculation(asset({}), [table], fields)
        self.assertEqual(_published_calculation(asset({"population_keys": []}), [table], fields), legacy)
        self.assertNotIn("population_keys", json.loads(legacy))
        for keys in (
            [customer, quoted],
            [{**customer, "column_name": "email"}],
            [{**customer, "table_name": "sales.hidden"}],
            [{**customer, "table_name": "orders"}],
        ):
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                _published_calculation(asset({"population_keys": keys}), [table], fields)
        with self.assertRaisesRegex(ValidationError, "Only a ratio"):
            asset({"calculation_type": "count", "denominator": None, "population_keys": [customer]})
        with self.assertRaises(ValidationError):
            asset({"population_keys": [customer] * 13})

    def test_snapshot_window_requires_distinct_public_destination_date_columns(self):
        source, target = "sales.orders", "crm.history"
        specification = {
            "relation_key": "current_history", "src_table": source, "dst_table": target,
            "column_pairs": [("customer", "customer")], "semantic_desc": "Snapshot",
            "acl_roles": ["analyst"],
        }
        window = {"valid_from": "effective_from", "valid_until": "effective_until"}
        entry = Relationship.model_validate({**specification, "snapshot_window": window})
        public = {"data_type": "date", "security_level": "PUBLIC"}
        columns = {(target, "effective_from"): public, (target, "effective_until"): public}
        self.assertEqual(json.loads(_published_snapshot_window(entry, target, columns)), window)
        self.assertIsNone(_published_snapshot_window(Relationship.model_validate(specification), target, columns))
        for right in ({"data_type": "timestamp", "security_level": "PUBLIC"}, {**public, "security_level": "PII"}, None):
            invalid = {(target, "effective_from"): public, (source, "effective_until"): public}
            if right is not None:
                invalid[target, "effective_until"] = right
            with self.subTest(right=right), self.assertRaisesRegex(ValueError, "PUBLIC destination date"):
                _published_snapshot_window(entry, target, invalid)
        with self.assertRaisesRegex(ValidationError, "distinct date"):
            Relationship.model_validate({
                **specification,
                "snapshot_window": {"valid_from": "effective_from", "valid_until": "effective_from"},
            })

    def test_calculation_requires_an_authorized_numeric_aggregate_and_ratio_denominator(self):
        anchors = ["sales.orders", "sales.refunds"]
        fields = {
            "sales.orders": {"order_id": "PUBLIC", "gross": "PUBLIC", "private_amount": "PII"},
            "sales.refunds": {"amount": "PUBLIC"},
            "sales.hidden": {"amount": "PUBLIC"},
        }

        def asset(calculation=None, kind="METRIC"):
            return Knowledge(asset_id="test.net", asset_type=kind, title="Net", content="Net",
                             acl_roles=["analyst"], calculation=calculation)

        net = {"calculation_type": "other", "numerator": "SUM(sales.orders.gross) - SUM(sales.refunds.amount)"}
        self.assertEqual(json.loads(_published_calculation(asset(net), anchors, fields)), {**net, "denominator": None})
        self.assertIsNone(_published_calculation(asset(), anchors, fields))

        ratio = {
            "calculation_type": "ratio", "numerator": "COUNT(DISTINCT sales.orders.order_id)",
            "denominator": "SUM(sales.orders.gross)",
        }
        self.assertEqual(json.loads(_published_calculation(asset(ratio), anchors, fields)), ratio)
        for formula in (
            "COUNT(*)", "SUM(sales.orders.private_amount)", "SUM(sales.hidden.amount)",
            "SUM(gross)", "sales.orders.gross", "COUNT(sales.orders.order_id) > 0",
            "SUM(sales.orders.gross) OVER ()",
        ):
            with self.subTest(formula=formula), self.assertRaises(ValueError):
                _published_calculation(asset({**net, "numerator": formula}), anchors, fields)
        with self.assertRaisesRegex(ValueError, "declared aggregate"):
            _published_calculation(asset({**net, "calculation_type": "average"}), anchors, fields)
        for invalid in ({**ratio, "denominator": None}, {**net, "denominator": ratio["denominator"]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                asset(invalid)
        with self.assertRaisesRegex(ValidationError, "Only a metric"):
            asset(net, kind="DOC")

    def test_intent_aliases_reject_normalized_duplicates_and_nonmetrics(self):
        relationship = {
            "relation_key": "delivery", "src_table": "sales.orders", "dst_table": "sales.regions",
            "column_pairs": [("region_id", "id")], "semantic_desc": "Delivery",
            "acl_roles": ["analyst"], "role_aliases": ["  delivery   region  ", "收货地区"],
        }
        self.assertEqual(Relationship.model_validate(relationship).role_aliases, ["delivery region", "收货地区"])
        for aliases in (
            ["   "], ["－－"], ["ＡＢＣ", "abc"], ["A\u200bBC"],
            ["ship-to region", "ship‑to region"], ["order's region", "order’s region"],
            ["delivery region"] * 17,
        ):
            with self.subTest(aliases=aliases), self.assertRaises(ValidationError):
                Relationship.model_validate({**relationship, "role_aliases": aliases})

        with self.assertRaisesRegex(ValidationError, "Only a metric"):
            Knowledge(asset_id="alias.doc", asset_type="DOC", title="Doc", content="Doc",
                      acl_roles=["analyst"], intent_aliases=["defined metric"])

    def test_intent_patterns_normalize_terms_and_reject_invalid_shapes(self):
        asset = {"asset_id": "test.metric", "asset_type": "METRIC", "title": "Metric", "content": "Metric",
                 "acl_roles": ["analyst"], "intent_aliases": ["UNALTERED Alias"]}
        original = Knowledge.model_validate(asset)
        self.assertEqual(original.intent_patterns, [])
        configured = Knowledge.model_validate({**asset, "intent_patterns": [
            {"all_of": ["  Ｍｅａｓｕｒｅ\tValue ", "指标"], "none_of": ["One–Off"]},
            {"all_of": ["Second Term"]},
        ]})
        self.assertEqual(configured.intent_aliases, ["UNALTERED Alias"])
        self.assertEqual(configured.model_dump()["intent_patterns"], [
            {"all_of": ["measure value", "指标"], "none_of": ["one off"]},
            {"all_of": ["second term"], "none_of": []},
        ])
        for patterns in (
            [{}], [{"all_of": []}], [{"all_of": [" "]}], [{"all_of": ["---"]}],
            [{"all_of": ["same phrase", "ＳＡＭＥ　ＰＨＲＡＳＥ"]}],
            [{"all_of": ["second-cycle"], "none_of": ["second cycle"]}],
            [{"all_of": ["present"], "none_of": ["ＶＡＬＵＥ", "value"]}],
            [{"all_of": ["hidden\u200bmarker"]}], [{"all_of": ["ﬃ" * 100]}],
            [{"all_of": ["term"], "unknown": True}], [{"all_of": ["term"], "none_of": None}],
            [{"all_of": [f"term-{i}" for i in range(17)]}], [{"all_of": ["term"]}] * 17,
        ):
            with self.subTest(patterns=patterns), self.assertRaises(ValidationError):
                Knowledge.model_validate({**asset, "intent_patterns": patterns})
        for kind in ("DOC", "DIALECT_RULE"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValidationError, "Only a metric"):
                Knowledge.model_validate({**asset, "asset_type": kind, "intent_aliases": [],
                                          "intent_patterns": [{"all_of": ["term"]}]})

    def test_metric_source_policy_is_bounded_to_an_anchored_public_source(self):
        table = "sales.refunds"
        anchors = [table, "sales.orders"]
        fields = {table: {"order_id": "PUBLIC", "approval": "PUBLIC"}, "sales.orders": {"order_id": "PUBLIC"}}
        policy = {
            "table_name": '"sales"."refunds"', "aggregate_by": ["order_id"],
            "required_filters": ["sales.refunds.approval = 'approved'"],
        }

        def asset(policies, kind="METRIC"):
            return Knowledge(asset_id="my.metric", asset_type=kind, title="Metric", content="Metric",
                             acl_roles=["analyst"], source_policies=policies)

        self.assertEqual(_metric_source_policies(asset([policy]), anchors, fields),
                         [{**policy, "table_name": table}])
        for join_type in ("LEFT", "INNER"):
            with self.subTest(join_type=join_type):
                declared = {**policy, "join_type": join_type}
                self.assertEqual(_metric_source_policies(asset([declared]), anchors, fields),
                                 [{**declared, "table_name": table}])
        with self.assertRaises(ValidationError):
            asset([{**policy, "join_type": "FULL"}])
        for invalid in (
            asset([policy], kind="DOC"),
            asset([policy, policy]),
            asset([{**policy, "table_name": "public.other"}]),
            asset([{**policy, "aggregate_by": ["order_id", "order_id"]}]),
            asset([{**policy, "aggregate_by": ["private_note"]}]),
            asset([{**policy, "required_filters": ["sales.orders.order_id IS NOT NULL"]}]),
            asset([{**policy, "required_filters": ["count(sales.refunds.order_id) > 0"]}]),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _metric_source_policies(invalid, anchors, fields)

    def test_conditional_relationship_fields_are_public_and_endpoint_qualified(self):
        source, target = "sales.orders", '"CRM Data"."Tier.History"'
        columns = {
            source: {"payment_date": "PUBLIC", "email": "PII"},
            target: {"Valid From": "PUBLIC", "Valid Until": "PUBLIC"},
            "other.orders": {"payment_date": "PUBLIC"},
        }
        conditions = [
            'sales.orders.payment_date >= "CRM Data"."Tier.History"."Valid From"',
            '"CRM Data"."Tier.History"."Valid Until" IS NULL '
            'OR sales.orders.payment_date < "CRM Data"."Tier.History"."Valid Until"',
        ]
        self.assertEqual(_relationship_on_columns(source, target, conditions, columns),
                         (["payment_date"], ["Valid From", "Valid Until"]))
        for predicate in (
            "payment_date IS NOT NULL",
            "other.orders.payment_date IS NOT NULL",
            "sales.orders.email IS NOT NULL",
        ):
            with self.subTest(predicate=predicate), self.assertRaises(AgentError):
                _relationship_on_columns(source, target, [predicate], columns)
        for predicate in (
            "max(sales.orders.payment_date) IS NOT NULL",
            "sales.orders.payment_date >= CURRENT_DATE",
        ):
            with self.subTest(predicate=predicate), self.assertRaisesRegex(ValueError, "row-level"):
                _relationship_on_columns(source, target, [predicate], columns)

    def test_canonical_identifiers_preserve_case_and_embedded_dots(self):
        self.assertEqual(canonical_table_name('"public"."orders"'), "public.orders")
        name = qualified_table_name("East.Coast", 'Account "Gold"')
        self.assertEqual(name, '"East.Coast"."Account ""Gold"""')
        self.assertEqual(canonical_table_name(name), name)

    def test_onboarding_and_query_lexemes_are_aligned(self):
        terms = bilingual_tokenize("请查询 dwd_sales_orders rolling12mNetPayAmt 复购率 巡检率").split()
        self.assertTrue({"dwd", "sale", "order", "roll", "12m", "net", "pay", "amt", "复购率", "巡检率"} <= set(terms))
        self.assertEqual(disjunctive_tsquery("Orders | !订单 & order"), "order | 订单")

    def test_foreign_key_columns_and_role_distinct_paths_are_preserved(self):
        orders, user, city, screen = "sales.orders", "crm.user", "geo.city", "ops.screen"
        columns = [
            edge("screen", orders, screen),
            edge("physical", screen, city),
            edge("customer", orders, user, "buyer_id"),
            edge("profile", user, city),
            edge("screen", orders, screen, "site", "site", position=2),
        ]
        result = join_plan_candidates([orders, city], columns)
        self.assertTrue(result["ambiguous"])
        self.assertEqual({tuple(p["bridge_tables"]) for p in result["paths"]}, {(user,), (screen,)})
        via_screen = next(p for p in result["paths"] if p["bridge_tables"] == [screen])
        self.assertEqual([e["position"] for e in via_screen["edges"] if e["relation_key"] == "screen"], [1, 2])
        self.assertEqual(result, join_plan_candidates([orders, city], list(reversed(columns))))

    def test_known_fanout_filters_shared_region_detours_and_preserves_location_roles(self):
        orders, customers, cities, tiers = "demo.orders", "demo.customers", "demo.cities", "demo.tiers"
        cardinality = "many_to_one"
        relations = [
            edge("buyer", orders, customers, cardinality=cardinality),
            edge("destination", orders, cities, cardinality=cardinality),
            edge("home", customers, cities, cardinality=cardinality),
            edge("customer_tier", tiers, customers, cardinality=cardinality),
        ]

        def paths(terminals):
            result = join_plan_candidates(terminals, relations)
            return [{item["relation_key"] for item in candidate["edges"]} for candidate in result["paths"]]

        self.assertEqual(paths([customers, orders]), [{"buyer"}])
        self.assertEqual(paths([tiers, orders]), [{"buyer", "customer_tier"}])
        self.assertEqual(paths([orders, tiers]), [{"buyer", "customer_tier"}])
        self.assertCountEqual(paths([orders, cities]), [{"destination"}, {"buyer", "home"}])
        self.assertEqual(paths([orders, customers, tiers]), [{"buyer", "customer_tier"}])

        relations[2]["cardinality"] = "unknown"
        self.assertCountEqual(paths([customers, orders]), [{"buyer"}, {"destination", "home"}])

    def test_wide_table_uses_required_structure_and_both_retrieval_lanes(self):
        columns = [{
            "column_name": f"field_{index}", "ordinal": index,
            "is_pk": index == 280, "is_fk": index == 299, "is_time_key": index == 296,
            "lexical_score": 1 if index == 275 else 0,
            "semantic_distance": 0.01 if index == 295 else None,
        } for index in range(300)]
        selected = select_columns(columns)
        self.assertGreaterEqual(len(selected), 25)
        self.assertLessEqual(len(selected), 35)
        self.assertTrue({275, 280, 295, 296, 299} <= {column["ordinal"] for column in selected})

    def test_explicit_wide_column_names_prefer_exact_case_then_unique_casefold(self):
        columns = [{
            "column_name": f"field_{index}", "ordinal": index, "security_level": "PUBLIC",
            "is_pk": index == 0, "is_fk": 0 < index < 20, "is_time_key": False,
            "lexical_score": 0, "semantic_distance": 0.01 if 20 <= index < 35 else 0.9,
        } for index in range(300)]
        columns[-4]["column_name"] = "Score"
        columns[-3]["column_name"] = "score"
        columns[-2].update(column_name="PrivateNote", security_level="PII")
        columns[-1]["column_name"] = "LineTotal"
        keywords = ["SCORE", "Score", "PRIVATENOTE", "linetotal"]
        selected = select_columns(columns, column_keywords=keywords)
        names = {column["column_name"] for column in selected}
        self.assertEqual(len(selected), 35)
        self.assertEqual([column["ordinal"] for column in selected], [*range(33), 296, 299])
        self.assertTrue({"Score", "LineTotal"} <= names)
        self.assertFalse(names & {"score", "PrivateNote"})


class EmbeddingTests(unittest.IsolatedAsyncioTestCase):
    async def test_batches_retry_rate_limit_and_restore_provider_order(self):
        calls = []

        def handle(request):
            self.assertEqual(str(request.url), "https://chat.ecnu.edu.cn/open/api/v1/embeddings")
            self.assertEqual(request.headers["Authorization"], "Bearer mock-key")
            payload = json.loads(request.content)
            calls.append(payload)
            if len(calls) == 1:
                return httpx.Response(429)
            rows = [
                {"index": i, "embedding": [float(value), *([0.0] * (DIMENSIONS - 1))]}
                for i, value in enumerate(payload["input"])
            ]
            return httpx.Response(200, json={"data": list(reversed(rows))})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedder = TextEmbedder("mock-key", "https://chat.ecnu.edu.cn/open/api/v1", "ecnu-embedding-small", client=client)
            vectors = await embedder.embed([str(i) for i in range(1, 24)])
        self.assertEqual([len(call["input"]) for call in calls], [10, 10, 10, 3])
        self.assertTrue(all(set(call) == {"model", "input"} for call in calls))
        self.assertEqual({call["model"] for call in calls}, {"ecnu-embedding-small"})
        self.assertEqual([vector[0] for vector in vectors], list(range(1, 24)))

    async def test_explicit_dimensions_and_batch_size_are_generic_options(self):
        observed = []

        def handle(request):
            payload = json.loads(request.content)
            observed.append(payload)
            return httpx.Response(200, json={"data": [
                {"index": position, "embedding": [1] * DIMENSIONS}
                for position, _ in enumerate(payload["input"])
            ]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedder = TextEmbedder(
                "mock-key", "https://provider.example/custom/v1", "custom-embedding",
                client=client, request_dimensions=True, batch_size=2,
            )
            await embedder.embed(["营业收入", "订单量", "用户数"])
            await embedder.embed_query("total revenue")
        self.assertEqual([call["input"] for call in observed], [["营业收入", "订单量"], ["用户数"], ["total revenue"]])
        self.assertTrue(all(call["dimensions"] == DIMENSIONS for call in observed))

    async def test_fingerprint_normalizes_endpoint_and_ignores_credentials(self):
        async with httpx.AsyncClient() as client:
            first = TextEmbedder("mock-key", "https://provider.example/v1/", "custom", client=client)
            rotated = TextEmbedder("same-provider-new-key", "https://provider.example/v1/embeddings", "custom", client=client)
            other = TextEmbedder("mock-key", "https://other.example/v1", "custom", client=client)
            changed_model = TextEmbedder("mock-key", "https://provider.example/v1", "custom-2", client=client)
        self.assertEqual(first.fingerprint, rotated.fingerprint)
        self.assertEqual(len(first.fingerprint), 64)
        self.assertNotEqual(first.fingerprint, other.fingerprint)
        self.assertNotEqual(first.fingerprint, changed_model.fingerprint)

    async def test_invalid_dimensions_duplicate_indexes_and_zero_vectors_fail_closed(self):
        for invalid in (
            [{"index": 0, "embedding": [0] * DIMENSIONS}],
            [{"index": 0, "embedding": [1] * (DIMENSIONS + 1)}],
            [{"index": 0, "embedding": [1] * DIMENSIONS}] * 2,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": invalid}),
            )) as client:
                embedder = TextEmbedder("mock-key", "https://provider.example/v1", "custom", client=client)
                with self.subTest(rows=len(invalid), dimensions=len(invalid[0]["embedding"])), self.assertRaises(EmbeddingError):
                    await embedder.embed(["Revenue"])


class OnboardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_classified_columns_and_certified_scope_are_required_during_indexing(self):
        manifest = CatalogManifest.model_validate({
            "domains": [{
                "domain_id": "orders", "domain_name_zh": "订单", "domain_name_en": "Orders",
                "description": "Orders", "acl_roles": ["analyst"],
            }],
            "tables": [{
                "table_name": "public.orders", "domain_id": "orders", "summary": "Orders",
                "grain": "order", "acl_roles": ["analyst"],
                "columns": {
                    "kind": {"security_level": "PUBLIC", "is_enum_like": True},
                    "customer": {"security_level": "PII"},
                },
            }],
            "enums": [{
                "table_name": "public.orders", "column_name": "kind",
                "scope_invariant": True, "enum_values": ["web", "direct"],
            }],
        })
        columns = [{
            "column_name": name, "data_type": "text", "ordinal": index, "column_comment": comment,
            "is_pk": False, "is_fk": False,
        } for index, (name, comment) in enumerate([
            ("kind", "channel"), ("customer", "private contact"), ("new", "unclassified"),
        ], 1)]
        rows = _catalog_rows(
            manifest,
            {"public.orders": {"schema_name": "public", "relation_name": "orders", "estimated_rows": 100}},
            {"public.orders": columns}, [],
        )
        await _enrich(rows, None)
        self.assertEqual(rows["meta_enum_dict"][0]["scope_key"], "")
        self.assertEqual([c["security_level"] for c in rows["meta_columns"]], ["PUBLIC", "PII", "FORBIDDEN"])
        self.assertEqual([bool(c["col_tokens"]) for c in rows["meta_columns"]], [True, False, False])
        manifest.enums[0].scope_invariant = False
        with self.assertRaises(ValueError):
            _catalog_rows(
                manifest, {"public.orders": rows["meta_tables"][0]}, {"public.orders": columns}, [],
            )


if __name__ == "__main__":
    unittest.main()
