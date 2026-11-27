"""Independent questions for the synthetic directory's aggregate intents."""

from pathlib import Path
import unittest

from app.core.grounding import metric_intent_match
from app.db.onboarding import CatalogManifest


class PublishedAggregateIntentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = CatalogManifest.model_validate_json(Path(__file__).with_name("catalog.json").read_text())
        cls.metrics = [item.model_dump() for item in manifest.knowledge if item.asset_type == "METRIC"]

    def matches(self, question):
        return {metric["asset_id"] for metric in self.metrics if metric_intent_match(question, metric) is True}

    def test_bilingual_count_and_amount_intent(self):
        for question, metric in (
            ("Count successfully paid retail orders from the latest closed week, grouped by branch.", "paid_orders"),
            ("过去十天付款成功的线上订单一共有几单？", "paid_orders"),
            ("按网点统计支付订单数，原始付款额只作筛选。", "paid_orders"),
            ("Give the paid order count where gross paid amount exceeds the cash threshold.", "paid_orders"),
            ("Sum the gross amount of paid orders above the minimum eligible transaction value, by outlet.", "gross_amount"),
            ("上个结账周期按门店汇总原始付款金额，保留币种原单位。", "gross_amount"),
            ("How much was paid in cash last week, before refunds were processed?", "gross_amount"),
            ("For active outlets, sum net paid amount after refunds.", "net_amount"),
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matches(question), {f"golden.{metric}"})

    def test_alternative_aggregations_and_thresholds_keep_their_intent(self):
        for question in (
            "Get the maximum gross paid amount from last week's orders.",
            "Which store reported the highest paid order count yesterday?",
            "List the largest gross paid amount recorded yesterday.",
            "Show the mean gross payment amount per completed checkout.",
            "Which sale had the highest original payment? Give its order number.",
            "How many unique customers had a paid order with gross paid amount over 80?",
            "统计本周原始付款额超过门槛的不同客户。",
            "请给出上周最高原始付款额。",
            "Count paid orders with at least one approved refund.",
            "有过批准退款的付款订单有几单？每个订单只计一次。",
            "请按月统计已付款订单的中位手续费。",
            "本月还未支付的单量是多少？",
            "How much was paid per order before refunds?",
            "List paid orders from last week with their transaction dates.",
            "Calculate each order's gross profit using recorded accounting costs.",
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matches(question), set())

    def test_monthly_paid_order_count_respects_payment_month_and_the_requested_measure(self):
        for question, expected in (
            ("按月统计去年已付款订单，按支付月份分组，只纳入直营网点。", {"golden.paid_orders"}),
            ("以支付月份按月统计上个结账周期的已付款订单。纳入直营网点订单，或线下活动中付款不少于 80 的订单。",
             {"golden.paid_orders"}),
            ("按月统计上个周期已付款订单的原始付款金额，以支付月份分组。", {"golden.gross_amount"}),
            ("按月统计已付款订单涉及的不同客户，按支付月份分组。", set()),
            ("按月统计已付款订单，以支付月份分组，逐笔列出订单号。", set()),
            ("按月统计已付款订单，按订单创建月份分组，另显示支付月份。", set()),
            ("按月统计已付款订单，以实际下单日归月；支付月份另外显示。", set()),
            ("按月统计已付款订单，只纳入直营网点。", set()),
            ("Report paid orders by channel and show only channels with qualifying orders.", set()),
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matches(question), expected)
