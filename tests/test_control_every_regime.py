"""Control arm in every regime: gate recorded per row, matched rows per pick, per-source open rows,
and control stats split by source and gate.

python3 -m unittest discover -s tests -p 'test_control_every_regime.py'
"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history, ledger  # noqa: E402
from pipeline.common import write_json  # noqa: E402

AS_OF = "2026-10-29"
YESTERDAY = "2026-10-28"
PUBLISHED = "2026-10-30T06:05:00+00:00"
TICKERS = ("AAA", "BBB", "CCC", "DDD", "EEE")


def _feat(**overrides):
    """Close 100, ATR 2, in context, breakout on volume."""
    f = {"eligible": True, "close": 100.0, "atr": 2.0, "trend_stack": True, "rs_rising": True,
         "ext_ema21_atr": 1.5, "tags": ["breakout", "volume_surge"]}
    f.update(overrides)
    return f


def _feats():
    """AAA breakout, BBB pullback reclaim, CCC breakout, DDD and EEE no mechanical trigger."""
    return {"AAA": _feat(), "BBB": _feat(tags=["pullback_reclaim"]), "CCC": _feat(),
            "DDD": _feat(tags=[]), "EEE": _feat(tags=["base"])}


def _ledger_pick(ticker, setup="breakout", as_of=AS_OF):
    """An agent pick at its own levels (3 ATR stop, 0.25 ATR chase), unlike the control's."""
    c = {"ticker": ticker, "setup": setup, "conviction": 4, "stop_atr": 3.0, "horizon_sessions": 63}
    lv = {"ref_close": 100, "atr": 2, "stop": 94, "entry_max": 100.5, "targets": [120], "position_pct": 10.0}
    return ledger.new_pick(as_of, c, lv, _feat(), "Tech", PUBLISHED)


def _stored_row(ticker, source, as_of=YESTERDAY, setup="breakout", gate_on=True, picked=False):
    """A control row stored by an earlier run, still open (pending)."""
    c = {"ticker": ticker, "setup": setup, "conviction": 0, "stop_atr": ledger.CONTROL_STOP_ATR,
         "horizon_sessions": max(ledger.HORIZONS)}
    lv = {"ref_close": 100, "atr": 2, "stop": 91, "entry_max": 101, "targets": [120]}
    row = ledger.new_pick(as_of, c, lv, _feat(), "Tech", "2026-10-29T06:05:00+00:00")
    row.update(source=source, gate_on=gate_on, picked=picked)
    return row


def _run(root, picks, risk_on, earnings=None, feats=None):
    days = [dt.date(2026, 10, 29)]
    panel = {t: [(100, 101, 99, 100, 1)] for t in TICKERS + ("SPY", "RSP")}
    with mock.patch.object(history, "load_panel", return_value=(days, panel)):
        return daily._update_control(root, AS_OF, feats or _feats(), risk_on, earnings or {}, {}, picks, PUBLISHED)


def _today(rows, source):
    return {r["ticker"]: r for r in rows if r["as_of"] == AS_OF and r.get("source") == source}


