import json
import unittest
from pathlib import Path

from app.core.grounding import matching_aliases
from app.db.onboarding import CatalogManifest, _published_calculation
from evals.golden.cases import CASES, RATIO_COLUMNS


class RatioCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = CatalogManifest.model_validate_json(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
        cls.metric = next(entry for entry in manifest.knowledge if entry.asset_id == "golden.repeat_rate")

    def test_repeat_rate_publishes_the_two_stage_measures_and_composite_customer_grain(self):
        table = "eda_gold.orders"
        fields = {table: dict.fromkeys(("org_id", "customer_id", "order_id", "payment_date", "order_status"), "PUBLIC")}
        published = json.loads(_published_calculation(self.metric, [table], fields))
        self.assertEqual(published, {
            "calculation_type": "ratio",
            "numerator": "COUNT(eda_gold.orders.customer_id) FILTER (WHERE COUNT(eda_gold.orders.order_id) >= 2)",
            "denominator": "COUNT(eda_gold.orders.customer_id)",
            "population_keys": [
                {"table_name": table, "column_name": "org_id"},
                {"table_name": table, "column_name": "customer_id"},
            ],
        })
        self.assertEqual(self.metric.time_field.model_dump(), {"table_name": table, "column_name": "payment_date"})
        self.assertEqual(self.metric.required_filters, ["eda_gold.orders.order_status = 'paid'"])

    def test_repeat_rate_aliases_match_ratio_questions_before_output_instructions(self):
        separators = {"zh": " 输出列名依次为 ", "en": " Use these output column aliases in order, "}
        for case in CASES:
            with self.subTest(case_id=case.case_id):
                original_question = case.question.partition(separators[case.language])[0]
                self.assertEqual(bool(matching_aliases(original_question, self.metric.intent_aliases)), case.ratio)
        for alias in self.metric.intent_aliases:
            self.assertFalse(any(column in alias for column in RATIO_COLUMNS))
            self.assertNotRegex(alias, r"(?i)\b(?:19|20)\d{2}\b|\b(?:january|february|march|april|june)\b|\d+\s*月")

    def test_count_only_and_other_customer_measures_do_not_select_repeat_rate(self):
        for question in (
            "How many repeat customers had at least two paid orders?",
            "What was the average amount per paying customer?",
            "What fraction of paying customers were premium at the snapshot date?",
            "统计至少付款两次的客户人数。",
            "有多少个付费客户？",
        ):
            with self.subTest(question=question):
                self.assertFalse(matching_aliases(question, self.metric.intent_aliases))
