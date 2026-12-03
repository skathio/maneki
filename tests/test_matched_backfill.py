"""Every agent pick gets a matched control row, the past ones included: a pick stored before
matched rows existed gets its row on the next publish, built from that day's own stored run
(runs/<as_of>/features.json for the levels, market.json for the SPY gate), never from today's.
A day whose files are missing or malformed is skipped with a log event and never fails the publish.

python3 -m unittest discover -s tests -p 'test_matched_backfill.py'
"""
import contextlib
import io
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_control_every_regime as ctl  # noqa: E402
from pipeline.common import write_json  # noqa: E402

PAST = ctl.YESTERDAY
EARLIER = "2026-10-27"
EVENT_RE = re.compile(r"\[\d\d:\d\d:\d\d\] (\S+)")


def _past_feats(**overrides):
    """The past day's table: DDD closed at 50 with ATR 1 (today's table says 100 and 2)."""
    return {"DDD": ctl._feat(**{"close": 50.0, "atr": 1.0, "tags": [], **overrides})}


def _store_run(root, as_of=PAST, feats=None, gate=False, market=None):
    """Write the stored run of a past day. `feats`/`market` False leaves that file out."""
    run = os.path.join(root, "runs", as_of)
    if feats is not False:
        write_json(os.path.join(run, "features.json"), _past_feats() if feats is None else feats)
    if market is not False:
        write_json(os.path.join(run, "market.json"),
                   {"benchmarks": {"SPY": {"risk_on_gate": gate}}} if market is None else market)


