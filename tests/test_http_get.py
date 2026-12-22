"""http_get wraps every connection-level failure in HttpError, so an optional source can degrade."""
import datetime as dt
import http.client
import io
import os
import ssl
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import common, daily, sources  # noqa: E402

URL = "https://example.test/data?api_key=hunter2"
DAY = dt.date(2026, 12, 17)


def response(read):
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.headers = {}
    resp.read.side_effect = read
    return resp


class HttpGetFailures(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(common.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(common.urllib.request, "urlopen")
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    def test_connection_failures_are_retried_then_wrapped(self):
        for exc in (http.client.RemoteDisconnected("closed without response"), ConnectionResetError("reset"),
                    http.client.BadStatusLine("garbage"), ssl.SSLError("bad record"),
                    urllib.error.URLError("no route"), TimeoutError("timed out")):
            with self.subTest(type(exc).__name__):
                self.urlopen.reset_mock()
                self.sleep.reset_mock()
                self.urlopen.side_effect = exc
                with self.assertRaises(common.HttpError) as caught:
                    common.http_get(URL)
                self.assertIsNone(caught.exception.status)
                self.assertNotIn("hunter2", str(caught.exception))
                self.assertEqual(self.urlopen.call_count, common.MAX_RETRIES + 1)
                self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [2.0, 4.0, 8.0, 16.0])

    def test_body_cut_short_is_retried_then_wrapped(self):
        self.urlopen.side_effect = lambda *a, **k: response(http.client.IncompleteRead(b"par"))
        with self.assertRaises(common.HttpError):
            common.http_get(URL)
        self.assertEqual(self.urlopen.call_count, common.MAX_RETRIES + 1)

    def test_recovers_when_a_retry_succeeds(self):
        self.urlopen.side_effect = [http.client.RemoteDisconnected("closed"), response([b"ok"])]
        self.assertEqual(common.http_get(URL), b"ok")

    def test_error_response_with_unreadable_body_keeps_its_status(self):
        for exc in (http.client.IncompleteRead(b""), ConnectionResetError("reset")):
            with self.subTest(type(exc).__name__):
                error = urllib.error.HTTPError(URL, 403, "Forbidden", {}, io.BytesIO())
                self.urlopen.side_effect = error
                with mock.patch.object(error, "read", side_effect=exc), self.assertRaises(common.HttpError) as caught:
                    common.http_get(URL)
                self.assertEqual(caught.exception.status, 403)

    def test_malformed_url_is_not_treated_as_an_outage(self):
        self.urlopen.side_effect = http.client.InvalidURL("control characters")
        with self.assertRaises(http.client.InvalidURL):
            common.http_get(URL)
        self.assertEqual(self.urlopen.call_count, 1)

    def test_nasdaq_outage_degrades_to_the_default(self):
        self.urlopen.side_effect = http.client.RemoteDisconnected("closed without response")
        self.assertEqual(sources.safe(sources.nasdaq_earnings, DAY, default=[]), [])

    def test_earnings_fall_back_to_finnhub_when_nasdaq_is_down(self):
        self.urlopen.side_effect = http.client.RemoteDisconnected("closed without response")
        row = {"ticker": "AAA", "date": "2026-12-22", "hour": "amc"}
        with mock.patch.object(daily, "_finnhub_calendar", side_effect=[[row]] + [[]] * 100):
            out = daily.build_earnings(DAY, ["AAA"])
        self.assertEqual(out["AAA"]["next"]["date"], "2026-12-22")
        self.assertEqual(out["AAA"]["next"]["sources"], ["finnhub"])
        self.assertEqual(self.urlopen.call_count, common.MAX_RETRIES + 1)  # one date tried, not all ten


class NasdaqCrossCheck(unittest.TestCase):
    def build(self, nasdaq):
        with mock.patch.object(daily, "_finnhub_calendar", return_value=[]), \
                mock.patch.object(sources, "nasdaq_earnings", side_effect=nasdaq, __name__="nasdaq_earnings") as fetch:
            return daily.build_earnings(DAY, ["AAA"]), fetch

    def test_days_without_reports_do_not_stop_the_lookup(self):
        _, fetch = self.build(lambda day: [])
        self.assertEqual(fetch.call_count, daily.NASDAQ_AHEAD_WEEKDAYS)

    def test_dates_found_before_a_failure_are_kept(self):
        row = {"ticker": "AAA", "date": "2026-12-18", "time": "amc", "eps_forecast": None, "n_estimates": None}
        out, fetch = self.build([[row], common.HttpError("https://example.test", None, "down")])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(out["AAA"]["next"]["date"], "2026-12-18")
        self.assertEqual(out["AAA"]["next"]["sources"], ["nasdaq"])


if __name__ == "__main__":
    unittest.main()
