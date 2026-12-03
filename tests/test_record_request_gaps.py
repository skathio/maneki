"""Clauses of the honest-record request the first build missed, each through a real publish:

- account: `gross_pct` is the sum of the weights still in the market; an exited position leaves it,
  while its frozen exit % stays in the book.
- account: RSP at the same weights runs over each position's own window, entry to exit, so a
  stopped position's RSP leg is frozen at its exit just as its own % is.
- account: a stored `position_pct` that is not a number counts as no weight and never fails a publish.
- percentile: a features.json whose entries are not objects is malformed: that day is null and logged.

python3 -m unittest discover -s tests -p 'test_record_request_gaps.py'
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_account_series as acct  # noqa: E402
import test_pick_percentile as pct  # noqa: E402

TOL = acct.TOL


class AccountWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # CCC (2%) is stopped on session DIP and rallies after; AAA (3%) stays open.
        cls.payload, cls.rows = acct._publish([acct._pick("CCC", 2, 2.0, stop=40.0), acct._pick("AAA", 2, 3.0)])
        cls.points = acct._points(cls.payload)

    def test_gross_drops_a_stopped_position_from_its_stop_session(self):
        self.assertEqual(self.rows["CCC"]["status"], "stopped")
        self.assertAlmostEqual(acct._at(self.points, acct.DIP - 1)["gross_pct"], 5.0, delta=TOL)
        for i in (acct.DIP, acct.DIP + 1, acct.TODAY):
            self.assertAlmostEqual(acct._at(self.points, i)["gross_pct"], 3.0, delta=TOL)

    def test_book_keeps_a_stopped_position_at_its_exit(self):
        ccc, aaa = self.rows["CCC"], self.rows["AAA"]
        want = 2.0 / 100 * ccc["exit_pct"] + 3.0 / 100 * acct._net(aaa, acct.TODAY)
        self.assertAlmostEqual(acct._at(self.points, acct.TODAY)["book_pct"], want, delta=TOL)

    def test_rsp_leg_of_a_stopped_position_is_frozen_at_its_exit(self):
        ccc, aaa = self.rows["CCC"], self.rows["AAA"]
        for i in (acct.DIP + 1, acct.TODAY):
            want = 2.0 / 100 * acct._rsp(ccc, acct.DIP) + 3.0 / 100 * acct._rsp(aaa, i)
            self.assertAlmostEqual(acct._at(self.points, i)["rsp_same_weights_pct"], want, delta=TOL)

    def test_rsp_leg_runs_to_each_date_while_held(self):
        ccc, aaa = self.rows["CCC"], self.rows["AAA"]
        i = acct.DIP - 1
        want = 2.0 / 100 * acct._rsp(ccc, i) + 3.0 / 100 * acct._rsp(aaa, i)
        self.assertAlmostEqual(acct._at(self.points, i)["rsp_same_weights_pct"], want, delta=TOL)


class AccountMissingRsp(unittest.TestCase):
    def test_position_without_an_rsp_entry_bar_adds_nothing_and_is_logged(self):
        import contextlib
        import io
        from unittest import mock
        from pipeline import daily, history
        from pipeline.common import read_json, write_json
        aaa, bbb = acct._pick("AAA", 2, 2.0), acct._pick("BBB", 10, 3.0)
        panel = acct._panel(acct.TODAY)
        panel["RSP"][3] = None  # AAA enters on session 3: no RSP open to price its leg
        with tempfile.TemporaryDirectory() as root:
            write_json(os.path.join(root, "universe.json"), {"fetched": "2099-01-01", "members": {}})
            write_json(os.path.join(root, "ledger.json"), [aaa, bbb])
            acct._write_today(root, acct.TODAY)
            err = io.StringIO()
            with mock.patch.object(history, "load_panel", return_value=(acct.DAYS[:acct.TODAY + 1], panel)), \
                    contextlib.redirect_stderr(err):
                daily.publish(root, acct._day(acct.TODAY), encrypt=False)
            payload = read_json(os.path.join(root, "dashboard", "ledger.json"))
            rows = {r["ticker"]: r for r in read_json(os.path.join(root, "ledger.json"))}
        last = acct._points(payload)[-1]
        self.assertAlmostEqual(last["rsp_same_weights_pct"], 3.0 / 100 * acct._rsp(rows["BBB"], acct.TODAY), delta=TOL)
        self.assertEqual(err.getvalue().count("account.no_rsp"), 1)


class AccountWeightType(unittest.TestCase):
    def test_non_numeric_position_pct_counts_as_no_weight(self):
        for bad in ("2.0", True, [2.0], {"pct": 2.0}):
            with self.subTest(bad=bad):
                odd = acct._pick("BBB", 2, 1.0)
                odd["position_pct"] = bad
                payload, rows = acct._publish([odd, acct._pick("AAA", 2, 3.0)])
                last = acct._points(payload)[-1]
                self.assertAlmostEqual(last["book_pct"], 3.0 / 100 * acct._net(rows["AAA"], acct.TODAY), delta=TOL)
                self.assertAlmostEqual(last["gross_pct"], 3.0, delta=TOL)


class FeaturesEntries(unittest.TestCase):
    def test_entries_that_are_not_objects_make_the_day_null_and_logged(self):
        with tempfile.TemporaryDirectory() as root:
            _, baseline = pct._publish(root, names=pct._names(10, 0, 10))
        feats = {f"N{i:02d}": 5 for i in range(25)}
        feats[pct.PICK] = pct._feat()
        for label, entries in (("numbers", feats), ("one bad entry", {**{t: pct._feat() for t in feats}, "N00": "x"})):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                row, events = pct._publish(root, names=pct._names(10, 0, 10), features_text=json.dumps(entries))
                self.assertIsNone(row["pctile"]["21"])
                self.assertTrue(events - baseline, f"no log event beyond a normal publish: {sorted(events)}")


if __name__ == "__main__":
    unittest.main()
