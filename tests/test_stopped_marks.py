"""Horizon marks for trades stopped before a horizon, through the daily re-evaluation.

python3 -m unittest discover -s tests -p 'test_stopped_marks.py'
"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history, ledger  # noqa: E402
from pipeline.common import read_json, write_json  # noqa: E402

AS_OF = "2026-10-29"
PUBLISHED = "2026-10-30T06:05:00+00:00"  # before the 10-30 open: fills at session 1's open
STOP_SESSION = 13
SESSIONS = max(ledger.HORIZONS) + 4
EXIT_FIELDS = ("exit_date", "exit_pct", "exit_r", "exit_reason")
NO_RESULT = {"candidates": []}


def _days(n):
    out, d = [], dt.date(2026, 10, 29)
    while len(out) < n + 1:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _stock_bar(i, stop_session=STOP_SESSION):
    """Flat at 100 up to the stop session, which trades through the 91 stop; then it recovers."""
    if i == stop_session:
        return (99, 99.5, 90, 92, 1)
    if i < stop_session:
        return (100, 101, 99, 100, 1)
    return (109, 111, 108, 110, 1)


def _panel(tickers=("AAA",), stop_session=STOP_SESSION):
    """Session i is index i; index 0 is the pick date. SPY and RSP rise every session, so a
    benchmark measured at the stop date differs from one measured at the horizon date."""
    panel = {t: [_stock_bar(i, stop_session) for i in range(SESSIONS + 1)] for t in tickers}
    panel["SPY"] = [(400 + i - 0.5, 400 + i + 1, 400 + i - 1, 400 + i, 1) for i in range(SESSIONS + 1)]
    panel["RSP"] = [(50 + 0.1 * i - 0.05, 50 + 0.1 * i + 0.1, 50 + 0.1 * i - 0.1, 50 + 0.1 * i, 1)
                    for i in range(SESSIONS + 1)]
    return panel


def _pick(ticker="AAA"):
    """Close 100, ATR 2, stop 91, buy up to 101."""
    c = {"ticker": ticker, "setup": "breakout", "conviction": 3, "stop_atr": 4.5, "horizon_sessions": 126}
    lv = {"ref_close": 100, "atr": 2, "stop": 91, "entry_max": 101, "targets": [120]}
    return ledger.new_pick(AS_OF, c, lv, {}, "Tech", PUBLISHED)


def _bench_pct(series, session):
    return round(100 * (series[session][3] / series[1][0] - 1), 2)


def _run_through(root, session, panel):
    """One daily run whose stored history ends at `session`."""
    days = _days(SESSIONS)[:session + 1]
    window = {t: bars[:session + 1] for t, bars in panel.items()}
    with mock.patch.object(history, "load_panel", return_value=(days, window)):
        return {p["ticker"]: p for p in daily._update_ledger(root, AS_OF, NO_RESULT, {}, PUBLISHED)}


def _store(root, rows):
    write_json(os.path.join(root, "ledger.json"), rows)


def _stored_stopped(ticker="AAA"):
    """A row as stored by a run that saw the stop but no horizon (the backfill case)."""
    days = _days(SESSIONS)[:STOP_SESSION + 1]
    panel = _panel((ticker,))
    return ledger.evaluate(_pick(ticker), days, panel[ticker][:STOP_SESSION + 1],
                           panel["SPY"][:STOP_SESSION + 1], panel["RSP"][:STOP_SESSION + 1])


class StoppedRowDayByDay(unittest.TestCase):
    """Stop at session 13, one daily run per session, as the routine does."""

    @classmethod
    def setUpClass(cls):
        cls.panel = _panel()
        cls.by_session = {}
        with tempfile.TemporaryDirectory() as root:
            _store(root, [_pick()])
            for session in range(1, SESSIONS + 1):
                cls.by_session[session] = _run_through(root, session, cls.panel)["AAA"]

    def test_stop_is_recorded_at_session_13(self):
        row = self.by_session[STOP_SESSION]
        self.assertEqual(row["status"], "stopped")
        self.assertEqual(row["exit_reason"], "stop")
        self.assertEqual(row["exit_pct"], -9.2)  # stop 91 from entry 100, less 0.20% cost
        self.assertEqual(row["pct"], {})

    def test_no_mark_before_the_first_horizon(self):
        self.assertEqual(self.by_session[20]["pct"], {})
        self.assertEqual(self.by_session[20]["r"], {})

    def test_mark_appears_exactly_when_each_horizon_passes(self):
        expected = {20: set(), 21: {"21"}, 22: {"21"}, 41: {"21"}, 42: {"21", "42"},
                    62: {"21", "42"}, 63: {"21", "42", "63"}, 125: {"21", "42", "63"},
                    126: {"21", "42", "63", "126"}, SESSIONS: {"21", "42", "63", "126"}}
        for session, keys in expected.items():
            with self.subTest(session=session):
                self.assertEqual(set(self.by_session[session]["pct"]), keys)
                self.assertEqual(set(self.by_session[session]["r"]), keys)

    def test_after_63_sessions_own_pct_and_r_are_frozen_at_the_stop_exit(self):
        row = self.by_session[63]
        self.assertEqual(set(row["pct"]), {"21", "42", "63"})
        for h in ("21", "42", "63"):
            with self.subTest(horizon=h):
                self.assertEqual(row["pct"][h], row["exit_pct"])
                self.assertEqual(row["r"][h], row["exit_r"])

    def test_benchmarks_are_measured_to_the_horizon_date(self):
        row = self.by_session[SESSIONS]
        for h in ledger.HORIZONS:
            with self.subTest(horizon=h):
                self.assertEqual(row["rsp_pct"][str(h)], _bench_pct(self.panel["RSP"], h))
                self.assertEqual(row["spy_pct"][str(h)], _bench_pct(self.panel["SPY"], h))
        self.assertNotEqual(row["rsp_pct"]["63"], _bench_pct(self.panel["RSP"], STOP_SESSION))

    def test_rsp_63_is_the_rsp_return_to_session_63(self):
        self.assertEqual(self.by_session[63]["rsp_pct"]["63"], _bench_pct(self.panel["RSP"], 63))

    def test_exit_fields_never_change_once_set(self):
        first = {k: self.by_session[STOP_SESSION][k] for k in EXIT_FIELDS}
        self.assertTrue(all(v is not None for v in first.values()))
        for session in range(STOP_SESSION, SESSIONS + 1):
            with self.subTest(session=session):
                self.assertEqual({k: self.by_session[session][k] for k in EXIT_FIELDS}, first)


class StoppedRowExitFieldsAreKept(unittest.TestCase):
    def test_exit_fields_survive_a_later_run_whose_bars_no_longer_show_the_stop(self):
        with tempfile.TemporaryDirectory() as root:
            stored = _stored_stopped()
            _store(root, [stored])
            revised = _panel(stop_session=SESSIONS + 1)  # the stored stop session no longer trades at 91
            row = _run_through(root, 21, revised)["AAA"]
            self.assertEqual({k: row[k] for k in EXIT_FIELDS}, {k: stored[k] for k in EXIT_FIELDS})
            self.assertEqual(row["pct"]["21"], stored["exit_pct"])
            self.assertEqual(row["r"]["21"], stored["exit_r"])


class StoredRowsBackfill(unittest.TestCase):
    """Rows already stored as stopped with no horizon mark get it on the next run, unedited."""

    def test_one_stored_row_gets_the_21_mark(self):
        with tempfile.TemporaryDirectory() as root:
            stored = _stored_stopped()
            self.assertEqual(stored["pct"], {})
            _store(root, [stored])
            row = _run_through(root, 25, _panel())["AAA"]
            self.assertEqual(row["pct"], {"21": stored["exit_pct"]})
            self.assertEqual(row["r"], {"21": stored["exit_r"]})
            self.assertEqual(row["rsp_pct"]["21"], _bench_pct(_panel()["RSP"], 21))
            on_disk = {r["ticker"]: r for r in read_json(os.path.join(root, "ledger.json"))}
            self.assertEqual(on_disk["AAA"]["pct"], {"21": stored["exit_pct"]})

    def test_three_stored_rows_count_three_at_21(self):
        tickers = ("AAA", "BBB", "CCC")
        with tempfile.TemporaryDirectory() as root:
            _store(root, [_stored_stopped(t) for t in tickers])
            rows = _run_through(root, 25, _panel(tickers))
            self.assertEqual({t: set(rows[t]["pct"]) for t in tickers}, {t: {"21"} for t in tickers})
            self.assertEqual(ledger.stats(list(rows.values()))["all"]["n_21"], 3)

    def test_no_stored_rows_is_an_empty_ledger(self):
        with tempfile.TemporaryDirectory() as root:
            _store(root, [])
            self.assertEqual(_run_through(root, 25, _panel()), {})


if __name__ == "__main__":
    unittest.main()
