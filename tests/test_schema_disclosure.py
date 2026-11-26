import unittest
from copy import deepcopy
from unittest.mock import patch

from app.core.errors import AppError
from app.services.schema_disclosure_service import build_schema_disclosure, schema_slice


def table(name, *columns, primary_key=()):
    return {"table_name": name, "primary_key": list(primary_key), "unique_keys": [],
            "columns": [{"name": item, "type": "integer", "nullable": "NO"} for item in columns],
            "foreign_keys": []}


def fk(source, columns, target, target_columns):
    source["foreign_keys"].append({"columns": columns, "referenced_table": target["table_name"],
                                   "referenced_columns": target_columns, "referenced_schema": "public",
                                   "cardinality": "many_to_one", "nullable": False})


class SchemaDisclosureTests(unittest.TestCase):
    def test_path_adds_invisible_bridge_from_unmentioned_tables_and_preserves_compound_key(self):
        facts = table("facts", "region", "account_id", "n")
        accounts = table("accounts", "region", "account_id", "segment_id")
        segments = table("segments", "id", "title", primary_key=["id"])
        fk(facts, ["region", "account_id"], accounts, ["region", "account_id"])
        fk(accounts, ["segment_id"], segments, ["id"])
        schema = [facts, accounts, segments] + [table(f"other_{i}", "unrelated_field") for i in range(400)]
        context, result = build_schema_disclosure("facts by segments", schema, {})
        self.assertEqual(set(result["selected_tables"]), {"facts", "accounts", "segments"})
        self.assertEqual(result["catalog_calls"], 0)
        self.assertIn("facts.region = accounts.region, facts.account_id = accounts.account_id", context)
        self.assertNotIn("other_0", context)
        self.assertNotIn("unrelated_field", context)

    def test_parallel_fk_roles_require_clarification_unless_identified(self):
        orders = table("orders", "buyer", "payer", "amount")
        clients = table("clients", "id", "region")
        fk(orders, ["buyer"], clients, ["id"])
        fk(orders, ["payer"], clients, ["id"])
        orders["columns"][0]["business_aliases"] = ["购买人"]
        with self.assertRaisesRegex(AppError, "buyer.*payer"):
            build_schema_disclosure("orders by clients", [orders, clients], {})
        context, result = build_schema_disclosure("按购买人关联 orders 和 clients", [orders, clients], {})
        self.assertEqual([r["left_columns"] for r in result["relationships"]], [["buyer"]])
        self.assertNotIn("orders.payer = clients", context)

    def test_longer_and_shorter_real_paths_do_not_imply_the_same_meaning(self):
        orders = table("orders", "location_id", "seller_id")
        sellers = table("sellers", "id", "location_id")
        locations = table("locations", "id")
        fk(orders, ["location_id"], locations, ["id"])
        fk(orders, ["seller_id"], sellers, ["id"])
        fk(sellers, ["location_id"], locations, ["id"])
        with self.assertRaisesRegex(AppError, "多条"):
            build_schema_disclosure("orders by locations", [orders, sellers, locations], {})

    def test_configured_relation_wins_and_projection_omits_other_tables_and_edges(self):
        orders = table("orders", "id", "buyer_id", "payer_id", primary_key=["id"])
        clients = table("clients", "id")
        fk(orders, ["payer_id"], clients, ["id"])
        rewrite = {"required_tables": ["clients", "orders"], "join_paths": [{"joins": [
            {"left_table": "orders", "left_column": "buyer_id", "right_table": "clients",
             "right_column": "id", "cardinality": "many_to_one"}]}]}
        schema = [orders, clients, table("other", "x")]
        context, result = build_schema_disclosure("查询", schema, rewrite)
        self.assertEqual(result["strategy"], "configured")
        self.assertIn("配置关联：orders.buyer_id = clients.id", context)
        self.assertNotIn("orders.payer_id = clients.id", context)
        self.assertEqual(schema_slice(schema, result)[0]["foreign_keys"], [])

    def test_wide_configured_bridge_needs_its_join_keys_without_extra_navigation(self):
        fact, dim = table("facts", "bridge_id"), table("dimensions", "id")
        bridge = table("junction", "id", "dim_id", *[f"extra_{i}" for i in range(40)])
        fk(fact, ["bridge_id"], bridge, ["id"])
        fk(bridge, ["dim_id"], dim, ["id"])
        rewrite = {"required_tables": ["facts", "junction", "dimensions"], "join_paths": [{"joins": [
            {"left_table": "facts", "left_column": "bridge_id", "right_table": "junction", "right_column": "id"},
            {"left_table": "junction", "left_column": "dim_id", "right_table": "dimensions", "right_column": "id"},
        ]}]}
        _, result = build_schema_disclosure("指标统计", [fact, dim, bridge], rewrite)
        self.assertEqual(result["selected_columns"]["junction"], ["id", "dim_id"])
        self.assertEqual(result["catalog_calls"], 0)

    def test_wide_table_retains_contract_only_columns_without_rows_or_global_keys(self):
        fact = table("facts", "id", "net", "vat", *[f"secret_{n}" for n in range(50)], primary_key=["id"])
        fact["rows"] = [["SHOULD_NOT_LEAVE"]]
        schema = [fact, table("hidden", "hidden_pk", primary_key=["hidden_pk"])]
        snapshot = deepcopy(schema)
        rewrite = {"required_tables": ["facts"], "query_contract": {
            "metrics": [{"grain_keys": ["facts.id"], "source": {"columns": ["facts.net", "facts.vat"]}}],
            "schema_keys": {"hidden": {"primary_key": ["hidden_pk"]}}}}
        context, result = build_schema_disclosure("what's the bottom line", schema, rewrite)
        self.assertEqual(result["selected_columns"], {"facts": ["id", "net", "vat"]})
        self.assertNotIn("SHOULD_NOT_LEAVE", context)
        self.assertNotIn("rows", schema_slice(schema, result)[0])
        self.assertNotIn("hidden", context)
        self.assertNotIn("secret_0", context)
        self.assertEqual(schema, snapshot)

    @patch("app.services.llm_service.select_schema_tables", create=True)
    def test_opaque_catalog_navigation_has_bounded_cost_and_rejects_invented_ids(self, select):
        schema = [table(f"object_{n:03}", "restricted_column") for n in range(300)]
        select.side_effect = [["page_8"], ["object_169"]]
        _, result = build_schema_disclosure("销售怎么样", schema, {})
        self.assertEqual(result["catalog_calls"], 2)
        self.assertEqual(result["selected_tables"], ["object_169"])
        self.assertEqual(len(select.call_args_list[0].args[1]), 13)
        self.assertEqual(len(select.call_args_list[1].args[1]), 24)
        self.assertNotIn("restricted_column", str(select.call_args_list))
        select.side_effect = [["nonexistent"]]
        with self.assertRaisesRegex(AppError, "无法.*确认"):
            build_schema_disclosure("销售怎么样", schema, {})

    def test_unrelated_tables_without_a_known_path_request_guidance(self):
        with self.assertRaisesRegex(AppError, "无法确认"):
            build_schema_disclosure("sales by regions", [table("sales", "id"), table("regions", "id")], {})

    def test_shared_alias_on_different_physical_columns_asks_which_domain(self):
        online = table("online", "received")
        offline = table("offline", "collected")
        for record in (online, offline):
            record["columns"][0]["business_aliases"] = ["实收"]
        with self.assertRaises(AppError) as caught:
            build_schema_disclosure("实收是多少", [online, offline], {})
        self.assertEqual(caught.exception.error_type, "schema_disclosure_clarification")
        _, result = build_schema_disclosure("实收是多少，只看 online", [online, offline], {})
        self.assertEqual(result["selected_tables"], ["online"])

    @patch("app.services.llm_service.select_schema_tables", return_value=["value_07"])
    def test_opaque_wide_table_opens_its_own_column_directory(self, select):
        facts = table("facts", "id", *[f"value_{i:02}" for i in range(20)], primary_key=["id"])
        facts["columns"][8]["comment"] = "recognized revenue"
        facts["business_aliases"] = None
        context, result = build_schema_disclosure("facts 的确认收入", [facts, table("other", "hidden")], {})
        self.assertEqual(result["selected_columns"], {"facts": ["id", "value_07"]})
        self.assertEqual(result["catalog_calls"], 1)
        self.assertIn("recognized revenue", str(select.call_args))
        self.assertNotIn("hidden", str(select.call_args))
        self.assertNotIn("value_08", context)

    def test_contract_uses_wide_table_ranking_and_filter_columns(self):
        t = table("events", "id", "day", "owner", "unit", "status", *[f"unused_{i}" for i in range(18)])
        rewrite = {"required_tables": ["events"], "query_contract": {
            "filters": [{"source": {"table": "events", "column": "status"}}],
            "analysis": [{"tie_keys": ["events.id"], "population_entity_keys": ["events.owner"],
                          "rankings": [{"partition_by": ["events.unit", "events.day"]}]}]}}
        _, result = build_schema_disclosure("已核定的排名", [t], rewrite)
        self.assertEqual(result["catalog_calls"], 0)
        self.assertEqual(set(result["selected_columns"]["events"]), {"id", "day", "owner", "unit", "status"})


if __name__ == "__main__":
    unittest.main()
