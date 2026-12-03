"""Account-level series: the dashboard ledger payload's `account`, one point per day from the first
v2 entry to `updated`, with the book as a non-compounded sum of position_pct/100 x each position's
net % from entry (frozen after exit, cash 0), an unscaled book, and RSP at the same weights.

python3 -m unittest discover -s tests -p 'test_account_series.py'
"""
import contextlib
import datetime as dt
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history, ledger  # noqa: E402
from pipeline.common import read_json, write_json  # noqa: E402

COST_PCT = 100 * ledger.COST_FRACTION
POINT_KEYS = {"date", "gross_pct", "book_pct", "book_unscaled_pct", "rsp_same_weights_pct"}
REGIME = {"label": "neutral", "exposure": "minimal", "summary": "test", "evidence": []}
TOL = 0.02  # the payload may round to 2 decimals


def _calendar(first, sessions):
    out, d = [], dt.date.fromisoformat(first)
    while len(out) < sessions:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = _calendar("2026-11-02", 60)
TODAY = 30


def _day(i):
    return DAYS[i].isoformat()


# Closes per calendar index. CCC trades down to 1 on session DIP (a stop) and keeps rallying after.
CLOSE = {"AAA": lambda i: 100.0 + i, "BBB": lambda i: 80.0 - 0.2 * i, "CCC": lambda i: 50.0 + i,
         "DDD": lambda i: 60.0 + i, "SPY": lambda i: 400.0 + i, "RSP": lambda i: 200.0 + 0.4 * i}
OPEN_GAP = {"AAA": -0.5, "BBB": 0.3, "CCC": -0.5, "DDD": -0.5, "SPY": -1.0, "RSP": -0.3}
DIP = 8


def _bar(ticker, i):
    close = CLOSE[ticker](i)
    o = close + OPEN_GAP[ticker]
    low = 1.0 if ticker == "CCC" and i == DIP else min(o, close) - 0.5
    return (o, max(o, close) + 0.5, low, close, 1)


def _panel(today):
    return {t: [_bar(t, i) for i in range(today + 1)] for t in CLOSE}


def _pick(ticker, as_of_i, position_pct, size_scale=None, stop=10.0, entry_max=1e6):
    c = {"ticker": ticker, "setup": "breakout", "conviction": 3, "stop_atr": 4.0, "horizon_sessions": 126}
    lv = {"ref_close": CLOSE[ticker](as_of_i), "atr": 2.0, "stop": stop, "entry_max": entry_max,
          "targets": [1e6], "position_pct": position_pct}
    return ledger.new_pick(_day(as_of_i), c, lv, {"tags": []}, "Tech", None, size_scale)


def _write_today(root, today):
    run = daily.run_dir(root, _day(today))
    write_json(os.path.join(run, "features.json"), {
        t: {"eligible": True, "close": CLOSE[t](today), "atr": 2.0, "trend_stack": False, "rs_rising": False,
            "ext_ema21_atr": 1.5, "tags": []} for t in ("AAA", "BBB", "CCC", "DDD")})
    write_json(os.path.join(run, "market.json"), {
        "benchmarks": {"SPY": {"risk_on_gate": False}}, "sectors": [], "macro": {}, "baseline_regime": {},
        "universe": {}, "tag_counts": {}, "breadth": {}})
    write_json(os.path.join(run, "earnings.json"), {})
    write_json(os.path.join(run, "analysis.json"), {
        "as_of": _day(today), "contract": "v2", "prompt_version": "test", "candidates": [], "regime": REGIME,
        "watchlist": [], "avoid": []})


def _publish(picks, today=TODAY):
    """Publish day `today` with `picks` stored in ledger.json. Returns (payload, stored ledger rows)."""
    with tempfile.TemporaryDirectory() as root:
        write_json(os.path.join(root, "universe.json"), {"fetched": dt.date.today().isoformat(), "members": {}})
        write_json(os.path.join(root, "ledger.json"), picks)
        _write_today(root, today)
        with mock.patch.object(history, "load_panel", return_value=(DAYS[:today + 1], _panel(today))), \
                contextlib.redirect_stderr(io.StringIO()):
            daily.publish(root, _day(today), encrypt=False)
        payload = read_json(os.path.join(root, "dashboard", "ledger.json"))
        rows = {r["ticker"]: r for r in read_json(os.path.join(root, "ledger.json"))}
        return payload, rows


def _points(payload):
    acc = payload["account"]
    if isinstance(acc, dict):  # the series may sit under one key of an object
        acc = next((v for v in acc.values() if isinstance(v, list)), [])
    return list(acc or [])


def _at(points, i):
    return next(p for p in points if p["date"] == _day(i))


def _net(row, i):
    """A position's net % from its entry open to the close of calendar index i."""
    return 100 * (CLOSE[row["ticker"]](i) / row["entry"] - 1) - COST_PCT


