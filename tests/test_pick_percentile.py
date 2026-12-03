"""Same-day percentile per ledger pick: the pick's close-to-close forward return ranked within its
day's in-context set (runs/<as_of>/features.json), through a real publish, and its summary.

python3 -m unittest discover -s tests -p 'test_pick_percentile.py'
"""
import contextlib
import datetime as dt
import io
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history, ledger  # noqa: E402
from pipeline import features as feat_mod  # noqa: E402
from pipeline.common import read_json, write_json  # noqa: E402

AS_OF = "2026-10-29"
PUBLISHED = "2026-10-30T06:05:00+00:00"  # before the 10-30 open: fills at session 1's open
PICK = "PCK"
PICK_RET, BELOW, ABOVE = 0.10, 0.05, 0.20
MIN_SET = 20
EVENT_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] (\S+)")


def _days(sessions):
    out, d = [], dt.date.fromisoformat(AS_OF)
    while len(out) < sessions + 1:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _feat(**overrides):
    """An in-context name: eligible, trend stacked, RS rising, not extended."""
    f = {"eligible": True, "close": 100.0, "atr": 2.0, "trend_stack": True, "rs_rising": True,
         "ext_ema21_atr": 1.5, "tags": []}
    f.update(overrides)
    return f


def _bars(ret, sessions, dip_at=None):
    """Close 100 on the pick date; every later session opens at 100.5 (so an open-based return
    differs from a close-based one) and closes at 100 * (1 + ret). `ret` None: no bars after it.
    `dip_at`: that session trades down to 80, through the pick's 91 stop."""
    first = (100.0, 100.0, 100.0, 100.0, 1)
    if ret is None:
        return [first] + [None] * sessions
    close = 100.0 * (1 + ret)
    later = (100.5, max(100.5, close) + 0.5, min(100.5, close) - 0.5, close, 1)
    return [first] + [(100.5, 101.0, 80.0, close, 1) if i == dip_at else later for i in range(1, sessions + 1)]


def _names(below=10, equal=0, above=10, **extra):
    """{ticker: (features, forward return)} of other names, around the pick's 10% return."""
    out, i = {}, 0
    for count, ret in ((below, BELOW), (equal, PICK_RET), (above, ABOVE)):
        for _ in range(count):
            out[f"N{i:02d}"] = (_feat(), ret)
            i += 1
    out.update(extra)
    return out


def _pick(entry_max=101.0):
    """Close 100, ATR 2, stop 91."""
    c = {"ticker": PICK, "setup": "breakout", "conviction": 3, "stop_atr": 4.5, "horizon_sessions": 126}
    lv = {"ref_close": 100, "atr": 2, "stop": 91, "entry_max": entry_max, "targets": [120]}
    return ledger.new_pick(AS_OF, c, lv, _feat(), "Tech", PUBLISHED)


def _write_today(root, today):
    run = daily.run_dir(root, today)
    write_json(os.path.join(run, "features.json"), {})
    write_json(os.path.join(run, "market.json"), {
        "benchmarks": {"SPY": {"risk_on_gate": False}}, "sectors": [], "macro": {}, "baseline_regime": {},
        "universe": {}, "tag_counts": {}, "breadth": {}})
    write_json(os.path.join(run, "analysis.json"), {
        "as_of": today, "contract": "v2", "prompt_version": "test", "candidates": [],
        "regime": {"label": "neutral", "exposure": "minimal", "summary": "test", "evidence": []}})
    write_json(os.path.join(root, "universe.json"), {"fetched": dt.date.today().isoformat(), "members": {}})


def _publish(root, names, sessions=21, pick_feat="in", features_text=None, pick=None, dip_at=None):
    """Publish a day `sessions` after the pick date and return (stored pick row, logged event names).

    `names`: other tickers of the pick date. `pick_feat`: "in" (in context), "absent" (not in
    features.json) or a features dict. `features_text`: raw file text in place of the generated
    file, or "" to leave it out."""
    days = _days(sessions)
    today = days[-1].isoformat()
    panel = {t: _bars(ret, sessions) for t, (_, ret) in names.items()}
    panel[PICK] = _bars(PICK_RET, sessions, dip_at)
    panel["SPY"] = panel["RSP"] = _bars(0.0, sessions)
    feats = {t: f for t, (f, _) in names.items()}
    if pick_feat != "absent":
        feats[PICK] = _feat() if pick_feat == "in" else pick_feat
    path = os.path.join(daily.run_dir(root, AS_OF), "features.json")
    if features_text is None:
        write_json(path, feats)
    elif features_text:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(features_text)
    _write_today(root, today)
    write_json(os.path.join(root, "ledger.json"), [pick or _pick()])
    err = io.StringIO()
    with mock.patch.object(history, "load_panel", return_value=(days, panel)), contextlib.redirect_stderr(err):
        daily.publish(root, today, encrypt=False)
    rows = {r["id"]: r for r in read_json(os.path.join(root, "ledger.json"))}
    events = {m.group(1) for m in map(EVENT_RE.match, err.getvalue().splitlines()) if m}
    return rows[f"{AS_OF}:{PICK}"], events


