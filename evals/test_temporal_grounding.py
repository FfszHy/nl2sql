import unittest
from datetime import date

from app.core.temporal import SNAPSHOT_QUESTION_ID, grounded_snapshot_dates, parse_snapshot_date, snapshot_date_candidates


class SnapshotDates(unittest.TestCase):
    def test_reads_iso_and_bilingual_calendar_dates(self):
        for question in (
            "以 ２０２６－０２－２８ 为快照日", "按 2026年2月28日 快照", "on 28 Feb. 2026",
            "Report Q1 2026 as of February 28", "Use the February 28,2026 snapshot",
        ):
            with self.subTest(question=question):
                self.assertEqual(snapshot_date_candidates(question), (date(2026, 2, 28),))

    def test_omitted_year_with_no_single_calendar_year_requires_confirmation(self):
        self.assertFalse(snapshot_date_candidates("as of February 28"))
        self.assertFalse(snapshot_date_candidates("2025 and 2026 reports, as of February 28"))
        self.assertFalse(snapshot_date_candidates("use February 29, 2026"))
        self.assertFalse(snapshot_date_candidates("event at 2026-02-28T23:59"))

    def test_multiple_original_dates_only_bind_after_confirmed_selection(self):
        question = "Compare snapshot dates 2026-02-01 and 2026-02-28"
        self.assertEqual(snapshot_date_candidates(question), (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertFalse(grounded_snapshot_dates(question, []))
        choice = {"id": SNAPSHOT_QUESTION_ID, "option_ids": ["2026-02-28"]}
        self.assertEqual(grounded_snapshot_dates(question, [choice]), frozenset({date(2026, 2, 28)}))

    def test_distinguishes_snapshot_date_from_explicit_event_bounds(self):
        question = "For events from 2026-02-01 through 2026-02-28, use the snapshot as of February 3."
        self.assertEqual(grounded_snapshot_dates(question, []), frozenset({date(2026, 2, 3)}))
        self.assertFalse(grounded_snapshot_dates("Use a snapshot and list events from 2026-02-01.", []))

    def test_only_canonical_valid_calendar_dates_are_accepted_as_resume_values(self):
        self.assertEqual(parse_snapshot_date("2024-02-29"), date(2024, 2, 29))
        for value in ("2026-02-29", "2026-2-01", "2026-02-01T12:00:00", "20260201", "0000-01-01"):
            self.assertIsNone(parse_snapshot_date(value))
