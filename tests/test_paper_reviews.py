"""Paper grading of the agent's exit reviews: the first `exit` review on or after a filled ledger
position's entry (runs/*/analysis.json `reviews`) exits a paper copy at the next open after that
run was published, and `stats` compares it with the fixed rule.

python3 -m unittest discover -s tests -p 'test_paper_reviews.py'
"""
import contextlib
import datetime as dt
import io
import os
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import daily, history, ledger  # noqa: E402
from pipeline.common import read_json, write_json  # noqa: E402

AS_OF = "2026-10-29"
PUBLISHED = "2026-10-30T06:05:00+00:00"  # before the 10-30 open: fills at session 1's open
PICK = "PCK"
ENTRY = 101.0  # session k opens at 100 + k, so the fill is session 1's open
COST_PCT = 0.20
REVIEW_AT = 10  # the review run is published for session 10's close
EVENT_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] (\S+)")
REGIME = {"label": "neutral", "exposure": "minimal", "summary": "test", "evidence": []}
HORIZON_KEYS = [str(h) for h in ledger.HORIZONS]


def _days(sessions):
    out, d = [], dt.date.fromisoformat(AS_OF)
    while len(out) < sessions + 1:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = _days(126)


def _day(session):
    return DAYS[session].isoformat()


def _net_pct(px):
    return 100 * (px / ENTRY - 1) - COST_PCT


def _open_of(session):
    return 100.0 + session


def _bars(sessions, dip_at=None):
    """Close 100 on the pick date; session k opens at 100 + k, trades 0.5 either side and closes
    0.25 up. `dip_at`: that session trades down to 85, through the pick's 91 stop."""
    out = [(100.0, 100.0, 100.0, 100.0, 1)]
    for k in range(1, sessions + 1):
        o = _open_of(k)
        out.append((o, o + 0.5, 85.0 if k == dip_at else o - 0.5, o + 0.25, 1))
    return out


def _bench(sessions):
    return [(100.0, 100.0, 100.0, 100.0, 1)] + [(100.0, 100.5, 99.5, 100.0 + 0.1 * k, 1)
                                                 for k in range(1, sessions + 1)]


def _feat():
    return {"eligible": True, "close": 100.0, "atr": 2.0, "trend_stack": True, "rs_rising": True,
            "ext_ema21_atr": 1.5, "tags": []}


def _pick(entry_max=102.0):
    """Close 100, ATR 2, stop 91: fills at 101 unless `entry_max` is below it."""
    c = {"ticker": PICK, "setup": "breakout", "conviction": 3, "stop_atr": 4.5, "horizon_sessions": 126}
    lv = {"ref_close": 100, "atr": 2, "stop": 91, "entry_max": entry_max, "targets": [120]}
    return ledger.new_pick(AS_OF, c, lv, _feat(), "Tech", PUBLISHED)


def _analysis(as_of, reviews):
    return {"as_of": as_of, "contract": "v2", "prompt_version": "test", "candidates": [],
            "regime": REGIME, "reviews": [{"ticker": PICK, "action": a, "note": "test"} for a in reviews]}


def _write_run(root, as_of, analysis=None, analysis_text=None):
    """A run's prepare output, plus its analysis.json: `analysis` written as JSON, or
    `analysis_text` written raw ("" leaves the file out)."""
    run = daily.run_dir(root, as_of)
    write_json(os.path.join(run, "features.json"), {PICK: _feat()})
    write_json(os.path.join(run, "market.json"), {
        "benchmarks": {"SPY": {"risk_on_gate": False}}, "sectors": [], "macro": {}, "baseline_regime": {},
        "universe": {}, "tag_counts": {}, "breadth": {}})
    write_json(os.path.join(run, "earnings.json"), {})
    path = os.path.join(run, "analysis.json")
    if analysis_text is None:
        write_json(path, analysis if analysis is not None else _analysis(as_of, []))
    elif analysis_text:
        with open(path, "w") as fh:
            fh.write(analysis_text)


def _setup(root, pick=None):
    write_json(os.path.join(root, "universe.json"), {"fetched": dt.date.today().isoformat(), "members": {}})
    write_json(os.path.join(root, "ledger.json"), [pick or _pick()])
    _write_run(root, AS_OF)


