"""Watchlist and avoid shadow rows: the first mention of a ticker in either list under rules v2
becomes a row in the data root's watch.json, marked close to close at each horizon, and the
dashboard ledger payload summarizes each list.

python3 -m unittest discover -s tests -p 'test_watch_shadow.py'
"""
import contextlib
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history  # noqa: E402
from pipeline.common import read_json, write_json  # noqa: E402

V2_START = "2026-10-30"  # rules v2 start
TICKERS = ("AAA", "BBB", "CCC", "PCK")
LISTS = ("watchlist", "avoid")
EVENT_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] (\S+)")
REGIME = {"label": "neutral", "exposure": "minimal", "summary": "test", "evidence": []}


def _calendar(first, sessions):
    out, d = [], dt.date.fromisoformat(first)
    while len(out) < sessions:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = _calendar("2026-10-26", 300)
V2 = [d.isoformat() for d in DAYS].index(V2_START)


def _day(i):
    return DAYS[i].isoformat()


def _linear(i):
    """Default close on calendar index i: 50 + i, so every start day has its own return."""
    return 50.0 + i


def _bar(close):
    """Opens 10% above the close and trades down to 1: an open-based or stopped mark would differ."""
    return (close * 1.1, close * 1.2, 1.0, close, 1)


def _feats(today, closes):
    return {t: {"eligible": True, "close": closes.get(t, _linear)(today), "atr": 2.0, "trend_stack": False,
                "rs_rising": False, "ext_ema21_atr": 1.5, "tags": []} for t in TICKERS}


def _analysis(as_of, lists=None):
    lists = lists or {}
    return {"as_of": as_of, "contract": "v2", "prompt_version": "test", "candidates": [], "regime": REGIME,
            "watchlist": [{"ticker": t, "trigger": "test", "note": "test"} for t in lists.get("watchlist", ())],
            "avoid": [{"ticker": t, "reason": "test"} for t in lists.get("avoid", ())]}


def _write_run(root, i, closes, lists=None, text=None):
    """runs/<day i>/ with features, market, earnings and analysis.json: `lists` as JSON, or the raw
    `text` ("" leaves analysis.json out)."""
    run = daily.run_dir(root, _day(i))
    write_json(os.path.join(run, "features.json"), _feats(i, closes))
    write_json(os.path.join(run, "market.json"), {
        "benchmarks": {"SPY": {"risk_on_gate": False}}, "sectors": [], "macro": {}, "baseline_regime": {},
        "universe": {}, "tag_counts": {}, "breadth": {}})
    write_json(os.path.join(run, "earnings.json"), {})
    path = os.path.join(run, "analysis.json")
    if text is None:
        write_json(path, _analysis(_day(i), lists))
    elif text:
        with open(path, "w") as fh:
            fh.write(text)


def _panel(today, closes):
    series = {"SPY": lambda i: 100.0 + 0.5 * i, "RSP": lambda i: 200.0 - 0.25 * i, **closes}
    return {t: [_bar(series.get(t, _linear)(i)) for i in range(today + 1)] for t in (*TICKERS, "SPY", "RSP")}


def _publish(root, today, mentions=None, raw=None, closes=None, today_lists=None):
    """Store each {day: {list: [tickers]}} run and each {day: text} raw analysis.json, then publish
    day `today` with the panel cut there. Returns the logged event names."""
    closes = closes or {}
    write_json(os.path.join(root, "universe.json"), {"fetched": dt.date.today().isoformat(), "members": {}})
    if not os.path.exists(os.path.join(root, "ledger.json")):
        write_json(os.path.join(root, "ledger.json"), [])
    for i, lists in (mentions or {}).items():
        _write_run(root, i, closes, lists)
    for i, text in (raw or {}).items():
        _write_run(root, i, closes, text=text)
    _write_run(root, today, closes, today_lists)
    err = io.StringIO()
    with mock.patch.object(history, "load_panel", return_value=(DAYS[:today + 1], _panel(today, closes))), \
            contextlib.redirect_stderr(err):
        daily.publish(root, _day(today), encrypt=False)
    return {m.group(1) for m in map(EVENT_RE.match, err.getvalue().splitlines()) if m}


def _stored(root):
    rows = read_json(os.path.join(root, "watch.json"))
    if isinstance(rows, dict):
        rows = [r for v in rows.values() if isinstance(v, list) for r in v]
    return rows


def _rows(today, mentions=None, **kwargs):
    with tempfile.TemporaryDirectory() as root:
        _publish(root, today, mentions, **kwargs)
        return _stored(root) or []