def _pctile(**kwargs):
    with tempfile.TemporaryDirectory() as root:
        row, _ = _publish(root, **kwargs)
    return row.get("pctile")


class PercentileValue(unittest.TestCase):
    def assertPctile(self, pctile, expected, key="21"):
        self.assertIsInstance(pctile, dict)
        self.assertIsNotNone(pctile.get(key))
        self.assertAlmostEqual(pctile[key], expected, delta=0.5)

    def test_median_name_is_50(self):
        self.assertPctile(_pctile(names=_names(10, 0, 10)), 50)

    def test_ties_count_half(self):
        # 8 below, 4 tied, 8 above: 40 if ties counted none, 60 if counted in full.
        self.assertPctile(_pctile(names=_names(8, 4, 8)), 50)

    def test_every_name_tied_is_50(self):
        # Also proves no costs and the as-of close: either would move the pick off its ties.
        self.assertPctile(_pctile(names=_names(0, 24, 0)), 50)

    def test_best_return_ranks_near_100(self):
        pctile = _pctile(names=_names(22, 0, 0))
        self.assertGreaterEqual(pctile["21"], 95)
        self.assertLessEqual(pctile["21"], 100)

    def test_worst_return_ranks_near_0(self):
        pctile = _pctile(names=_names(0, 0, 22))
        self.assertGreaterEqual(pctile["21"], 0)
        self.assertLessEqual(pctile["21"], 5)

    def test_return_ignores_the_stop(self):
        # The pick trades through its stop at session 5 but closes at the median at the horizon.
        self.assertPctile(_pctile(names=_names(10, 0, 10), dip_at=5), 50)

    def test_not_filled_pick_still_gets_a_percentile(self):
        # Opens at 100.5, above a 100.2 limit: never filled, still ranked on its as-of close.
        self.assertPctile(_pctile(names=_names(10, 0, 10), pick=_pick(entry_max=100.2)), 50)

    def test_pick_is_not_counted_twice(self):
        # 15 below, 5 above: 73.8 with the pick once in the set, 75 against the others; twice gives 72.7.
        pctile = _pctile(names=_names(15, 0, 5))
        self.assertTrue(any(abs(pctile["21"] - v) <= 0.6 for v in (73.81, 75.0)), pctile)


class InContextSet(unittest.TestCase):
    def test_out_of_context_names_are_left_out(self):
        # Each would rank above the pick and pull a median 50 down to about 47.6 if counted.
        for name, feat in (("ineligible", _feat(eligible=False)), ("no_trend_stack", _feat(trend_stack=False)),
                           ("rs_not_rising", _feat(rs_rising=False)),
                           ("extended", _feat(ext_ema21_atr=feat_mod.MAX_EXT_ATR + 0.01))):
            with self.subTest(name):
                pctile = _pctile(names=_names(10, 0, 10, OUT=(feat, ABOVE)))
                self.assertAlmostEqual(pctile["21"], 50, delta=0.5)

    def test_extension_at_the_limit_is_in_context(self):
        # 10 below, 9 above plus one above at exactly MAX_EXT_ATR: 50 only if that one counts.
        names = _names(10, 0, 9, EDGE=(_feat(ext_ema21_atr=feat_mod.MAX_EXT_ATR), ABOVE))
        self.assertAlmostEqual(_pctile(names=names)["21"], 50, delta=0.5)

    def test_pick_outside_the_set_is_added(self):
        for label, pick_feat in (("not in features.json", "absent"), ("not in context", _feat(rs_rising=False))):
            with self.subTest(label):
                pctile = _pctile(names=_names(10, 0, 10), pick_feat=pick_feat)
                self.assertAlmostEqual(pctile["21"], 50, delta=0.5)


class SetSizeLimit(unittest.TestCase):
    def assertNull(self, pctile, key="21"):
        self.assertIsInstance(pctile, dict)
        self.assertIn(key, pctile)
        self.assertIsNone(pctile[key])

    def test_no_other_names_is_null(self):
        self.assertNull(_pctile(names={}))

    def test_one_other_name_is_null(self):
        self.assertNull(_pctile(names=_names(1, 0, 0)))

    def test_below_twenty_names_is_null(self):
        # 18 others and the pick: 19 names, short of 20 whether or not the pick counts.
        self.assertNull(_pctile(names=_names(9, 0, 9)))

    def test_twenty_names_has_a_percentile(self):
        # 20 others: at least 20 names whether or not the pick counts.
        pctile = _pctile(names=_names(10, 0, 10))
        self.assertIsNotNone(pctile["21"])

    def test_names_without_a_horizon_return_do_not_count(self):
        # 24 in context, 6 without bars after the pick date: 18 with a return, so null.
        names = _names(9, 0, 9, **{f"X{i}": (_feat(), None) for i in range(6)})
        self.assertNull(_pctile(names=names))