def _publish_day(root, session, dip_at=None):
    """Publish session `session` with the panel cut there. Returns the logged event names."""
    days = DAYS[:session + 1]
    panel = {PICK: _bars(session, dip_at), "SPY": _bench(session), "RSP": _bench(session)}
    err = io.StringIO()
    with mock.patch.object(history, "load_panel", return_value=(days, panel)), contextlib.redirect_stderr(err):
        daily.publish(root, _day(session), encrypt=False)
    return {m.group(1) for m in map(EVENT_RE.match, err.getvalue().splitlines()) if m}


def _publish_today(root, sessions=21, dip_at=None):
    _write_run(root, _day(sessions))
    events = _publish_day(root, sessions, dip_at)
    row = {r["id"]: r for r in read_json(os.path.join(root, "ledger.json"))}[f"{AS_OF}:{PICK}"]
    return row, events


def _run(reviews_by_session, sessions=21, dip_at=None, pick=None):
    """Store each {session: [actions]} review run as analysis.json (never published, so no
    publish time), publish `sessions` and return the stored pick row."""
    with tempfile.TemporaryDirectory() as root:
        _setup(root, pick)
        for s, actions in reviews_by_session.items():
            _write_run(root, _day(s), _analysis(_day(s), actions))
        row, _ = _publish_today(root, sessions, dip_at)
    return row


def _clock(now):
    class Fixed(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)
    return types.SimpleNamespace(date=dt.date, timedelta=dt.timedelta, timezone=dt.timezone, datetime=Fixed)


def _published_run(published_utc, sessions=21, dip_at=None):
    """Publish the exit review for session REVIEW_AT at `published_utc`, then publish `sessions`."""
    with tempfile.TemporaryDirectory() as root:
        _setup(root)
        _write_run(root, _day(REVIEW_AT), _analysis(_day(REVIEW_AT), ["exit"]))
        with mock.patch.object(daily, "dt", _clock(published_utc)):
            _publish_day(root, REVIEW_AT)
        row, _ = _publish_today(root, sessions, dip_at)
    return row


def _et(session, hour, minute, second=0):
    return dt.datetime.combine(DAYS[session], dt.time(hour, minute, second), ledger.ET).astimezone(dt.timezone.utc)


class PaperShape(unittest.TestCase):
    def test_paper_holds_the_stated_fields(self):
        paper = _run({REVIEW_AT: ["exit"]}).get("paper")
        self.assertIsInstance(paper, dict)
        for field in ("review_date", "exit_date", "exit_pct", "pct", "rsp_pct"):
            with self.subTest(field=field):
                self.assertIn(field, paper)
        self.assertIsInstance(paper["pct"], dict)
        self.assertIsInstance(paper["rsp_pct"], dict)

    def test_review_date_is_the_review_run(self):
        self.assertEqual(_run({REVIEW_AT: ["exit"]})["paper"]["review_date"], _day(REVIEW_AT))

    def test_horizon_after_the_paper_exit_keeps_the_paper_exit(self):
        paper = _run({REVIEW_AT: ["exit"]})["paper"]
        self.assertAlmostEqual(paper["pct"]["21"], paper["exit_pct"], delta=0.01)
        self.assertIn("21", paper["rsp_pct"])

    def test_fixed_rule_row_is_unchanged(self):
        # The paper arm grades the call; the ledger's own outcome stays the fixed rule's.
        row = _run({REVIEW_AT: ["exit"]})
        self.assertEqual(row["status"], "open")
        self.assertIsNone(row["exit_date"])
        self.assertAlmostEqual(row["pct"]["21"], round(_net_pct(_open_of(21) + 0.25), 2), delta=0.01)