def _pick(rows, lst, ticker):
    return sorted((r for r in rows if r["list"] == lst and r["ticker"] == ticker), key=lambda r: r["as_of"])


def _pct(start, end, close=_linear):
    return 100 * (close(end) / close(start) - 1)


class FileAndShape(unittest.TestCase):
    def test_publish_writes_watch_json_in_the_data_root(self):
        with tempfile.TemporaryDirectory() as root:
            _publish(root, V2 + 30, {V2 + 2: {"watchlist": ["AAA"]}})
            self.assertTrue(os.path.isfile(os.path.join(root, "watch.json")))
            self.assertEqual(len(_stored(root)), 1)

    def test_row_holds_the_stated_fields(self):
        row = _pick(_rows(V2 + 30, {V2 + 2: {"watchlist": ["AAA"]}}), "watchlist", "AAA")[0]
        self.assertEqual(row["as_of"], _day(V2 + 2))
        for field in ("pct", "spy_pct", "rsp_pct"):
            with self.subTest(field=field):
                self.assertIsInstance(row[field], dict)

    def test_row_holds_the_as_of_close(self):
        row = _pick(_rows(V2 + 30, {V2 + 2: {"avoid": ["AAA"]}}), "avoid", "AAA")[0]
        scalars = [v for v in row.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        self.assertTrue(any(abs(v - _linear(V2 + 2)) <= 0.01 for v in scalars), row)

    def test_no_mentions_no_rows(self):
        self.assertEqual(_rows(V2 + 30), [])


class FirstMention(unittest.TestCase):
    def test_one_mention_one_row_per_list(self):
        for lst in LISTS:
            with self.subTest(list=lst):
                rows = _rows(V2 + 30, {V2 + 2: {lst: ["AAA"]}})
                self.assertEqual([(r["list"], r["ticker"]) for r in rows], [(lst, "AAA")])

    def test_later_mentions_while_open_add_no_row(self):
        rows = _rows(V2 + 30, {V2 + 2: {"watchlist": ["AAA"]}, V2 + 5: {"watchlist": ["AAA"]},
                               V2 + 9: {"watchlist": ["AAA"]}})
        self.assertEqual([r["as_of"] for r in _pick(rows, "watchlist", "AAA")], [_day(V2 + 2)])

    def test_twice_in_one_day_is_one_row(self):
        rows = _rows(V2 + 30, {V2 + 2: {"avoid": ["AAA", "AAA"]}})
        self.assertEqual(len(_pick(rows, "avoid", "AAA")), 1)

    def test_each_list_keeps_its_own_row(self):
        rows = _rows(V2 + 30, {V2 + 2: {"watchlist": ["AAA"], "avoid": ["AAA"]},
                               V2 + 5: {"avoid": ["BBB"]}, V2 + 7: {"watchlist": ["BBB"]}})
        self.assertEqual(len(rows), 4)
        self.assertEqual(_pick(rows, "avoid", "BBB")[0]["as_of"], _day(V2 + 5))
        self.assertEqual(_pick(rows, "watchlist", "BBB")[0]["as_of"], _day(V2 + 7))

    def test_each_ticker_gets_its_row(self):
        rows = _rows(V2 + 30, {V2 + 2: {"watchlist": ["AAA", "BBB", "CCC"]}})
        self.assertEqual(sorted(r["ticker"] for r in rows), ["AAA", "BBB", "CCC"])

    def test_todays_mention_becomes_a_row(self):
        rows = _rows(V2 + 30, today_lists={"watchlist": ["AAA"]})
        self.assertEqual([r["as_of"] for r in _pick(rows, "watchlist", "AAA")], [_day(V2 + 30)])

    def test_republish_gives_the_same_rows(self):
        with tempfile.TemporaryDirectory() as root:
            mentions = {V2 + 2: {"watchlist": ["AAA"]}, V2 + 4: {"avoid": ["BBB"]}}
            _publish(root, V2 + 30, mentions)
            first = _stored(root)
            _publish(root, V2 + 30, mentions)
            self.assertEqual(json.dumps(_stored(root), sort_keys=True), json.dumps(first, sort_keys=True))


class RulesV2Only(unittest.TestCase):
    def test_mention_before_v2_makes_no_row(self):
        self.assertEqual(_rows(V2 + 30, {V2 - 1: {"watchlist": ["AAA"]}}), [])

    def test_mention_on_the_first_v2_day_counts(self):
        rows = _rows(V2 + 30, {V2: {"watchlist": ["AAA"]}})
        self.assertEqual([r["as_of"] for r in rows], [V2_START])

    def test_first_v2_mention_counts_after_a_pre_v2_one(self):
        rows = _rows(V2 + 30, {V2 - 1: {"avoid": ["AAA"]}, V2 + 3: {"avoid": ["AAA"]}})
        self.assertEqual([r["as_of"] for r in rows], [_day(V2 + 3)])


class ReEntry(unittest.TestCase):
    """A new row for the same list and ticker starts only once the previous row has passed 126
    sessions."""

    def _starts(self, second, third=None):
        mentions = {V2: {"watchlist": ["AAA"]}, V2 + second: {"watchlist": ["AAA"]}}
        if third is not None:
            mentions[V2 + third] = {"watchlist": ["AAA"]}
        return [r["as_of"] for r in _pick(_rows(V2 + 140, mentions), "watchlist", "AAA")]

    def test_before_126_sessions_no_new_row(self):
        for second in (1, 63, 125):
            with self.subTest(sessions=second):
                self.assertEqual(self._starts(second), [V2_START])

    def test_at_and_after_126_sessions_a_new_row(self):
        for second in (126, 127):
            with self.subTest(sessions=second):
                self.assertEqual(self._starts(second), [V2_START, _day(V2 + second)])

    def test_counted_from_the_previous_row_not_the_ignored_mention(self):
        self.assertEqual(self._starts(60, 126), [V2_START, _day(V2 + 126)])

    def test_other_list_is_not_blocked(self):
        rows = _rows(V2 + 140, {V2: {"watchlist": ["AAA"]}, V2 + 10: {"avoid": ["AAA"]}})
        self.assertEqual([r["as_of"] for r in _pick(rows, "avoid", "AAA")], [_day(V2 + 10)])


class CloseToCloseMarks(unittest.TestCase):
    START = V2 + 2

    def _row(self, today, lst="watchlist"):
        return _pick(_rows(today, {self.START: {lst: ["AAA"]}}), lst, "AAA")[0]

    def test_horizon_mark_is_close_to_close_with_no_costs(self):
        row = self._row(self.START + 21)
        self.assertAlmostEqual(row["pct"]["21"], _pct(self.START, self.START + 21), delta=0.01)

    def test_benchmarks_are_close_to_close_from_the_as_of_close(self):
        row = self._row(self.START + 21)
        spy, rsp = (lambda i: 100.0 + 0.5 * i), (lambda i: 200.0 - 0.25 * i)
        self.assertAlmostEqual(row["spy_pct"]["21"], _pct(self.START, self.START + 21, spy), delta=0.01)
        self.assertAlmostEqual(row["rsp_pct"]["21"], _pct(self.START, self.START + 21, rsp), delta=0.01)

    def test_no_mark_before_the_horizon(self):
        row = self._row(self.START + 20)
        for field in ("pct", "spy_pct", "rsp_pct"):
            with self.subTest(field=field):
                self.assertIsNone(row[field].get("21"))

    def test_every_passed_horizon_is_marked(self):
        row = self._row(self.START + 126, "avoid")
        for h in (21, 42, 63, 126):
            with self.subTest(horizon=h):
                self.assertAlmostEqual(row["pct"][str(h)], _pct(self.START, self.START + h), delta=0.01)

    def test_only_passed_horizons_are_marked(self):
        row = self._row(self.START + 62)
        self.assertIsNotNone(row["pct"].get("42"))
        self.assertIsNone(row["pct"].get("63"))
        self.assertIsNone(row["pct"].get("126"))

    def test_no_stop_on_a_deep_drop(self):
        # Closes fall 60% after the as-of close and every bar trades down to 1: still marked at the close.
        drop = {"AAA": lambda i: 50.0 if i <= self.START else 20.0}
        rows = _rows(self.START + 42, {self.START: {"watchlist": ["AAA"]}}, closes=drop)
        row = _pick(rows, "watchlist", "AAA")[0]
        self.assertAlmostEqual(row["pct"]["21"], -60.0, delta=0.01)
        self.assertAlmostEqual(row["pct"]["42"], -60.0, delta=0.01)


def _numbers(obj):
    if isinstance(obj, dict):
        return [n for v in obj.values() for n in _numbers(v)]
    if isinstance(obj, list):
        return [n for v in obj for n in _numbers(v)]
    return [obj] if isinstance(obj, (int, float)) and not isinstance(obj, bool) else []


def _flat(start, ret):
    """Close 100 to `start`, then 100 * (1 + ret)."""
    return lambda i: 100.0 if i <= start else 100.0 * (1 + ret)


class WatchSummary(unittest.TestCase):
    START = V2 + 2

    def _watch(self, mentions, closes=None, today=None):
        closes = {"RSP": _flat(self.START, 0.05), **(closes or {})}
        with tempfile.TemporaryDirectory() as root:
            _publish(root, today or self.START + 21, mentions, closes=closes)
            return read_json(os.path.join(root, "dashboard", "ledger.json"))["watch"]

    def assertHas(self, numbers, value):
        self.assertTrue(any(abs(n - value) <= 0.01 for n in numbers), f"{value} not in {numbers}")

    def test_both_lists_are_summarized_with_no_rows(self):
        watch = self._watch({})
        for lst in LISTS:
            with self.subTest(list=lst):
                self.assertIs(watch[lst]["low_sample"], True)

    def test_one_row_is_low_sample(self):
        watch = self._watch({self.START: {"avoid": ["AAA"]}}, {"AAA": _flat(self.START, 0.10)})
        self.assertIs(watch["avoid"]["low_sample"], True)
        self.assertHas(_numbers(watch["avoid"]), 1)

    def test_each_list_reports_n_average_vs_rsp_and_beat_rsp(self):
        # Watchlist: +10% and -2% against RSP +5%: n 2, average 4, vs RSP -1, 50% beat RSP.
        # Avoid: -20%: n 1, average -20, vs RSP -25, none beat RSP.
        closes = {"AAA": _flat(self.START, 0.10), "BBB": _flat(self.START, -0.02), "CCC": _flat(self.START, -0.20)}
        watch = self._watch({self.START: {"watchlist": ["AAA", "BBB"], "avoid": ["CCC"]}}, closes)
        listed, avoided = _numbers(watch["watchlist"]), _numbers(watch["avoid"])
        for value in (2, 4.0, -1.0, 50.0):
            with self.subTest(list="watchlist", value=value):
                self.assertHas(listed, value)
        for value in (1, -20.0, -25.0):
            with self.subTest(list="avoid", value=value):
                self.assertHas(avoided, value)
        self.assertFalse(any(abs(n + 20.0) <= 0.01 for n in listed), listed)  # avoid row mixed in
        self.assertFalse(any(abs(n - 10.0) <= 0.01 for n in avoided), avoided)  # watchlist row mixed in

    def test_low_sample_is_a_flag(self):
        watch = self._watch({self.START: {"watchlist": ["AAA"]}}, {"AAA": _flat(self.START, 0.10)})
        for lst in LISTS:
            with self.subTest(list=lst):
                self.assertIsInstance(watch[lst]["low_sample"], bool)


class UnreadableAnalysis(unittest.TestCase):
    """A bad past analysis.json skips that day for the watch rows with a log event; a later good
    mention still makes the row and the publish completes."""
    BAD, GOOD = V2 + 3, V2 + 6

    def _run(self, text):
        with tempfile.TemporaryDirectory() as root:
            raw = {} if text is None else {self.BAD: text}
            mentions = {self.GOOD: {"watchlist": ["PCK"]}}
            if text is None:
                mentions[self.BAD] = {}
            events = _publish(root, V2 + 30, mentions, raw=raw)
            return events, _pick(_stored(root) or [], "watchlist", "PCK")

    def test_bad_file_is_skipped_and_logged(self):
        baseline, _ = self._run(None)
        good_item = '{"ticker": "PCK", "trigger": "t", "note": "n"}'
        body = '{"as_of": "%s", "contract": "v2", "candidates": [], "watchlist": %s}'
        for label, text in (("missing", ""), ("unparseable", "{not json"), ("truncated", '{"watchlist": [{"tick'),
                            ("list", "[1, 2, 3]"), ("number", "42"),
                            ("watchlist not a list", body % (_day(self.BAD), '"PCK"')),
                            ("item not an object", body % (_day(self.BAD), '["PCK", %s]' % good_item)),
                            ("ticker not a string", body % (_day(self.BAD), '[{"ticker": 7}, %s]' % good_item))):
            with self.subTest(label):
                events, rows = self._run(text)
                self.assertTrue(events - baseline, f"no log event beyond a normal publish: {sorted(events)}")
                self.assertEqual([r["as_of"] for r in rows], [_day(self.GOOD)])


if __name__ == "__main__":
    unittest.main()
