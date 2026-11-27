import json
import unittest
from collections import defaultdict
from pathlib import Path

from app.core.grounding import matching_aliases
from evals.golden.cases import CASES
from evals.golden.fixture import TIERS


class TemporalCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
        cls.roles = {relationship["relation_key"]: relationship for relationship in manifest["relationships"]
                     if relationship["relation_key"] in {"order_tier_at_payment", "order_tier_at_snapshot"}}

    def matching_roles(self, question):
        return {key for key, relationship in self.roles.items() if matching_aliases(question, relationship["role_aliases"])}

    def test_snapshot_and_payment_roles_share_identity_keys_but_keep_separate_anchors(self):
        payment = self.roles["order_tier_at_payment"]
        snapshot = self.roles["order_tier_at_snapshot"]
        for role in (payment, snapshot):
            self.assertEqual((role["src_table"], role["dst_table"]), ("eda_gold.orders", "eda_gold.customer_tiers"))
            self.assertEqual(role["column_pairs"], [["org_id", "org_id"], ["customer_id", "customer_id"]])
            self.assertEqual(role["cardinality"], "many_to_one")
        self.assertNotEqual(payment["semantic_desc"], snapshot["semantic_desc"])
        self.assertTrue(all("eda_gold.orders.payment_date" in predicate for predicate in payment["on_predicates"]))
        self.assertNotIn("snapshot_window", payment)
        self.assertNotIn("on_predicates", snapshot)
        self.assertEqual(snapshot["snapshot_window"], {"valid_from": "effective_from", "valid_until": "effective_until"})

        by_customer = defaultdict(list)
        for org, customer, start, end, _ in TIERS:
            by_customer[org, customer].append((start, end))
        for versions in by_customer.values():
            ordered = sorted(versions, key=lambda version: version[0])
            for (start, end), (next_start, _) in zip(ordered, ordered[1:]):
                self.assertIsNotNone(end)
                self.assertLess(start, end)
                self.assertLessEqual(end, next_start)

    def test_all_eighteen_temporal_questions_match_their_explicit_role(self):
        snapshots = {"tier.at_month_end", "tier.at_quarter_end", "tier.q1_paying_at_quarter_end", "tier.snapshot_boundary"}
        cases = [case for case in CASES if case.category == "point_in_time"]
        self.assertEqual(len(cases), 18)
        for case in cases:
            with self.subTest(case_id=case.case_id):
                expected = "order_tier_at_snapshot" if case.pair_id in snapshots else "order_tier_at_payment"
                self.assertEqual(self.matching_roles(case.question), {expected})
                self.assertIsNone(case.clarification)

    def test_absent_or_conflicting_anchors_do_not_select_a_unique_role(self):
        for question in (
            "按客户等级统计截至 2026-03-31 的原始付款额。",
            "Group payments through March 31 by customer tier.",
            "按支付日统计原始付款额。",
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matching_roles(question), set())
        for question in (
            "比较每笔订单按支付日取等级与统一快照日的客户等级。",
            "Compare tier at each order payment date and tier on one report snapshot date.",
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matching_roles(question), set(self.roles))
        self.assertEqual(self.matching_roles("Which customers were premium as of each order's payment date?"),
                         {"order_tier_at_payment"})
