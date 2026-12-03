"""Defences around the record's reads of stored runs, the watch arm and the account series:
inputs the happy-path tests never send."""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pipeline import account, ledger, runs, watch  # noqa: E402
from pipeline.common import write_json  # noqa: E402


def _run(root, as_of, analysis):
    write_json(os.path.join(root, "runs", as_of, "analysis.json"), analysis)


def _quiet(fn, *args):
    with contextlib.redirect_stderr(io.StringIO()):
        return fn(*args)


def _days(first, n):
    start = dt.date.fromisoformat(first)
    return [start + dt.timedelta(days=i) for i in range(n)]


def _bar(close):
    return (close, close, close, close, 1000)


ROWS = [{"as_of": "2026-11-01", "entry": 100.0, "entry_date": "2026-11-02"}]


class RunDirectoryNames(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_exit_reviews_skip_a_dir_that_is_not_a_date(self):
        _run(self.root, "2026-11-1x", {"reviews": [{"ticker": "ABC", "action": "exit"}]})
        self.assertEqual(_quiet(runs.exit_reviews, self.root, ROWS), {})

    def test_exit_reviews_read_a_date_dir(self):
        _run(self.root, "2026-11-10", {"reviews": [{"ticker": "ABC", "action": "exit"}]})
        self.assertEqual(list(_quiet(runs.exit_reviews, self.root, ROWS)), ["ABC"])

    def test_list_mentions_skip_a_dir_that_is_not_a_date(self):
        _run(self.root, "2026-11-1x", {"watchlist": [{"ticker": "ABC"}], "avoid": []})
        self.assertEqual(_quiet(runs.list_mentions, self.root, watch.LISTS, "2026-10-30", "2026-12-01"), [])


class ReviewAndListTickers(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_exit_review_ticker_is_upper_cased(self):
        _run(self.root, "2026-11-10", {"reviews": [{"ticker": "abc", "action": "exit"}]})
        self.assertEqual(list(_quiet(runs.exit_reviews, self.root, ROWS)), ["ABC"])

    def test_exit_review_ticker_that_is_not_a_ticker_is_dropped(self):
        _run(self.root, "2026-11-10", {"reviews": [{"ticker": "../X", "action": "exit"},
                                                   {"ticker": "ABC\n", "action": "exit"},
                                                   {"ticker": "", "action": "exit"}]})
        self.assertEqual(_quiet(runs.exit_reviews, self.root, ROWS), {})

    def test_list_ticker_with_a_trailing_newline_skips_the_day(self):
        _run(self.root, "2026-11-10", {"watchlist": [{"ticker": "ABC\n"}], "avoid": []})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got = runs.list_mentions(self.root, watch.LISTS, "2026-10-30", "2026-12-01")
        self.assertEqual(got, [])
        self.assertIn("watch.analysis_malformed", err.getvalue())


class RulesBoundary(unittest.TestCase):
    def test_watch_uses_the_ledgers_rules_start(self):
        self.assertEqual(ledger.RULES_START, "2026-10-30")
        self.assertIs(watch.RULES_START, ledger.RULES_START)


class WatchRowsOutsideTheWindow(unittest.TestCase):
    """A row whose as-of close has left the stored window keeps its stored marks."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        _run(self.root, "2026-11-02", {"watchlist": [{"ticker": "OLD"}], "avoid": []})
        _run(self.root, "2026-11-10", {"watchlist": [{"ticker": "NEW"}], "avoid": []})
        self.days = _days("2026-11-10", 30)
        self.panel = {t: [_bar(100.0 + i) for i in range(30)] for t in ("OLD", "NEW", "SPY", "RSP")}
        self.old = {"list": "watchlist", "ticker": "OLD", "as_of": "2026-11-02", "close": 50.0,
                    "pct": {"21": 3.0}, "spy_pct": {"21": 1.0}, "rsp_pct": {"21": 0.5}}

    def _update(self):
        with mock.patch.object(watch.history, "load_panel", return_value=(self.days, self.panel)):
            rows = _quiet(watch.update, self.root, "2026-12-09", lambda bars, f, a: bars)
        return {r["ticker"]: r for r in rows}

    def test_stored_marks_are_kept(self):
        write_json(os.path.join(self.root, "watch.json"), [self.old])
        self.assertEqual(self._update()["OLD"], self.old)

    def test_a_row_in_the_window_is_rebuilt_not_copied(self):
        stale = {"list": "watchlist", "ticker": "NEW", "as_of": "2026-11-10", "close": 1.0,
                 "pct": {"21": 99.0}, "spy_pct": {}, "rsp_pct": {}}
        write_json(os.path.join(self.root, "watch.json"), [self.old, stale])
        new = self._update()["NEW"]
        self.assertEqual(new["close"], 100.0)
        self.assertEqual(new["pct"]["21"], 21.0)

    def test_no_stored_file_leaves_the_row_unmarked(self):
        self.assertEqual(self._update()["OLD"]["pct"], {})

    def test_stored_file_that_is_not_a_list_is_ignored(self):
        write_json(os.path.join(self.root, "watch.json"), {"OLD": self.old})
        self.assertEqual(self._update()["OLD"]["pct"], {})

    def test_unreadable_stored_file_does_not_fail(self):
        with open(os.path.join(self.root, "watch.json"), "w") as fh:
            fh.write("{not json")
        self.assertEqual(self._update()["OLD"]["pct"], {})

    def test_malformed_stored_rows_are_ignored(self):
        bad = [dict(self.old, pct=5), dict(self.old, list=["watchlist"]), dict(self.old, close="50"),
               dict(self.old, rsp_pct={"21": "x"})]
        write_json(os.path.join(self.root, "watch.json"), ["x", {"ticker": "OLD"}, *bad])
        self.assertEqual(self._update()["OLD"]["pct"], {})
        write_json(os.path.join(self.root, "watch.json"), [*bad, self.old])
        self.assertEqual(self._update()["OLD"], self.old)


class AccountPathOutsideTheWindow(unittest.TestCase):
    """An exited position whose entry has left the window is one frozen point, not re-marked."""

    def setUp(self):
        self.days = _days("2026-11-10", 30)
        self.bars = [_bar(120.0 + i) for i in range(30)]
        self.row = {"as_of": "2026-11-01", "entry_date": "2026-11-02", "entry": 100.0,
                    "exit_date": "2026-11-20", "exit_pct": -8.2, "rsp_pct": {"21": 1.5, "42": 2.5}}

    def test_one_frozen_point_at_the_window_start(self):
        self.assertEqual(account._path(self.row, self.days, self.bars, self.bars), {"2026-11-10": (-8.2, 2.5)})

    def test_no_stored_rsp_gives_no_benchmark(self):
        self.row["rsp_pct"] = {}
        self.assertEqual(account._path(self.row, self.days, self.bars, self.bars), {"2026-11-10": (-8.2, None)})

    def test_entry_inside_the_window_is_still_marked_from_closes(self):
        self.row["entry_date"] = "2026-11-10"
        self.row["as_of"] = "2026-11-09"
        path = account._path(self.row, self.days, self.bars, self.bars)
        self.assertEqual(path["2026-11-10"][0], 100 * (120.0 / 100.0 - 1) - 100 * ledger.COST_FRACTION)


if __name__ == "__main__":
    unittest.main()
