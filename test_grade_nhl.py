import csv
import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import grade_nhl as g


class GradeNhlTests(unittest.TestCase):
    def board(self, **changes):
        board = g.Board(date(2026, 12, 16), "LAK", "NJD",
                        datetime.fromisoformat("2026-12-16T19:00:00-05:00"),
                        datetime.fromisoformat("2026-12-16T17:00:00-05:00"),
                        Decimal("6.5"), ("PLAY", "PASS"), "test")
        return replace(board, **changes)

    def test_latest_decision_including_pass_and_side_change(self):
        first = self.board()
        later = replace(first, observed=datetime.fromisoformat("2026-12-16T18:00:00-05:00"),
                        line=Decimal("5.5"), decisions=("PASS", "TOP PLAY"))
        self.assertEqual(g.select_picks([later, first]), [(later, "Under", "TOP PLAY")])
        last = replace(later, observed=datetime.fromisoformat("2026-12-16T18:30:00-05:00"),
                       decisions=("PASS", "PASS"))
        self.assertEqual(g.select_picks([first, last, later]), [])

    def test_archives_exclude_hypothetical_and_post_start(self):
        columns = ["market", "date", "away", "home", "start_et", "forecast_at_utc",
                   "quoted_at_utc", "line", "tier"]
        row = dict(zip(columns, ["fanduel_main", "2026-12-16", "LAK", "NJD",
                                 "2026-12-16T19:00:00-05:00", "2026-12-16T22:00:00+00:00",
                                 "2026-12-16T21:00:00+00:00", "6.5", "LEAN"]))
        with tempfile.TemporaryDirectory() as folder, patch.object(g, "ROOT", Path(folder)):
            path = Path(folder) / "daily.csv"
            with path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns)
                writer.writeheader()
                writer.writerows([row, dict(row, market="hypothetical"),
                                  dict(row, forecast_at_utc="2026-12-17T00:00:00+00:00"),
                                  dict(row, quoted_at_utc="2026-12-17T00:00:00+00:00")])
            boards = list(g.archive_boards(Path(folder)))
        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0].decisions, ("LEAN", ""))

    def test_published_report_and_locked_rows(self):
        text = """# NHL V2.4 picks — 2026-12-16
Last updated **2026-12-16 07:10 PM EST**
| 7:00 PM (locked) | LAK @ NJD | 6 | Over 6.5 | -110 | 50% | 50% | 50% | 50% | PLAY |
| 8:00 PM | NYR @ PHI | 6 | Over 5.5 | -110 | 50% | 50% | 50% | 50% | PASS |
| 8:00 PM | NYR @ PHI | 6 | Under 5.5 | -110 | 50% | 50% | 50% | 50% | PLAY |
"""
        boards = list(g.report_boards(text, "history"))
        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0].decisions, ("PASS", "PLAY"))

    def test_published_report_with_rest_column(self):
        text = """# NHL V2.5 picks — 2026-12-16
Last updated **2026-12-16 05:10 PM EST**
| 7:00 PM | LAK @ NJD | LAK: Road B2B | 3.00 | 3.20 | 6.35 | Over 5.5 | -110 | 55% | 55% | 55% | 55% | PLAY |
| 7:00 PM | LAK @ NJD | LAK: Road B2B | 3.00 | 3.20 | 6.35 | Under 5.5 | -110 | 45% | 45% | 45% | 45% | PASS |
"""
        boards = list(g.report_boards(text, "history"))
        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0].line, Decimal("5.5"))
        self.assertEqual(boards[0].decisions, ("PLAY", "PASS"))
        self.assertEqual(boards[0].version, "v2.5")

    def test_v3_report_ignores_upcoming_and_reads_decision_column(self):
        text = """# NHL V3.0 picks — 2026-12-16
Last updated **2026-12-16 05:10 PM EST**
| Dec 16 7:00 PM | LAK @ NJD | 3.00 | 3.20 | 6.35 | O5.5 (-110) | 55% | 55% | 55% | 55% | TOP PRIORITY | Reason |
| Dec 16 7:00 PM | LAK @ NJD | 3.00 | 3.20 | 6.35 | U5.5 (+100) | 45% | 45% | 45% | 45% | PASS | Reason |
| Dec 17 7:00 PM | BOS @ NJD | 3.00 | 3.20 | 6.35 | O5.5 (-110) | 55% | 55% | 55% | 55% | STRONG LEAN | Reason |
"""
        boards = list(g.report_boards(text, "history"))
        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0].decisions, ("TOP PRIORITY", "PASS"))

    def test_espn_finals_and_pending_games(self):
        def competitor(where, abbreviation, score):
            return {"homeAway": where, "team": {"abbreviation": abbreviation}, "score": str(score)}

        payload = {"events": [{"competitions": [
            {"status": {"type": {"completed": True}}, "competitors": [
                competitor("away", "LA", 3), competitor("home", "NJ", 4)]},
            {"status": {"type": {"completed": False}}, "competitors": [
                competitor("away", "NYR", 0), competitor("home", "PHI", 0)]},
        ]}]}
        with patch.object(g, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            finals = g.fetch_finals(date(2026, 12, 16))
        self.assertEqual(finals, {("LAK", "NJD"): (3, 4)})
        boards = [(self.board(), "Over", "PLAY"),
                  (self.board(away="NYR", home="PHI"), "Under", "LEAN")]
        rows = g.build_rows(boards, date(2026, 12, 17), lambda _: finals)
        self.assertEqual([r["result"] for r in rows], ["WIN", "PENDING"])
        self.assertEqual(g.grade(7, Decimal("7"), "Under"), "PUSH")
        self.assertEqual(g.grade(7, Decimal("6.5"), "Under"), "LOSS")

    def test_periods_and_percentage_exclude_push_pending(self):
        rows = [
            {"date": "2026-12-16", "tier": "PLAY", "side": "Over", "result": "WIN"},
            {"date": "2026-12-16", "tier": "PLAY", "side": "Over", "result": "PUSH"},
            {"date": "2026-12-16", "tier": "PLAY", "side": "Under", "result": "PENDING"},
            {"date": "2026-12-09", "tier": "LEAN", "side": "Over", "result": "LOSS"},
        ]
        result = g.performance(rows, date(2026, 12, 17))
        last_seven = result.split("## Last 7 Days")[1].split("## Season-to-Date")[0]
        self.assertIn("| All picks | 1 | 0 | 1 | 1 | 100.0% |", last_seven)
        self.assertIn("| LEAN | 0 | 1 | 0 | 0 | 0.0% |", result.split("## Season-to-Date")[1])

    def test_v25_section_lists_only_graded_v25_picks_with_final_scores(self):
        boards = [
            (self.board(version="v2.5"), "Over", "PLAY"),
            (self.board(away="NYR", home="PHI", version="v2.5"), "Under", "LEAN"),
            (self.board(away="STL", home="TBL", version="v2.4"), "Over", "PLAY"),
        ]
        finals = {("LAK", "NJD"): (0, 7), ("STL", "TBL"): (2, 1)}
        rows = g.build_rows(boards, date(2026, 12, 16), lambda _: finals)
        section = g.performance(rows, date(2026, 12, 16)).split("## Current V2.5 model")[1]
        self.assertIn("| Date | Matchup | Pick | Final | Result |", section)
        self.assertIn("| 2026-12-16 | LAK @ NJD | Over 6.5 | 0-7 | ✅ |", section)
        self.assertNotIn("NYR @ PHI", section)
        self.assertNotIn("STL @ TBL", section)


if __name__ == "__main__":
    unittest.main()
