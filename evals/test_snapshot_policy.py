import unittest
from copy import deepcopy
from datetime import date

from app.core.errors import AgentError
from app.core.state import SemanticContract, initial_evidence
from app.middleware.ast_checker import check_query, snapshot_predicates
from app.middleware.tool_guard import authorize_contract


_SNAPSHOT = date(2026, 2, 28)
_WINDOW = {"valid_from": "effective_from", "valid_until": "effective_until"}
_EDGE = {
    "src_table": "telemetry.events", "src_col": "device_id",
    "dst_table": "registry.device_versions", "dst_col": "device_id",
}


class SnapshotPolicyTests(unittest.TestCase):
    def setUp(self):
        self.evidence = initial_evidence()
        self.evidence["unlocked_columns"].update({
            "telemetry.events": {"device_id": "PUBLIC", "occurred_on": "PUBLIC", "amount": "PUBLIC"},
            "registry.device_versions": {"device_id": "PUBLIC", "effective_from": "PUBLIC",
                                         "effective_until": "PUBLIC", "published": "PUBLIC"},
        })
        self.snapshot_edge = {
            **_EDGE, "relationship_id": "snapshot", "relation_key": "logical:snapshot",
            "join_type": "LEFT", "snapshot_window": dict(_WINDOW),
            "on_predicates": ["registry.device_versions.published = TRUE"],
        }
        self.evidence["join_paths"] = [{"path_id": "snapshot", "edges": [self.snapshot_edge]}]
        self.contract = SemanticContract.model_validate({
            "metric_ref": None,
            "calculation_type": "sum",
            "grain": "one event",
            "numerator": None,
            "denominator": None,
            "time_anchor": None,
            "point_in_time_rule": None,
            "join_path": [_EDGE],
            "cohort_filters": [],
        })

    def assert_guard_error(self, code, contract=None, grounded=()):
        with self.assertRaises(AgentError) as raised:
            authorize_contract(
                self.evidence, contract or self.contract, grounded_snapshot_dates=frozenset(grounded),
            )
        self.assertEqual(raised.exception.code, code)

    def test_binds_single_grounded_date_and_keeps_existing_catalog_terms(self):
        secured = authorize_contract(self.evidence, self.contract, grounded_snapshot_dates=frozenset({_SNAPSHOT}))
        published = self.snapshot_edge["on_predicates"]
        self.assertEqual(secured["snapshot_date"], "2026-02-28")
        self.assertEqual(secured["join_rules"], [{
            "relation_key": "logical:snapshot",
            "src_table": _EDGE["src_table"], "dst_table": _EDGE["dst_table"], "join_type": "LEFT",
            "key_pairs": [{"src_col": "device_id", "dst_col": "device_id"}],
            "snapshot_window": _WINDOW,
            "on_predicates": published + snapshot_predicates(_EDGE["dst_table"], _WINDOW, "2026-02-28"),
        }])
        self.assertEqual(len(published), 1)
        self.assertIsNone(self.contract.snapshot_date)

    def test_needs_one_trusted_calendar_date(self):
        self.assert_guard_error("SNAPSHOT_DATE_REQUIRED")
        self.assert_guard_error("SNAPSHOT_DATE_REQUIRED", grounded=(_SNAPSHOT, date(2026, 3, 1)))
        explicitly_wrong = self.contract.model_copy(update={"snapshot_date": date(2026, 3, 1)})
        self.assert_guard_error("SNAPSHOT_DATE_NOT_GROUNDED", explicitly_wrong, (_SNAPSHOT,))

    def test_ambiguous_temporal_role_is_reported_before_a_date_is_required(self):
        event_edge = {
            **_EDGE, "relation_key": "logical:event", "join_type": "LEFT",
            "on_predicates": ["registry.device_versions.effective_from <= telemetry.events.occurred_on"],
        }
        self.evidence["join_paths"].append({"path_id": "event", "edges": [event_edge]})
        self.assert_guard_error("AMBIGUOUS_JOIN")
        selected_event = self.contract.model_copy(update={"join_path_id": "event"})
        secured = authorize_contract(self.evidence, selected_event, grounded_snapshot_dates=frozenset({_SNAPSHOT}))
        self.assertNotIn("snapshot_date", secured)
        with_date = selected_event.model_copy(update={"snapshot_date": _SNAPSHOT})
        self.assert_guard_error("UNEXPECTED_SNAPSHOT_DATE", with_date, (_SNAPSHOT,))
        selected_snapshot = self.contract.model_copy(update={"join_path_id": "snapshot"})
        self.assertEqual(
            authorize_contract(self.evidence, selected_snapshot,
                               grounded_snapshot_dates=frozenset({_SNAPSHOT}))["snapshot_date"],
            "2026-02-28",
        )

    def test_ast_requires_exact_snapshot_bounds_and_open_end_in_on(self):
        secured = authorize_contract(self.evidence, self.contract, grounded_snapshot_dates=frozenset({_SNAPSHOT}))
        self.evidence["committed_contract"] = secured
        sql = """SELECT COUNT(*) AS observed FROM telemetry.events e
            LEFT JOIN registry.device_versions r ON r.device_id=e.device_id AND r.published=TRUE
            AND r.effective_from <= DATE '2026-02-28'
            AND (r.effective_until IS NULL OR DATE '2026-02-28' < r.effective_until)"""
        self.assertEqual(check_query(sql, self.evidence).columns, ("observed",))
        self.assertEqual(check_query(sql.replace("DATE '2026-02-28'", "'2026-02-28'::date"),
                                     self.evidence).columns, ("observed",))
        for invalid in (
            sql.replace("2026-02-28", "2026-02-27"),
            sql.replace("r.effective_until IS NULL OR ", ""),
            sql.replace("AND r.effective_from", "WHERE r.effective_from"),
            sql + " AND r.effective_from >= DATE '2026-01-01'",
            sql.replace("DATE '2026-02-28' < r.effective_until", "DATE '2026-02-28' <= r.effective_until"),
        ):
            with self.subTest(sql=invalid), self.assertRaises(AgentError) as raised:
                check_query(invalid, self.evidence)
            self.assertEqual(raised.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")

        inconsistent = deepcopy(self.evidence)
        inconsistent["committed_contract"]["snapshot_date"] = "2026-02-27"
        with self.assertRaisesRegex(AgentError, "grounded snapshot window"):
            check_query(sql, inconsistent)