def _publish(root, picks, risk_on=True):
    """(control rows, logged events) of one control update for today."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rows = ctl._run(root, picks, risk_on)
    return rows, {m.group(1) for m in map(EVENT_RE.match, err.getvalue().splitlines()) if m}


def _matched(rows, as_of=PAST):
    return {r["ticker"]: r for r in rows if r["as_of"] == as_of and r.get("source") == "matched"}


def _past_pick(ticker="DDD", as_of=PAST, **fields):
    pick = ctl._ledger_pick(ticker, setup="base", as_of=as_of)
    pick.update(fields)
    return pick


class PastPicksGetAMatchedRow(unittest.TestCase):
    def test_past_pick_gets_a_matched_row_at_that_days_levels(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            rows, _ = _publish(root, [_past_pick()])
            row = _matched(rows)["DDD"]
            self.assertEqual(row["id"], f"{PAST}:DDD:matched")
            self.assertEqual((row["setup"], row["source"], row["picked"]), ("base", "matched", True))
            self.assertEqual(row["stop_atr"], ctl.ledger.CONTROL_STOP_ATR)
            self.assertEqual(row["stop"], 45.5)        # 4.5 ATR below that day's 50, not today's 100
            self.assertEqual(row["entry_max"], 50.5)   # +0.5 ATR

    def test_row_stores_that_days_gate_not_todays(self):
        for gate in (True, False):
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as root:
                _store_run(root, gate=gate)
                rows, _ = _publish(root, [_past_pick()], risk_on=not gate)
                self.assertIs(_matched(rows)["DDD"]["gate_on"], gate)

    def test_row_keeps_the_picks_publish_time_sector_and_size_scale(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            pick = _past_pick(published_utc="2026-10-29T06:00:00+00:00", sector="Health", size_scale=0.25)
            row = _matched(_publish(root, [pick])[0])["DDD"]
            self.assertEqual((row["published_utc"], row["sector"], row["size_scale"]),
                             ("2026-10-29T06:00:00+00:00", "Health", 0.25))

    def test_todays_pick_and_a_past_pick_each_get_one(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            rows, _ = _publish(root, [_past_pick(), ctl._ledger_pick("EEE", setup="base")])
            self.assertEqual(set(_matched(rows)), {"DDD"})
            self.assertEqual(set(_matched(rows, ctl.AS_OF)), {"EEE"})

    def test_no_past_picks_adds_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            rows, _ = _publish(root, [])
            self.assertEqual([r for r in rows if r["source"] == "matched"], [])

    def test_a_second_publish_adds_no_second_row_and_rewrites_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            first = _matched(_publish(root, [_past_pick()])[0])["DDD"]
            _store_run(root, feats=_past_feats(close=80.0), gate=True)  # the stored run changed since
            rows, _ = _publish(root, [_past_pick()])
            self.assertEqual([r for r in rows if r["source"] == "matched"], [first])

    def test_pick_of_other_rules_gets_none(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            rows, _ = _publish(root, [_past_pick(rules_version="v1")])
            self.assertEqual(_matched(rows), {})

    def test_pick_dated_after_the_published_day_gets_none(self):
        later = "2026-10-30"
        with tempfile.TemporaryDirectory() as root:
            _store_run(root, as_of=later)
            rows, _ = _publish(root, [_past_pick(as_of=later)])
            self.assertEqual(_matched(rows, later), {})


class OneOpenMatchedRowPerTicker(unittest.TestCase):
    def test_matched_row_still_open_on_the_pick_date_blocks_it(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            write_json(os.path.join(root, "control.json"), [ctl._stored_row("DDD", "matched", as_of=EARLIER, setup="base")])
            rows, _ = _publish(root, [_past_pick()])
            self.assertEqual(_matched(rows), {})

    def test_matched_row_closed_before_the_pick_date_does_not_block_it(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            old = ctl._stored_row("DDD", "matched", as_of="2026-10-20", setup="base")
            old.update(status="stopped", entry_date="2026-10-21", exit_date=EARLIER)
            old["pct"] = {str(max(ctl.ledger.HORIZONS)): -9.0}  # fully marked: nothing left to evaluate
            write_json(os.path.join(root, "control.json"), [old])
            rows, _ = _publish(root, [_past_pick()])
            self.assertEqual(set(_matched(rows)), {"DDD"})

    def test_open_signal_row_does_not_block_it(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            write_json(os.path.join(root, "control.json"), [ctl._stored_row("DDD", "signal", as_of=EARLIER)])
            rows, _ = _publish(root, [_past_pick()])
            self.assertEqual(set(_matched(rows)), {"DDD"})

    def test_two_past_picks_of_one_ticker_keep_one_open_row(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            _store_run(root, as_of=EARLIER)
            rows, _ = _publish(root, [_past_pick(as_of=EARLIER), _past_pick()])
            self.assertEqual([r["as_of"] for r in rows if r["source"] == "matched"], [EARLIER])


class UnreadableDayIsSkipped(unittest.TestCase):
    def _baseline(self):
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            return _publish(root, [_past_pick()])[1]

    def _assert_skipped(self, **run):
        baseline = self._baseline()
        with tempfile.TemporaryDirectory() as root:
            _store_run(root, **run)
            rows, events = _publish(root, [_past_pick(), ctl._ledger_pick("EEE", setup="base")])
            self.assertEqual(_matched(rows), {})
            self.assertEqual(set(_matched(rows, ctl.AS_OF)), {"EEE"})  # the publish went through
            self.assertTrue(events - baseline, f"no log event beyond a normal publish: {sorted(events)}")

    def test_features_file_missing(self):
        self._assert_skipped(feats=False)

    def test_features_file_unparseable(self):
        baseline = self._baseline()
        with tempfile.TemporaryDirectory() as root:
            _store_run(root)
            with open(os.path.join(root, "runs", PAST, "features.json"), "w") as fh:
                fh.write("{not json")
            rows, events = _publish(root, [_past_pick()])
            self.assertEqual(_matched(rows), {})
            self.assertTrue(events - baseline)

    def test_features_file_malformed(self):
        for label, feats in (("a list", [1, 2]), ("entries not objects", {"DDD": 5}),
                             ("ticker absent", {"AAA": ctl._feat()}),
                             ("close a string", _past_feats(close="50")),
                             ("atr missing", {"DDD": {"close": 50.0}}),
                             ("atr zero", _past_feats(atr=0)),
                             ("close a bool", _past_feats(close=True))):
            with self.subTest(label):
                self._assert_skipped(feats=feats)

    def test_market_file_missing(self):
        self._assert_skipped(market=False)

    def test_market_file_malformed(self):
        for label, market in (("a list", []), ("no benchmarks", {}), ("benchmarks a list", {"benchmarks": []}),
                              ("SPY null", {"benchmarks": {"SPY": None}}),
                              ("gate a string", {"benchmarks": {"SPY": {"risk_on_gate": "yes"}}}),
                              ("gate missing", {"benchmarks": {"SPY": {}}})):
            with self.subTest(label):
                self._assert_skipped(market=market)


if __name__ == "__main__":
    unittest.main()
