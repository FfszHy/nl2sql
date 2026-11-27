import unittest

from app.core.errors import AgentError
from app.core.grounding import METRIC_CHOICE_QUESTION_ID, matching_aliases, metric_option_id, normalize_alias, shared_metric_choices
from app.core.state import SemanticContract, initial_evidence
from app.middleware.tool_guard import authorize_contract


class AliasMatchingTests(unittest.TestCase):
    def test_normalizes_width_case_and_whitespace_without_changing_published_spelling(self):
        aliases = ["Gross Profit", "gross profit", "GMV", "净收款"]
        question = "北区ＧＲＯＳＳ\tＰＲＯＦＩＴ；附GMV和净收款。"
        self.assertEqual(matching_aliases(question, aliases), ("Gross Profit", "GMV", "净收款"))

    def test_requires_latin_token_boundaries_and_finds_later_exact_tokens(self):
        self.assertEqual(matching_aliases("internet net3 subtotal _net", ["net", "total"]), ())
        self.assertEqual(matching_aliases("Internet KPI, then net.", ["net"]), ("net",))
        self.assertEqual(matching_aliases("décaféiné; use CAFE\u0301", ["café"]), ("café",))

    def test_matches_cjk_phrases_without_latin_word_breaks(self):
        self.assertEqual(matching_aliases("一季度净收款合计是多少", ["净收款", "利润", ""]), ("净收款",))

    def test_normalizes_equivalent_hyphens_and_apostrophes(self):
        self.assertEqual(normalize_alias(" Customer’s  ship\u2011to "), "customer's ship to")
        self.assertEqual(matching_aliases("Report Customer’s ship\u2011to.", ["Customer's ship-to"]),
                         ("Customer's ship-to",))


class MetricGroundingTests(unittest.TestCase):
    def setUp(self):
        self.evidence = initial_evidence()
        self.ref = {"asset_id": "fixture.net_receipts", "version": "1"}
        self.metric = {
            **self.ref,
            "asset_type": "METRIC",
            "intent_aliases": ["net receipts", "净收款"],
            "content": "This catalog document may discuss gross profit, which is a different metric.",
        }
        self.evidence["knowledge_refs"].append(self.metric)
        self.contract = SemanticContract.model_validate({
            "metric_ref": self.ref,
            "calculation_type": "sum",
            "grain": "one record",
            "numerator": None,
            "denominator": None,
            "time_anchor": None,
            "point_in_time_rule": None,
            "join_path": [],
            "cohort_filters": [],
        })

    def test_does_not_substitute_a_known_metric_for_unavailable_profit(self):
        with self.assertRaises(AgentError) as raised:
            authorize_contract(self.evidence, self.contract, question="What was the gross profit for this quarter?")
        self.assertEqual(raised.exception.code, "METRIC_NOT_GROUNDED")
        self.assertIsNone(self.evidence["committed_contract"])

    def test_grounding_accepts_registered_english_and_chinese_names(self):
        for question in ("How much were NET RECEIPTS?", "本季度净收款是多少？"):
            with self.subTest(question=question):
                self.assertEqual(
                    authorize_contract(self.evidence, self.contract, question=question)["metric_ref"], self.ref,
                )

    def test_already_read_version_and_trusted_question_are_both_required(self):
        with self.assertRaises(AgentError) as ungrounded:
            authorize_contract(self.evidence, self.contract)
        self.assertEqual(ungrounded.exception.code, "METRIC_NOT_GROUNDED")

        self.metric["version"] = "2"
        with self.assertRaises(AgentError) as unread:
            authorize_contract(self.evidence, self.contract, question="Report net receipts")
        self.assertEqual(unread.exception.code, "UNDISCLOSED_METRIC")

    def test_metric_without_alias_configuration_retains_existing_contract_behavior(self):
        self.metric.pop("intent_aliases")
        self.assertEqual(authorize_contract(self.evidence, self.contract)["metric_ref"], self.ref)

    def test_discovery_requires_the_exact_definition_version_before_null_is_available(self):
        self.evidence["metric_candidates"] = [self.ref]
        ad_hoc = self.contract.model_copy(update={"metric_ref": None})
        self.metric["version"] = "0"
        with self.assertRaises(AgentError) as unread:
            authorize_contract(self.evidence, ad_hoc, question="Report net receipts")
        self.assertEqual(unread.exception.code, "UNDISCLOSED_METRIC")
        self.metric["version"] = self.ref["version"]
        self.assertIsNone(authorize_contract(self.evidence, ad_hoc, question="Report net receipts")["metric_ref"])

    def test_truncated_exact_discovery_cannot_be_treated_as_an_exhaustive_match(self):
        self.evidence["metric_candidates_truncated"] = True
        ad_hoc = self.contract.model_copy(update={"metric_ref": None})
        for contract in (self.contract, ad_hoc):
            with self.subTest(metric_ref=contract.metric_ref), self.assertRaises(AgentError) as blocked:
                authorize_contract(self.evidence, contract, question="Report net receipts")
            self.assertEqual(blocked.exception.code, "AMBIGUOUS_METRIC")

    def test_named_filter_cannot_be_omitted_by_using_a_null_metric_reference(self):
        self.evidence["metric_candidates"] = [self.ref]
        self.evidence["unlocked_columns"] = {"public.sales": {"posted": "PUBLIC"}}
        self.metric["required_filters"] = ["public.sales.posted = TRUE"]
        question = "Report net receipts"
        with self.assertRaises(AgentError) as missing:
            authorize_contract(self.evidence, self.contract.model_copy(update={"metric_ref": None}), question=question)
        self.assertEqual(missing.exception.code, "METRIC_REFERENCE_REQUIRED")
        approved = authorize_contract(self.evidence, self.contract, question=question)
        self.assertEqual(approved["cohort_filters"], self.metric["required_filters"])

    def test_confirmed_version_overrides_a_competing_matching_definition(self):
        ref = {"asset_id": "fixture.competing_receipts", "version": "2"}
        self.evidence["metric_candidates"] = [self.ref, ref]
        self.evidence["knowledge_refs"].append({
            **ref, "asset_type": "METRIC", "intent_aliases": ["net receipts"],
            "calculation": {"calculation_type": "sum", "numerator": "SUM(public.sales.amount)"},
        })
        self.evidence["clarifications"] = [{"id": METRIC_CHOICE_QUESTION_ID, "option_ids": [
            metric_option_id((self.ref["asset_id"], self.ref["version"])),
        ]}]
        question = "Report net receipts"
        self.assertEqual(authorize_contract(self.evidence, self.contract, question=question)["metric_ref"], self.ref)
        wrong = self.contract.model_dump()
        wrong["metric_ref"] = ref
        with self.assertRaises(AgentError) as rejected:
            authorize_contract(self.evidence, SemanticContract.model_validate(wrong), question=question)
        self.assertEqual(rejected.exception.code, "METRIC_REFERENCE_REQUIRED")


