"""Offline checks for the synthetic catalog's geographic relationship roles."""

from copy import deepcopy
from pathlib import Path
import unittest

from app.core.graph import AnalyticsGraph
from app.core.state import initial_evidence
from app.db.onboarding import CatalogManifest
from app.tools.discovery import join_plan_candidates
from evals.golden.cases import CASES


SHIP = "logical:shipping_geography"
HOME = "logical:home_geography"
SHIPPING_PAIRS = {
    "geo.explicit_ship", "gross.ship_east", "or.customers", "or.gross", "or.monthly",
    "or.repeat_march", "or.reverse_channels", "repeat.ship_west",
}


class GeographyCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = CatalogManifest.model_validate_json(Path(__file__).with_name("catalog.json").read_text())
        rows = []
        for relation in manifest.relationships:
            attributes = relation.model_dump(exclude={"column_pairs"})
            attributes["relation_key"] = f"logical:{relation.relation_key}"
            for position, (source, target) in enumerate(relation.column_pairs, start=1):
                rows.append({**attributes, "position": position, "src_col": source, "dst_col": target})
        cls.plans = join_plan_candidates(["eda_gold.orders", "eda_gold.customers", "eda_gold.regions"], rows)
        cls.graph = AnalyticsGraph(model=None, catalog=None, schema=None, probes=None, executor=None, results=None)

    def assert_role(self, question, expected):
        found = deepcopy(self.plans)
        self.assertTrue(found["ambiguous"])
        self.assertFalse(found["alternatives_truncated"])
        evidence = initial_evidence()
        self.graph.record_path_choices(found, {"request": {"question": question}, "evidence": evidence},
                                       {"evidence": evidence})
        if expected is None:
            self.assertTrue(found["ambiguous"])
            self.assertEqual(len(found["paths"]), 2)
            self.assertFalse(evidence["relationship_intents"])
        else:
            self.assertFalse(found["ambiguous"])
            [path] = found["paths"]
            self.assertEqual({edge["relation_key"] for edge in path["edges"]}, {"logical:order_customer", expected})
            [intent] = evidence["relationship_intents"].values()
            self.assertEqual(intent["path_id"], path["path_id"])

    def test_independent_ship_home_and_ambiguous_phrasings(self):
        for question, expected in (
            ("How many parcels were shipped to the Northern District?", SHIP),
            ("Group the parcels by ship-to district for the last closed week.", SHIP),
            ("汇总上个季度寄往浦东的包裹数量。", SHIP),
            ("Break down this week's orders by customer home geography.", HOME),
            ("按客户常住地区统计昨日的付款笔数。", HOME),
            ("Group the parcels shipped today by region.", None),
            ("Group the parcels shipped together by region.", None),
            ("按地区统计刚发出的包裹数量。", None),
            ("Compare customer home geography and where parcels were shipped to.", None),
            ("对比寄往浦东的订单与按客户常住地区统计的订单。", None),
        ):
            with self.subTest(question=question):
                self.assert_role(question, expected)

    def test_full_corpus_geography_roles(self):
        self.assertEqual(len(CASES), 104)
        for case in CASES:
            with self.subTest(case_id=case.case_id):
                expected = None
                if case.pair_id in SHIPPING_PAIRS:
                    expected = SHIP
                elif case.pair_id == "geo.explicit_home":
                    expected = HOME
                self.assert_role(case.question, expected)