def _rsp(row, i):
    entry_i = [d.isoformat() for d in DAYS].index(row["entry_date"])
    return 100 * (CLOSE["RSP"](i) / _bar("RSP", entry_i)[0] - 1)


class Span(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # AAA enters on session 3 (picked day 2); BBB enters on session 11 (picked day 10).
        cls.payload, cls.rows = _publish([_pick("AAA", 2, 2.0), _pick("BBB", 10, 3.0)])
        cls.points = _points(cls.payload)

    def test_payload_has_account(self):
        self.assertIn("account", self.payload)
        self.assertTrue(self.points)

    def test_points_hold_the_stated_fields(self):
        for p in self.points:
            self.assertTrue(POINT_KEYS <= set(p), p)

    def test_series_starts_at_the_first_entry(self):
        self.assertEqual(self.rows["AAA"]["entry_date"], _day(3))
        self.assertEqual(self.points[0]["date"], _day(3))

    def test_series_ends_at_updated(self):
        self.assertEqual(self.payload["updated"], _day(TODAY))
        self.assertEqual(self.points[-1]["date"], _day(TODAY))

    def test_every_session_in_the_span_has_one_point_in_order(self):
        dates = [p["date"] for p in self.points]
        self.assertEqual(dates, sorted(set(dates)))
        for i in range(3, TODAY + 1):
            self.assertIn(_day(i), dates)


class Book(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload, cls.rows = _publish([_pick("AAA", 2, 2.0), _pick("BBB", 10, 3.0)])
        cls.points = _points(cls.payload)

    def test_not_yet_entered_position_counts_as_cash(self):
        aaa = self.rows["AAA"]
        for i in (3, 7, 10):
            self.assertAlmostEqual(_at(self.points, i)["book_pct"], 2.0 / 100 * _net(aaa, i), delta=TOL)

    def test_book_is_the_sum_of_weight_times_net_pct(self):
        aaa, bbb = self.rows["AAA"], self.rows["BBB"]
        for i in (11, 20, TODAY):
            want = 2.0 / 100 * _net(aaa, i) + 3.0 / 100 * _net(bbb, i)
            self.assertAlmostEqual(_at(self.points, i)["book_pct"], want, delta=TOL)

    def test_latest_book_reconciles_with_the_position_marks(self):
        want = sum(r["position_pct"] / 100 * r["mark"]["pct"] for r in self.rows.values())
        self.assertAlmostEqual(self.points[-1]["book_pct"], want, delta=TOL)

    def test_book_reconciles_with_the_21_session_mark(self):
        aaa, bbb = self.rows["AAA"], self.rows["BBB"]
        day21 = 3 + 21 - 1
        want = 2.0 / 100 * aaa["pct"]["21"] + 3.0 / 100 * _net(bbb, day21)
        self.assertAlmostEqual(_at(self.points, day21)["book_pct"], want, delta=TOL)

    def test_gross_is_the_sum_of_position_pct_held(self):
        self.assertAlmostEqual(_at(self.points, 5)["gross_pct"], 2.0, delta=TOL)
        self.assertAlmostEqual(_at(self.points, TODAY)["gross_pct"], 5.0, delta=TOL)


class OnePosition(unittest.TestCase):
    def test_single_position_book_is_weight_times_net(self):
        payload, rows = _publish([_pick("AAA", 2, 4.0)])
        points = _points(payload)
        self.assertEqual(points[0]["date"], _day(3))
        for i in (3, 15, TODAY):
            self.assertAlmostEqual(_at(points, i)["book_pct"], 4.0 / 100 * _net(rows["AAA"], i), delta=TOL)


class NoPositions(unittest.TestCase):
    def test_no_picks_gives_an_empty_series(self):
        payload, _ = _publish([])
        self.assertIn("account", payload)
        self.assertEqual(_points(payload), [])

    def test_unfilled_pick_gives_an_empty_series(self):
        payload, rows = _publish([_pick("DDD", 2, 2.0, entry_max=1.0)])
        self.assertEqual(rows["DDD"]["status"], "not_filled")
        self.assertEqual(_points(payload), [])

    def test_unfilled_pick_does_not_start_the_series_or_count(self):
        payload, rows = _publish([_pick("DDD", 1, 5.0, entry_max=1.0), _pick("AAA", 4, 2.0)])
        points = _points(payload)
        self.assertEqual(points[0]["date"], _day(5))
        self.assertAlmostEqual(points[-1]["book_pct"], 2.0 / 100 * _net(rows["AAA"], TODAY), delta=TOL)


class FrozenAfterExit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # CCC is stopped on session DIP, then rallies; AAA stays open.
        cls.payload, cls.rows = _publish([_pick("CCC", 2, 2.0, stop=40.0), _pick("AAA", 2, 3.0)])
        cls.points = _points(cls.payload)

    def test_fixture_stops_ccc(self):
        self.assertEqual(self.rows["CCC"]["status"], "stopped")
        self.assertEqual(self.rows["CCC"]["exit_date"], _day(DIP))

    def test_stopped_position_contributes_its_exit_pct_after_exit(self):
        ccc, aaa = self.rows["CCC"], self.rows["AAA"]
        for i in (DIP + 1, DIP + 10, TODAY):
            want = 2.0 / 100 * ccc["exit_pct"] + 3.0 / 100 * _net(aaa, i)
            self.assertAlmostEqual(_at(self.points, i)["book_pct"], want, delta=TOL)

    def test_stopped_position_is_not_marked_to_the_later_rally(self):
        ccc = self.rows["CCC"]
        live = 2.0 / 100 * _net(ccc, TODAY) + 3.0 / 100 * _net(self.rows["AAA"], TODAY)
        self.assertGreater(abs(self.points[-1]["book_pct"] - live), 10 * TOL)


class Unscaled(unittest.TestCase):
    def _book_and_unscaled(self, size_scale):
        payload, rows = _publish([_pick("AAA", 2, 2.0, size_scale=size_scale)])
        last = _points(payload)[-1]
        return last["book_pct"], last["book_unscaled_pct"], _net(rows["AAA"], TODAY)

    def test_weight_divided_by_size_scale(self):
        _, unscaled, net = self._book_and_unscaled(0.25)
        self.assertAlmostEqual(unscaled, 2.0 / 0.25 / 100 * net, delta=4 * TOL)

    def test_size_scale_one_matches_book(self):
        book, unscaled, _ = self._book_and_unscaled(1.0)
        self.assertAlmostEqual(unscaled, book, delta=TOL)

    def test_size_scale_just_above_zero_still_divides(self):
        _, unscaled, net = self._book_and_unscaled(0.01)
        self.assertAlmostEqual(unscaled, 2.0 / 0.01 / 100 * net, delta=100 * TOL)

    def test_null_size_scale_leaves_weight_unchanged(self):
        book, unscaled, net = self._book_and_unscaled(None)
        self.assertAlmostEqual(unscaled, book, delta=TOL)
        self.assertAlmostEqual(unscaled, 2.0 / 100 * net, delta=TOL)

    def test_zero_size_scale_leaves_weight_unchanged(self):
        book, unscaled, _ = self._book_and_unscaled(0)
        self.assertAlmostEqual(unscaled, book, delta=TOL)

    def test_negative_size_scale_leaves_weight_unchanged(self):
        book, unscaled, _ = self._book_and_unscaled(-0.01)
        self.assertAlmostEqual(unscaled, book, delta=TOL)

    def test_mixed_scales_unscale_each_position_on_its_own(self):
        payload, rows = _publish([_pick("AAA", 2, 2.0, size_scale=0.5), _pick("BBB", 2, 3.0, size_scale=None)])
        last = _points(payload)[-1]
        want = 4.0 / 100 * _net(rows["AAA"], TODAY) + 3.0 / 100 * _net(rows["BBB"], TODAY)
        self.assertAlmostEqual(last["book_unscaled_pct"], want, delta=2 * TOL)

    def test_book_uses_the_stored_position_pct_not_the_unscaled_one(self):
        book, _, net = self._book_and_unscaled(0.25)
        self.assertAlmostEqual(book, 2.0 / 100 * net, delta=TOL)


class RspSameWeights(unittest.TestCase):
    def test_latest_reconciles_with_the_position_marks(self):
        payload, rows = _publish([_pick("AAA", 2, 2.0), _pick("BBB", 10, 3.0)])
        want = sum(r["position_pct"] / 100 * r["mark"]["rsp_pct"] for r in rows.values())
        self.assertAlmostEqual(_points(payload)[-1]["rsp_same_weights_pct"], want, delta=TOL)

    def test_reconciles_with_the_21_session_rsp_mark(self):
        payload, rows = _publish([_pick("AAA", 2, 2.0)])
        aaa = rows["AAA"]
        self.assertAlmostEqual(_at(_points(payload), 3 + 21 - 1)["rsp_same_weights_pct"],
                               2.0 / 100 * aaa["rsp_pct"]["21"], delta=TOL)

    def test_each_position_uses_its_own_window(self):
        payload, rows = _publish([_pick("AAA", 2, 2.0), _pick("BBB", 10, 3.0)])
        want = 2.0 / 100 * _rsp(rows["AAA"], 20) + 3.0 / 100 * _rsp(rows["BBB"], 20)
        self.assertAlmostEqual(_at(_points(payload), 20)["rsp_same_weights_pct"], want, delta=TOL)

    def test_before_the_second_entry_only_the_first_window_counts(self):
        payload, rows = _publish([_pick("AAA", 2, 2.0), _pick("BBB", 10, 3.0)])
        self.assertAlmostEqual(_at(_points(payload), 7)["rsp_same_weights_pct"],
                               2.0 / 100 * _rsp(rows["AAA"], 7), delta=TOL)


if __name__ == "__main__":
    unittest.main()