class PaperExitTiming(unittest.TestCase):
    def test_no_publish_time_exits_at_the_next_open_after_the_as_of_close(self):
        paper = _run({REVIEW_AT: ["exit"]})["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 1))
        self.assertAlmostEqual(paper["exit_pct"], _net_pct(_open_of(REVIEW_AT + 1)), delta=0.01)

    def test_published_before_the_open_exits_at_that_open(self):
        paper = _published_run(_et(REVIEW_AT + 1, 1, 5))["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 1))
        self.assertAlmostEqual(paper["exit_pct"], _net_pct(_open_of(REVIEW_AT + 1)), delta=0.01)

    def test_published_one_second_before_the_open_exits_at_that_open(self):
        paper = _published_run(_et(REVIEW_AT + 1, 9, 29, 59))["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 1))

    def test_published_at_the_open_exits_at_the_next_session(self):
        # That open does not open after the publish time.
        paper = _published_run(_et(REVIEW_AT + 1, 9, 30))["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 2))

    def test_published_during_the_session_exits_at_the_next_open(self):
        paper = _published_run(_et(REVIEW_AT + 1, 11, 0))["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 2))
        self.assertAlmostEqual(paper["exit_pct"], _net_pct(_open_of(REVIEW_AT + 2)), delta=0.01)


class PaperCost(unittest.TestCase):
    def test_exit_pct_is_net_of_the_round_trip_cost(self):
        # Gross 9.90%: 9.70% net of 0.20%, not 9.90% (no cost) or 9.50% (cost counted twice).
        paper = _run({REVIEW_AT: ["exit"]})["paper"]
        self.assertAlmostEqual(paper["exit_pct"], 9.70, delta=0.01)


class StopFirst(unittest.TestCase):
    def test_review_written_after_the_stop_is_not_graded(self):
        row = _run({REVIEW_AT: ["exit"]}, dip_at=5)
        self.assertEqual(row["status"], "stopped")
        self.assertFalse(row.get("paper"))

    def test_review_on_the_stop_session_is_not_graded(self):
        row = _run({5: ["exit"]}, dip_at=5)
        self.assertEqual(row["exit_date"], _day(5))
        self.assertFalse(row.get("paper"))

    def test_stop_between_the_review_and_its_sale_gives_the_stop_outcome(self):
        # Published mid-session REVIEW_AT+1, so the sale waits for REVIEW_AT+2; the stop hits first.
        row = _published_run(_et(REVIEW_AT + 1, 11, 0), dip_at=REVIEW_AT + 1)
        self.assertEqual(row["exit_date"], _day(REVIEW_AT + 1))
        paper = row["paper"]
        self.assertEqual(paper["review_date"], _day(REVIEW_AT))
        self.assertEqual(paper["exit_date"], row["exit_date"])
        self.assertAlmostEqual(paper["exit_pct"], row["exit_pct"], delta=0.01)

    def test_stop_after_the_paper_exit_does_not_change_it(self):
        paper = _run({REVIEW_AT: ["exit"]}, dip_at=15)["paper"]
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 1))
        self.assertAlmostEqual(paper["exit_pct"], _net_pct(_open_of(REVIEW_AT + 1)), delta=0.01)


class WhichReviewsCount(unittest.TestCase):
    def test_trim_hold_and_add_are_not_graded(self):
        for action in ("trim", "hold", "add"):
            with self.subTest(action=action):
                self.assertFalse(_run({REVIEW_AT: [action]}).get("paper"))

    def test_no_reviews_no_paper(self):
        self.assertFalse(_run({}).get("paper"))

    def test_first_exit_review_counts(self):
        paper = _run({8: ["hold"], REVIEW_AT: ["exit"], 14: ["exit"]})["paper"]
        self.assertEqual(paper["review_date"], _day(REVIEW_AT))
        self.assertEqual(paper["exit_date"], _day(REVIEW_AT + 1))

    def test_exit_review_before_the_pick_is_ignored(self):
        before = (dt.date.fromisoformat(AS_OF) - dt.timedelta(days=1)).isoformat()
        with tempfile.TemporaryDirectory() as root:
            _setup(root)
            _write_run(root, before, _analysis(before, ["exit"]))
            row, _ = _publish_today(root)
        self.assertFalse(row.get("paper"))

    def test_unfilled_position_is_not_graded(self):
        # Opens at 101, above a 100.5 limit: never filled.
        row = _run({REVIEW_AT: ["exit"]}, pick=_pick(entry_max=100.5))
        self.assertEqual(row["status"], "not_filled")
        self.assertFalse(row.get("paper"))

    def test_republish_gives_the_same_paper(self):
        with tempfile.TemporaryDirectory() as root:
            _setup(root)
            _write_run(root, _day(REVIEW_AT), _analysis(_day(REVIEW_AT), ["exit"]))
            first, _ = _publish_today(root)
            second, _ = _publish_today(root)
        self.assertEqual(first["paper"], second["paper"])


class UnreadableAnalysis(unittest.TestCase):
    """A bad review run is skipped with a log event; a later good one is still graded and the
    publish completes."""

    def _events_and_paper(self, text):
        with tempfile.TemporaryDirectory() as root:
            _setup(root)
            if text is None:
                _write_run(root, _day(REVIEW_AT), _analysis(_day(REVIEW_AT), ["hold"]))
            else:
                _write_run(root, _day(REVIEW_AT), analysis_text=text)
            _write_run(root, _day(14), _analysis(_day(14), ["exit"]))
            row, events = _publish_today(root)
        return events, row.get("paper")

    def test_bad_file_is_skipped_and_logged(self):
        baseline, _ = self._events_and_paper(None)
        bad_reviews = '{"as_of": "%s", "contract": "v2", "reviews": %s}'
        for label, text in (("missing", ""), ("unparseable", "{not json"), ("truncated", '{"reviews": [{"tick'),
                            ("list", "[1, 2, 3]"), ("number", "42"),
                            ("reviews not a list", bad_reviews % (_day(REVIEW_AT), '"exit"')),
                            ("review not an object", bad_reviews % (_day(REVIEW_AT), '["exit"]'))):
            with self.subTest(label):
                events, paper = self._events_and_paper(text)
                self.assertTrue(events - baseline, f"no log event beyond a normal publish: {sorted(events)}")
                self.assertIsInstance(paper, dict)
                self.assertEqual(paper["review_date"], _day(14))
                self.assertEqual(paper["exit_date"], _day(15))


def _stats_row(ticker, fixed, paper=None):
    """A filled row with `fixed` % at every horizon, and a paper exit at `paper` % if given."""
    row = _pick()
    row.update(id=f"{AS_OF}:{ticker}", ticker=ticker, status="complete", entry=ENTRY, entry_date=_day(1),
               r={k: 1.0 for k in HORIZON_KEYS}, pct={k: fixed for k in HORIZON_KEYS},
               spy_pct={k: 0.0 for k in HORIZON_KEYS}, rsp_pct={k: 0.0 for k in HORIZON_KEYS},
               mfe_r=1.0, mae_r=0.5, targets_hit=[None])
    if paper is not None:
        row["paper"] = {"review_date": _day(REVIEW_AT), "exit_date": _day(REVIEW_AT + 1), "exit_pct": paper,
                        "pct": {k: paper for k in HORIZON_KEYS}, "rsp_pct": {k: 0.0 for k in HORIZON_KEYS}}
    return row


def _numbers(obj):
    if isinstance(obj, dict):
        return [n for v in obj.values() for n in _numbers(v)]
    if isinstance(obj, list):
        return [n for v in obj for n in _numbers(v)]
    return [obj] if isinstance(obj, (int, float)) and not isinstance(obj, bool) else []


class ReviewStats(unittest.TestCase):
    def assertHas(self, numbers, value):
        self.assertTrue(any(abs(n - value) <= 0.01 for n in numbers), f"{value} not in {numbers}")

    def test_reported_with_no_positions(self):
        reviews = ledger.stats([])["reviews"]
        self.assertIs(reviews["low_sample"], True)

    def test_averages_cover_paper_positions_only(self):
        rows = [_stats_row("AAA", 10.0, 4.0), _stats_row("BBB", 20.0, 8.0), _stats_row("CCC", 100.0)]
        numbers = _numbers(ledger.stats(rows)["reviews"])
        self.assertHas(numbers, 2)     # n
        self.assertHas(numbers, 15.0)  # average fixed-rule %
        self.assertHas(numbers, 6.0)   # average paper %
        self.assertTrue(any(abs(abs(n) - 9.0) <= 0.01 for n in numbers), numbers)  # average difference
        self.assertFalse(any(abs(n - 43.33) <= 0.01 for n in numbers), numbers)  # CCC counted

    def test_low_sample_at_its_limit(self):
        for count, low in ((0, True), (1, True), (29, True), (30, False)):
            with self.subTest(positions=count):
                rows = [_stats_row(f"T{i:02d}", 5.0, 3.0) for i in range(count)] + [_stats_row("NOP", 5.0)]
                self.assertIs(ledger.stats(rows)["reviews"]["low_sample"], low)

    def test_publish_writes_reviews_into_the_dashboard_stats(self):
        with tempfile.TemporaryDirectory() as root:
            _setup(root)
            _write_run(root, _day(REVIEW_AT), _analysis(_day(REVIEW_AT), ["exit"]))
            _publish_today(root)
            stats = read_json(os.path.join(root, "dashboard", "ledger.json"))["stats"]
        self.assertIn("reviews", stats)
        self.assertIs(stats["reviews"]["low_sample"], True)
        self.assertHas(_numbers(stats["reviews"]), 1)


if __name__ == "__main__":
    unittest.main()