class SignalRowsInEveryRegime(unittest.TestCase):
    def test_gate_off_day_still_records_the_in_context_signals(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _today(_run(root, [], risk_on=False), "signal")
            self.assertEqual({t: r["setup"] for t, r in rows.items()},
                             {"AAA": "breakout", "BBB": "pullback_reclaim", "CCC": "breakout"})

    def test_gate_off_rows_store_gate_on_false(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _today(_run(root, [], risk_on=False), "signal")
            self.assertTrue(rows)
            for t, r in rows.items():
                with self.subTest(ticker=t):
                    self.assertIs(r["gate_on"], False)

    def test_gate_on_rows_store_gate_on_true(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _today(_run(root, [], risk_on=True), "signal")
            self.assertEqual(set(rows), {"AAA", "BBB", "CCC"})
            for t, r in rows.items():
                with self.subTest(ticker=t):
                    self.assertIs(r["gate_on"], True)

    def test_gate_does_not_change_which_names_signal(self):
        with tempfile.TemporaryDirectory() as on_root, tempfile.TemporaryDirectory() as off_root:
            on = _today(_run(on_root, [], risk_on=True), "signal")
            off = _today(_run(off_root, [], risk_on=False), "signal")
            self.assertEqual(set(off), {"AAA", "BBB", "CCC"})
            self.assertEqual({t: r["setup"] for t, r in on.items()}, {t: r["setup"] for t, r in off.items()})

    def test_every_signal_row_carries_source_signal(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, [], risk_on=False)
            self.assertEqual(len(rows), 3)
            self.assertEqual({r["source"] for r in rows}, {"signal"})

    def test_no_signal_and_no_pick_is_an_empty_control(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, [], risk_on=False, feats={"DDD": _feat(tags=[])})
            self.assertEqual(rows, [])

    def test_signal_rows_keep_the_fixed_control_levels_with_the_gate_off(self):
        with tempfile.TemporaryDirectory() as root:
            row = _today(_run(root, [], risk_on=False), "signal")["AAA"]
            self.assertEqual(row["stop"], 91.0)       # 4.5 ATR below 100
            self.assertEqual(row["entry_max"], 101.0)  # +0.5 ATR


class MatchedRows(unittest.TestCase):
    def test_pick_with_no_trigger_gets_a_matched_row_with_its_own_setup(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, [_ledger_pick("DDD", setup="base")], risk_on=False)
            matched = _today(rows, "matched")
            self.assertEqual(set(matched), {"DDD"})
            self.assertEqual(matched["DDD"]["setup"], "base")
            self.assertNotIn("DDD", _today(rows, "signal"))

    def test_matched_row_uses_fixed_control_levels_not_the_picks(self):
        with tempfile.TemporaryDirectory() as root:
            row = _today(_run(root, [_ledger_pick("DDD", setup="base")], risk_on=True), "matched")["DDD"]
            self.assertEqual(row["stop_atr"], ledger.CONTROL_STOP_ATR)
            self.assertEqual(row["stop"], 91.0)        # 4.5 ATR, not the pick's 3 ATR (94)
            self.assertEqual(row["entry_max"], 101.0)  # +0.5 ATR, not the pick's 100.5

    def test_pick_with_a_trigger_gets_both_a_signal_row_and_a_matched_row(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, [_ledger_pick("AAA", setup="pullback_reclaim")], risk_on=True)
            self.assertIn("AAA", _today(rows, "signal"))
            self.assertEqual(_today(rows, "signal")["AAA"]["setup"], "breakout")
            self.assertEqual(_today(rows, "matched")["AAA"]["setup"], "pullback_reclaim")

    def test_every_pick_gets_exactly_one_matched_row(self):
        picks = [_ledger_pick("AAA"), _ledger_pick("DDD", setup="base"), _ledger_pick("EEE", setup="base")]
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, picks, risk_on=False)
            matched = [r for r in rows if r["source"] == "matched"]
            self.assertEqual(sorted(r["ticker"] for r in matched), ["AAA", "DDD", "EEE"])

    def test_no_picks_means_no_matched_rows(self):
        with tempfile.TemporaryDirectory() as root:
            rows = _run(root, [], risk_on=True)
            self.assertEqual([r for r in rows if r["source"] == "matched"], [])

    def test_matched_rows_store_the_days_gate(self):
        for gate in (True, False):
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as root:
                row = _today(_run(root, [_ledger_pick("DDD", setup="base")], risk_on=gate), "matched")["DDD"]
                self.assertIs(row["gate_on"], gate)

    def test_republish_keeps_one_matched_row_per_pick(self):
        picks = [_ledger_pick("DDD", setup="base")]
        with tempfile.TemporaryDirectory() as root:
            _run(root, picks, risk_on=False)
            rows = _run(root, picks, risk_on=False)
            self.assertEqual(sum(r["source"] == "matched" and r["ticker"] == "DDD" for r in rows), 1)


class OneOpenRowPerTickerWithinSource(unittest.TestCase):
    def test_open_signal_row_does_not_block_a_matched_row(self):
        with tempfile.TemporaryDirectory() as root:
            write_json(os.path.join(root, "control.json"), [_stored_row("BBB", "signal")])
            rows = _run(root, [_ledger_pick("BBB", setup="pullback_reclaim")], risk_on=True)
            self.assertIn("BBB", _today(rows, "matched"))

    def test_open_signal_row_still_blocks_a_second_signal_row(self):
        with tempfile.TemporaryDirectory() as root:
            write_json(os.path.join(root, "control.json"), [_stored_row("BBB", "signal")])
            rows = _run(root, [_ledger_pick("BBB", setup="pullback_reclaim")], risk_on=True)
            self.assertNotIn("BBB", _today(rows, "signal"))
            self.assertIn("AAA", _today(rows, "signal"))

    def test_open_matched_row_does_not_block_a_signal_row(self):
        with tempfile.TemporaryDirectory() as root:
            write_json(os.path.join(root, "control.json"), [_stored_row("AAA", "matched")])
            rows = _run(root, [], risk_on=False)
            self.assertIn("AAA", _today(rows, "signal"))

    def test_open_matched_row_blocks_a_second_matched_row(self):
        with tempfile.TemporaryDirectory() as root:
            write_json(os.path.join(root, "control.json"), [_stored_row("DDD", "matched", setup="base")])
            rows = _run(root, [_ledger_pick("DDD", setup="base")], risk_on=False)
            self.assertNotIn("DDD", _today(rows, "matched"))
            self.assertEqual(sum(r["source"] == "matched" and r["ticker"] == "DDD" for r in rows), 1)


def _stat_rows():
    """Signal: 2 gate on (1 breakout picked, 1 pullback passed on), 3 gate off (1 breakout picked,
    2 breakouts passed on). Matched: 2 rows, flagged picked and set as breakouts, which must
    leak into none of the signal groups."""
    sig = [("S1", "breakout", True, True), ("S2", "pullback_reclaim", True, False),
           ("S3", "breakout", False, True), ("S4", "breakout", False, False), ("S5", "breakout", False, False)]
    rows = [_stored_row(t, "signal", AS_OF, setup, gate, picked) for t, setup, gate, picked in sig]
    rows += [_stored_row(t, "matched", AS_OF, "breakout", gate, True) for t, gate in (("M1", True), ("M2", False))]
    return rows


class ControlStats(unittest.TestCase):
    def test_all_picked_and_unpicked_count_signal_rows_only(self):
        s = ledger.control_stats(_stat_rows())
        self.assertEqual((s["all"]["picks"], s["picked"]["picks"], s["unpicked"]["picks"]), (5, 2, 3))

    def test_by_setup_counts_signal_rows_only(self):
        s = ledger.control_stats(_stat_rows())["by_setup"]
        self.assertEqual(s["Breakout · picked"]["picks"], 2)
        self.assertEqual(s["Breakout · passed on"]["picks"], 2)
        self.assertEqual(s["Pullback · passed on"]["picks"], 1)
        self.assertEqual(s["Pullback · picked"]["picks"], 0)

    def test_by_gate_splits_signal_rows_by_gate(self):
        s = ledger.control_stats(_stat_rows())
        self.assertEqual(set(s["by_gate"]), {"gate on", "gate off"})
        self.assertEqual(s["by_gate"]["gate on"]["picks"], 2)
        self.assertEqual(s["by_gate"]["gate off"]["picks"], 3)

    def test_matched_summarizes_matched_rows(self):
        s = ledger.control_stats(_stat_rows())
        self.assertEqual(s["matched"]["picks"], 2)
        self.assertEqual(s["matched"], ledger.summarize([r for r in _stat_rows() if r["source"] == "matched"]))

    def test_new_groups_flag_small_samples(self):
        s = ledger.control_stats(_stat_rows())
        for group in (s["by_gate"]["gate on"], s["by_gate"]["gate off"], s["matched"]):
            self.assertIs(group["low_sample"], True)

    def test_no_rows(self):
        s = ledger.control_stats([])
        for group in (s["all"], s["by_gate"]["gate on"], s["by_gate"]["gate off"], s["matched"]):
            self.assertEqual(group["picks"], 0)

    def test_one_matched_row_only(self):
        s = ledger.control_stats([_stored_row("M1", "matched", AS_OF, picked=True)])
        self.assertEqual((s["all"]["picks"], s["matched"]["picks"]), (0, 1))
        self.assertEqual((s["by_gate"]["gate on"]["picks"], s["by_gate"]["gate off"]["picks"]), (0, 0))

    def test_one_signal_row_with_the_gate_off(self):
        s = ledger.control_stats([_stored_row("S1", "signal", AS_OF, gate_on=False)])
        self.assertEqual((s["all"]["picks"], s["matched"]["picks"]), (1, 0))
        self.assertEqual((s["by_gate"]["gate on"]["picks"], s["by_gate"]["gate off"]["picks"]), (0, 1))

    def test_rule_says_the_gate_is_recorded_not_required(self):
        rule = ledger.control_stats([])["rule"]
        self.assertIn("recorded", rule.lower())
        self.assertNotIn("SPY gate on, trend stacked", rule)


if __name__ == "__main__":
    unittest.main()