class MetricIntentPatternTests(unittest.TestCase):
    def setUp(self):
        self.evidence = initial_evidence()
        self.evidence["unlocked_columns"] = {"public.meter_readings": {"energy": "PUBLIC", "device_id": "PUBLIC"}}
        self.ref = {"asset_id": "fixture.total_energy", "version": "1"}
        self.metric = {
            **self.ref,
            "asset_type": "METRIC",
            "intent_aliases": ["Energy usage KPI"],
            "intent_patterns": [
                {"all_of": ["耗电量", "合计"], "none_of": ["最高", "作为筛选"]},
                {"all_of": ["metered energy", "total"], "none_of": ["maximum", "only as a filter"]},
            ],
            "calculation": {"calculation_type": "sum", "numerator": "SUM(public.meter_readings.energy)"},
        }
        self.evidence["knowledge_refs"].append(self.metric)

    def contract(self, expression="SUM(public.meter_readings.energy)", *, published=True, calculation="sum"):
        return SemanticContract.model_validate({
            "metric_ref": self.ref if published else None,
            "calculation_type": calculation,
            "grain": "one result",
            "numerator": {"expression": expression, "output_column": "value"},
            "denominator": None,
            "time_anchor": None,
            "point_in_time_rule": None,
            "join_path": [],
            "cohort_filters": [],
        })

    def test_disjoint_terms_ground_the_same_bilingual_metric(self):
        for question in ("把每个站点的耗电量合计一下", "For metered energy across all meters, show the TOTAL.", "Report energy usage KPI."):
            with self.subTest(question=question):
                approved = authorize_contract(self.evidence, self.contract(), question=question)
                self.assertEqual(approved["metric_ref"], self.ref)
                with self.assertRaises(AgentError) as missing:
                    authorize_contract(self.evidence, self.contract(published=False), question=question)
                self.assertEqual(missing.exception.code, "METRIC_REFERENCE_REQUIRED")

    def test_exclusion_preserves_explicit_max_and_filter_only_intents(self):
        controls = (
            ("合计其他数据并报最高耗电量", "MAX(public.meter_readings.energy)", "other"),
            ("Report the maximum metered energy and the total number of samples.", "MAX(public.meter_readings.energy)", "other"),
            ("统计设备数，耗电量合计只作为筛选", "COUNT(DISTINCT public.meter_readings.device_id)", "count"),
            ("Count distinct devices, using total metered energy only as a filter.", "COUNT(DISTINCT public.meter_readings.device_id)", "count"),
        )
        for question, expression, calculation in controls:
            with self.subTest(question=question):
                result = authorize_contract(self.evidence, self.contract(expression, published=False,
                                            calculation=calculation), question=question)
                self.assertIsNone(result["metric_ref"])
                self.assertEqual(result["numerator"]["expression"], expression)
                with self.assertRaises(AgentError) as wrong_metric:
                    authorize_contract(self.evidence, self.contract(), question=question)
                self.assertEqual(wrong_metric.exception.code, "METRIC_NOT_GROUNDED")

    def test_partial_latin_terms_do_not_establish_metric_intent(self):
        with self.assertRaises(AgentError) as rejected:
            authorize_contract(self.evidence, self.contract(), question="Metered energy subtotal by device")
        self.assertEqual(rejected.exception.code, "METRIC_NOT_GROUNDED")

    def test_shared_active_pattern_uses_only_its_own_terms_and_exact_occurrences(self):
        metrics = [
            {"asset_id": "a", "version": "1", "asset_type": "METRIC", "intent_aliases": ["approved active meters"],
             "intent_patterns": [{"all_of": ["active", "meters"], "none_of": ["omitted"]}]},
            {"asset_id": "b", "version": "3", "asset_type": "METRIC",
             "intent_patterns": [{"all_of": ["ＭＥＴＥＲＳ", "ACTIVE"], "none_of": ["approved-only"]}]},
            {"asset_id": "c", "version": "1", "asset_type": "METRIC",
             "intent_patterns": [{"all_of": ["active", "samples"]}]},
        ]
        for question, expected in (
            ("Show active meters and referenced samples.", ["a", "b"]),
            ("Show approved active meters.", ["a"]),
            ("Show active meters, compared with approved active meters.", ["a", "b"]),
            ("Show active meters for an approved-only report.", []),
        ):
            with self.subTest(question=question):
                choices = shared_metric_choices(question, metrics, ("b", "3"))
                self.assertEqual([doc["asset_id"] for doc in choices], expected)