class HorizonsPassed(unittest.TestCase):
    def test_only_passed_horizons_get_a_value(self):
        pctile = _pctile(names=_names(10, 0, 10), sessions=21)
        self.assertAlmostEqual(pctile["21"], 50, delta=0.5)
        for h in ("42", "63", "126"):
            with self.subTest(horizon=h):
                self.assertIsNone(pctile.get(h))

    def test_each_passed_horizon_gets_a_value(self):
        pctile = _pctile(names=_names(10, 0, 10), sessions=42)
        for h in ("21", "42"):
            with self.subTest(horizon=h):
                self.assertAlmostEqual(pctile[h], 50, delta=0.5)
        self.assertIsNone(pctile.get("63"))


class UnreadableFeatures(unittest.TestCase):
    """A missing, unparseable or malformed features.json makes that day's percentile null and
    logs an event, and the publish still completes."""

    def _baseline_events(self):
        with tempfile.TemporaryDirectory() as root:
            _, events = _publish(root, names=_names(10, 0, 10))
        return events

    def test_bad_file_is_null_and_logged(self):
        baseline = self._baseline_events()
        for label, text in (("missing", ""), ("unparseable", "{not json"), ("truncated", '{"N00": {"elig'),
                            ("list", "[1, 2, 3]"), ("string", '"features"'), ("number", "42")):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                row, events = _publish(root, names=_names(10, 0, 10), features_text=text)
                self.assertIn("21", row.get("pctile") or {})
                self.assertIsNone(row["pctile"]["21"])
                self.assertTrue(events - baseline, f"no log event beyond a normal publish: {sorted(events)}")
                self.assertIn("21", row["pct"])  # the rest of the row is still evaluated

    def test_wrong_field_types_never_fail_the_publish(self):
        names = _names(10, 0, 10, BAD=({"eligible": True, "trend_stack": True, "rs_rising": True,
                                        "ext_ema21_atr": "wide"}, ABOVE))
        with tempfile.TemporaryDirectory() as root:
            row, _ = _publish(root, names=names)
        value = (row.get("pctile") or {}).get("21")
        self.assertTrue(value is None or 0 <= value <= 100, value)


def _summary_row(pctile=None, ticker="AAA"):
    row = _pick()
    row.update(ticker=ticker, id=f"{AS_OF}:{ticker}", status="open", entry=100.5, entry_date="2026-10-30")
    if pctile is not None:
        row["pctile"] = pctile
    return row


class SummarizePercentile(unittest.TestCase):
    def test_every_horizon_is_reported(self):
        out = ledger.summarize([_summary_row({"21": 40.0})])
        for h in ledger.HORIZONS:
            with self.subTest(horizon=h):
                self.assertIn(f"avg_pctile_{h}", out)
                self.assertIn(f"n_pctile_{h}", out)

    def test_no_rows(self):
        out = ledger.summarize([])
        for h in ledger.HORIZONS:
            with self.subTest(horizon=h):
                self.assertEqual(out[f"n_pctile_{h}"], 0)
                self.assertIsNone(out[f"avg_pctile_{h}"])

    def test_one_row(self):
        out = ledger.summarize([_summary_row({"21": 40.0})])
        self.assertEqual(out["n_pctile_21"], 1)
        self.assertAlmostEqual(out["avg_pctile_21"], 40.0)
        self.assertEqual(out["n_pctile_42"], 0)
        self.assertIsNone(out["avg_pctile_42"])

    def test_null_percentiles_are_not_counted(self):
        rows = [_summary_row({"21": 40.0}, "AAA"), _summary_row({"21": None}, "BBB"),
                _summary_row({"21": 70.0, "42": 30.0}, "CCC")]
        out = ledger.summarize(rows)
        self.assertEqual(out["n_pctile_21"], 2)
        self.assertAlmostEqual(out["avg_pctile_21"], 55.0)
        self.assertEqual(out["n_pctile_42"], 1)
        self.assertAlmostEqual(out["avg_pctile_42"], 30.0)

    def test_rows_stored_before_percentiles_existed(self):
        out = ledger.summarize([_summary_row(None, "AAA"), _summary_row({"21": 60.0}, "BBB")])
        self.assertEqual(out["n_pctile_21"], 1)
        self.assertAlmostEqual(out["avg_pctile_21"], 60.0)


if __name__ == "__main__":
    unittest.main()
