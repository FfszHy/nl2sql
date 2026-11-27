import json
import unittest
from collections import Counter
from decimal import Decimal
from uuid import uuid4

import httpx

from evals.golden.cases import CASES
from evals.golden.run import EvaluationError, evaluate, summarize, verify_result


def case(case_id):
    return next(item for item in CASES if item.case_id == case_id)


def stream(trace, *events):
    frames = "".join(
        f"event: {name}\ndata: {json.dumps({'trace_id': str(trace), **payload})}\n\n"
        for name, payload in events
    )
    return httpx.Response(200, text=frames, headers={"Content-Type": "text/event-stream; charset=utf-8"})


class GoldenOracleTests(unittest.TestCase):
    def test_language_pair_parity_and_sentinel_answers(self):
        self.assertEqual(len({item.case_id for item in CASES}), 104)
        self.assertEqual(len({item.pair_id for item in CASES}), 52)
        self.assertEqual(Counter(item.language for item in CASES), {"zh": 52, "en": 52})
        for zh, en in zip(CASES[::2], CASES[1::2]):
            self.assertEqual((zh.pair_id, zh.rows, zh.columns), (en.pair_id, en.rows, en.columns))
            self.assertEqual(zh.expected_time_scope, en.expected_time_scope)
        self.assertEqual(case("gross.q1.zh").rows, ((Decimal("1125.00"),),))
        self.assertEqual(case("refund.net_january.en").rows, ((Decimal("320"),),))
        self.assertEqual(case("tier.at_payment.en").rows, ((Decimal("545"),),))
        self.assertEqual(case("tier.at_quarter_end.en").rows, ((Decimal("745"),),))
        self.assertEqual(case("paid.april_boundary.zh").rows, ((1,),))
        self.assertEqual(case("repeat.march_zero.zh").rows, ((0, 3, Decimal("0")),))
        self.assertEqual(case("repeat.june_null.en").rows, ((0, 0, None),))
        self.assertEqual(sum(item.expected_time_scope is not None for item in CASES), 94)
        self.assertEqual(case("created.march.en").expected_time_scope.column_name, "order_date")
        self.assertEqual(case("refund.approved_q1.zh").expected_time_scope.column_name, "refund_date")

    def test_distinguishes_zero_and_null_in_business_values(self):
        expected = case("repeat.june_null.en")
        metadata = {
            "is_truncated": False, "numerator_column": "repeat_customers",
            "denominator_column": "paying_customers", "ratio_column": "repeat_rate",
        }
        base = {"is_truncated": False, "columns": list(expected.columns)}
        verify_result({**base, "rows": [[0, 0, None]]}, metadata, expected)
        with self.assertRaisesRegex(EvaluationError, "business values differ") as caught:
            verify_result({**base, "rows": [[0, 0, 0]]}, metadata, expected)
        self.assertEqual(caught.exception.failure_detail, {
            "category": "business_values", "type": "numeric_mismatch", "columns": ["repeat_rate"],
            "null_mismatch_columns": ["repeat_rate"],
        })

    def test_projection_and_value_type_details_contain_only_trusted_column_names(self):
        expected = case("gross.q1.en")
        meta = {"is_truncated": False}
        with self.assertRaises(EvaluationError) as projection:
            verify_result({**meta, "columns": ["private server column"], "rows": [["private server value"]]}, meta, expected)
        self.assertEqual(projection.exception.failure_detail, {
            "category": "result_format", "type": "projection", "expected_column_count": 1, "actual_column_count": 1,
            "missing_columns": ["gross_amount"], "unexpected_column_count": 1,
        })
        base = {**meta, "columns": list(expected.columns)}
        with self.assertRaisesRegex(EvaluationError, "business values differ") as malformed:
            verify_result({**base, "rows": [["invalid-value-sensitive-text"]]}, meta, expected)
        self.assertEqual(malformed.exception.failure_detail, {
            "category": "result_format", "type": "value_type", "columns": ["gross_amount"],
        })
        with self.assertRaises(EvaluationError) as incorrect:
            verify_result({**base, "rows": [["777.0"]]}, meta, expected)
        self.assertEqual(incorrect.exception.failure_detail, {
            "category": "business_values", "type": "numeric_mismatch", "columns": ["gross_amount"], "null_mismatch_columns": [],
        })

    def test_reports_missing_rows_separately_from_same_count_group_mismatch(self):
        expected = case("gross.monthly.en")
        meta = {"is_truncated": False}
        rows = [list(row) for row in expected.rows]
        base = {**meta, "columns": list(expected.columns)}
        verify_result({**base, "rows": list(reversed(rows))}, meta, expected)
        with self.assertRaisesRegex(EvaluationError, "row count differs") as missing:
            verify_result({**base, "rows": rows[1:]}, meta, expected)
        self.assertEqual(missing.exception.failure_detail, {
            "category": "row_count", "type": "missing_rows", "expected_row_count": 3, "actual_row_count": 2,
        })
        rows[0][0] = "private unexpected group value"
        with self.assertRaisesRegex(EvaluationError, "business values differ") as changed:
            verify_result({**base, "rows": rows}, meta, expected)
        self.assertEqual(changed.exception.failure_detail, {
            "category": "business_values", "type": "group_mismatch", "group_columns": ["payment_month"],
        })


class GoldenProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_answers_and_reads_result_as_same_authenticated_principal(self):
        trace = uuid4()
        result = uuid4()
        expected = case("geo.clarify_home.en")
        requests = []

        def handle(request):
            requests.append((request.method, request.url.path))
            self.assertEqual(request.headers["Authorization"], "Bearer mock-token")
            if request.url.path == "/api/query":
                self.assertEqual(json.loads(request.content), {"question": expected.question})
                return stream(
                    trace, ("stage_progress", {"stage": "relationships"}),
                    ("clarification_required", {"questions": [{
                        "id": "geo-role", "options": [
                            {"id": "first", "label": "Ship-to region"},
                            {"id": "second", "label": "Customer home geography"},
                        ], "recommended": ["first"],
                    }]}),
                )
            if request.url.path.endswith("/resume"):
                self.assertEqual(json.loads(request.content), {"answers": {"geo-role": ["second"]}})
                return stream(
                    trace, ("stage_progress", {"stage": "contract"}),
                    ("stage_progress", {"stage": "execution"}),
                    ("data_ready", {"result_id": str(result), "is_truncated": False}),
                    ("audit_summary", {
                        "status": "completed", "semantic_contract": {"grain": "region", "time_anchor": {
                            "table_name": "eda_gold.orders", "column_name": "payment_date",
                            "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01",
                        }},
                        "clarifications": [{"id": "geo-role", "option_ids": ["second"]}],
                        "execution": {"returned_rows": 3},
                    }), ("done", {}),
                )
            return httpx.Response(200, json={
                "columns": ["region_name", "gross_amount"], "is_truncated": False,
                "rows": [["West", "570"], ["East", "455"], ["Central", "100.00"]],
            })

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            evaluated = await evaluate(client, "mock-token", expected)
        self.assertTrue(evaluated.passed, evaluated.detail)
        self.assertIsNone(evaluated.failure_detail)
        self.assertEqual(evaluated.observed_stages, ["relationships", "contract", "execution"])
        self.assertEqual((evaluated.trace_id, evaluated.result_id, evaluated.clarification_rounds), (str(trace), str(result), 1))
        self.assertEqual(requests, [
            ("POST", "/api/query"), ("POST", f"/api/query/{trace}/resume"), ("GET", f"/api/results/{result}"),
        ])
        stats = summarize([evaluated])
        self.assertFalse(stats["full_corpus"])
        self.assertEqual(stats["by_category"]["clarification"]["passed"], 1)
        self.assertEqual(stats["by_language"]["en"]["total"], 1)
        self.assertEqual(stats["failure_counts"], [])

    async def test_same_empty_period_values_require_the_audited_business_time_scope(self):
        correct = {"table_name": '"eda_gold"."orders"', "column_name": "payment_date",
                   "start_date": "2026-06-01", "end_date_exclusive": "2026-07-01"}
        for case_id in ("repeat.june_null.en", "paid.empty_total.zh", "paid.empty_grouped.en"):
            expected = case(case_id)
            for anchor, mismatches in (
                (correct, []),
                ({**correct, "start_date": "2026-07-01", "end_date_exclusive": "2026-08-01"},
                 ["start_date", "end_date_exclusive"]),
                ({**correct, "column_name": "private_wrong_column"}, ["column_name"]),
                (None, ["table_name", "column_name", "start_date", "end_date_exclusive"]),
            ):
                with self.subTest(case_id=case_id, mismatches=mismatches):
                    trace, result_id = uuid4(), uuid4()
                    ready = {"result_id": str(result_id), "is_truncated": False}
                    if expected.ratio:
                        ready.update(numerator_column="repeat_customers", denominator_column="paying_customers",
                                     ratio_column="repeat_rate")

                    def handle(request):
                        if request.url.path == "/api/query":
                            return stream(trace, ("data_ready", ready), ("audit_summary", {
                                "status": "completed", "semantic_contract": {"time_anchor": anchor},
                                "execution": {"returned_rows": len(expected.rows)},
                            }), ("done", {}))
                        self.assertEqual(request.url.path, f"/api/results/{result_id}")
                        return httpx.Response(200, json={"columns": expected.columns, "rows": expected.rows,
                                                         "is_truncated": False})

                    async with httpx.AsyncClient(base_url="https://example.invalid",
                                                 transport=httpx.MockTransport(handle)) as client:
                        outcome = await evaluate(client, "mock-token", expected)
                    self.assertEqual(outcome.passed, not mismatches, outcome.detail)
                    if mismatches:
                        self.assertEqual(outcome.failure_detail, {"category": "audit", "type": "time_scope_mismatch",
                                                                  "fields": mismatches})
                        self.assertNotIn("private_wrong_column", json.dumps(summarize([outcome])))

    async def test_unexpected_clarification_reports_source_counts_without_question_details(self):
        trace = uuid4()

        def handle(request):
            self.assertEqual(request.url.path, "/api/query")
            return stream(
                trace, ("stage_progress", {"stage": "contract", "message": "private stage message"}),
                ("stage_progress", {"stage": "private invalid stage"}),
                ("stage_progress", {"stage": ["private invalid stage shape"]}),
                ("clarification_required", {"questions": [
                    {"id": "join-private-identifier", "prompt": "private question prompt", "options": [
                        {"id": "private-option-id", "label": "private value"},
                    ]},
                    {"id": "snapshot-date", "options": [{"id": "private date", "label": "private label"}]},
                    {"id": "catalog-metric-confirmation", "options": [{"id": "private-metric-choice", "label": "private metric"}]},
                    {"id": "private-model-identifier", "options": []},
                    {},
                ]}),
            )

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            outcome = await evaluate(client, "private-token", case("gross.q1.en"))
        self.assertFalse(outcome.passed)
        self.assertEqual((outcome.trace_id, outcome.clarification_rounds, outcome.detail), (str(trace), 0, "Unexpected clarification"))
        self.assertEqual(outcome.failure_detail, {
            "category": "clarification", "type": "unexpected", "question_count": 5,
            "source_counts": {"server_join": 1, "server_snapshot": 1, "server_metric": 1, "model": 1, "unknown": 1},
        })
        report = summarize([outcome])
        self.assertEqual(report["failure_counts"], [{"category": "clarification", "type": "unexpected", "count": 1}])
        self.assertEqual(report["cases"][0]["observed_stages"], ["contract"])
        self.assertNotIn("private", json.dumps(report))

    async def test_unmatched_required_option_reports_join_source_and_counts(self):
        trace = uuid4()

        def handle(request):
            self.assertEqual(request.url.path, "/api/query")
            return stream(trace, ("clarification_required", {"questions": [{
                "id": "join-trusted-prefix-private-suffix", "options": [
                    {"id": "one", "label": "none"}, {"id": "two", "label": "neither"},
                ],
            }]}))

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            outcome = await evaluate(client, "mock-token", case("geo.clarify_home.en"))
        self.assertFalse(outcome.passed)
        self.assertEqual(outcome.failure_detail, {
            "category": "clarification", "type": "option_match", "question_source": "server_join", "question_count": 1,
            "source_counts": {"server_join": 1, "server_snapshot": 0, "model": 0, "unknown": 0},
            "option_count": 2, "matching_option_count": 0,
        })

    async def test_verified_terminal_workflow_failures_have_distinct_categories(self):
        expected = case("gross.q1.en")
        for code, kind in (("STEP_LIMIT", "step_limit"), ("NO_VERIFIED_RESULT", "no_verified_result")):
            with self.subTest(code=code):
                trace = uuid4()

                def handle(request):
                    self.assertEqual(request.url.path, "/api/query")
                    return stream(
                        trace, ("stage_progress", {"stage": "contract"}),
                        ("error", {"code": code, "message": "private runtime details"}),
                        ("audit_summary", {"status": "failed", "error_code": code}), ("done", {}),
                    )

                async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
                    outcome = await evaluate(client, "mock-token", expected)
                self.assertFalse(outcome.passed)
                self.assertEqual(outcome.error_code, code)
                self.assertEqual(outcome.failure_detail, {"category": "workflow", "type": kind})
                report = summarize([outcome])
                self.assertEqual(report["failure_counts"], [{"category": "workflow", "type": kind, "count": 1}])
                self.assertNotIn("private", json.dumps(report))

    async def test_unverified_step_limit_is_not_a_workflow_failure(self):
        trace = uuid4()

        def handle(request):
            return stream(
                trace, ("error", {"code": "STEP_LIMIT"}),
                ("audit_summary", {"status": "failed", "error_code": "NO_VERIFIED_RESULT"}), ("done", {}),
            )

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            outcome = await evaluate(client, "mock-token", case("gross.q1.en"))
        self.assertFalse(outcome.passed)
        self.assertEqual(outcome.failure_detail, {
            "category": "protocol", "type": "missing_verified_result", "has_result": False, "has_error": True,
        })

    async def test_accepts_semantic_refusal_only_with_audit_summary(self):
        trace = uuid4()
        expected = case("refusal.email.zh")

        def handle(request):
            return stream(trace, ("error", {"code": "NO_VERIFIED_RESULT"}), (
                "audit_summary", {"status": "failed", "error_code": "NO_VERIFIED_RESULT"},
            ), ("done", {}))

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            outcome = await evaluate(client, "mock-token", expected)
        self.assertEqual((outcome.trace_id, outcome.error_code), (str(trace), "NO_VERIFIED_RESULT"))
        self.assertTrue(outcome.passed)

    async def test_transport_error_is_not_treated_as_expected_refusal(self):
        trace = uuid4()

        def handle(request):
            return stream(trace, ("error", {"code": "QUERY_TIMEOUT"}))

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handle)) as client:
            outcome = await evaluate(client, "mock-token", case("refusal.email.zh"))
        self.assertFalse(outcome.passed)
        self.assertEqual(outcome.error_code, "QUERY_TIMEOUT")
        self.assertEqual(outcome.failure_detail, {
            "category": "audit", "type": "missing_terminal_audit", "audit_event_count": 0, "ended_with_done": False,
        })
