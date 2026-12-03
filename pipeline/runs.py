# =============================================================================
# The record's reads of past runs (runs/<as_of>/*.json), rebuilt on every
# publish so the ledger keeps no extra state and past days backfill:
#   - features.json: the same-day percentile of each pick (ledger.pick_pctile)
#   - features.json and market.json: the levels and SPY gate of a past pick's
#     matched control row (matched.backfill)
#   - analysis.json: the agent's `exit` reviews, graded as paper exits
#     (ledger.paper_exit), and its watchlist and avoid mentions (watch.py)
# A day whose file is missing, unparseable or malformed is skipped for that
# measure with a log event. It never fails the publish.
# =============================================================================
import datetime as dt
import os

from . import history, ledger
from .analysis import DATE_RE, TICKER_RE
from .common import log, read_json


def _read_run_file(root, as_of, name, event):
    """runs/<as_of>/<name> as a dict, or None (logged as `<event>_missing/_unreadable/_malformed`)."""
    try:
        obj = read_json(os.path.join(root, "runs", as_of, name))
    except (OSError, ValueError) as exc:
        log(f"{event}_unreadable", as_of=as_of, error=type(exc).__name__)
        return None
    if not isinstance(obj, dict):
        log(f"{event}_missing" if obj is None else f"{event}_malformed", as_of=as_of)
        return None
    return obj


def _read_features(root, as_of, event="pctile.features"):
    """runs/<as_of>/features.json as {ticker: features}, or None (logged) when it is missing,
    unparseable, or not an object of objects."""
    feats = _read_run_file(root, as_of, "features.json", event)
    if feats is not None and not all(isinstance(f, dict) for f in feats.values()):
        log(f"{event}_malformed", as_of=as_of)
        return None
    return feats


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def has_levels(feat):
    """Whether a stored feature row can price control levels: a close and an ATR above 0."""
    return isinstance(feat, dict) and _positive(feat.get("close")) and _positive(feat.get("atr"))


def matched_day(root, as_of):
    """(features, SPY gate) of the stored run for `as_of`, for the matched control rows of that
    day's picks, or None (logged) when features.json or market.json is missing, unparseable or
    malformed, or the gate is not a plain true or false."""
    feats = _read_features(root, as_of, "matched.features")
    market = _read_run_file(root, as_of, "market.json", "matched.market") if feats is not None else None
    if market is None:
        return None
    benchmarks = market.get("benchmarks")
    spy = benchmarks.get("SPY") if isinstance(benchmarks, dict) else None
    gate = spy.get("risk_on_gate") if isinstance(spy, dict) else None
    if not isinstance(gate, bool):
        log("matched.market_malformed", as_of=as_of)
        return None
    return feats, gate


def update_percentiles(root, picks):
    """Same-day percentile per pick (ledger.pick_pctile), recomputed from the stored runs until the
    last horizon is in, so past picks backfill. An unreadable day gives null percentiles."""
    todo = [p for p in picks.values() if str(max(ledger.HORIZONS)) not in (p.get("pctile") or {})]
    if not todo:
        return
    feats = {as_of: _read_features(root, as_of) for as_of in sorted({p["as_of"] for p in todo})}
    tickers = {p["ticker"] for p in todo} | {"SPY"}
    for f in feats.values():
        tickers |= {t for t, v in (f or {}).items() if ledger.in_context(v)}
    days, panel = history.load_panel(root, sorted(tickers))
    for p in todo:
        pctile = ledger.pick_pctile(p, days, panel, feats[p["as_of"]])
        if pctile is not None:
            p["pctile"] = pctile


def _iso_utc(value):
    try:
        return dt.datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def published_utc(root, as_of, rows):
    """When the run for `as_of` was first published: the earliest of its ledger rows' publish time
    (kept from the first publish) and the day payload's (rewritten by a re-publish). None if neither
    is known, so the caller falls back to the as-of close."""
    try:
        day = read_json(os.path.join(root, "dashboard", "days", f"{as_of}.json"))
    except (OSError, ValueError):
        day = None  # the ledger rows, or the as-of close, still date the run
    times = [r.get("published_utc") for r in rows if r["as_of"] == as_of]
    times.append(day.get("generated_utc") if isinstance(day, dict) else None)
    known = [(t, v) for v in times if (t := _iso_utc(v)) is not None and t.tzinfo is not None]
    return min(known)[1] if known else None


def _exit_tickers(root, as_of):
    """Tickers of the `exit` reviews in runs/<as_of>/analysis.json, or None (logged) when the file
    is missing, unparseable, not an object, or its `reviews` is not a list of objects."""
    raw = _read_run_file(root, as_of, "analysis.json", "reviews.analysis")
    if raw is None:
        return None
    reviews = raw.get("reviews", [])
    if not (isinstance(reviews, list) and all(isinstance(v, dict) for v in reviews)):
        log("reviews.analysis_malformed", as_of=as_of)
        return None
    tickers = [v["ticker"].upper() for v in reviews if v.get("action") == "exit" and isinstance(v.get("ticker"), str)]
    return [t for t in tickers if TICKER_RE.fullmatch(t)]


def exit_reviews(root, rows):
    """{ticker: [{"as_of", "published_utc"}]} of every `exit` review in the stored runs dated on or
    after the earliest entry among `rows`, oldest first. An unreadable day is skipped."""
    entries = [r["entry_date"] for r in rows if r.get("entry") is not None and r.get("entry_date")]
    runs = os.path.join(root, "runs")
    if not entries or not os.path.isdir(runs):
        return {}
    out = {}
    for as_of in sorted(d for d in os.listdir(runs) if DATE_RE.fullmatch(d) and d >= min(entries)):
        exits = _exit_tickers(root, as_of)
        when = published_utc(root, as_of, rows) if exits else None
        for ticker in exits or ():
            out.setdefault(ticker, []).append({"as_of": as_of, "published_utc": when})
    return out


def _list_tickers(root, as_of, lists):
    """{list: [tickers]} named in runs/<as_of>/analysis.json, or None (logged) when the file is
    missing, unparseable, not an object, or a list is not a list of objects with a ticker string."""
    raw = _read_run_file(root, as_of, "analysis.json", "watch.analysis")
    if raw is None:
        return None
    out = {}
    for key in lists:
        items = raw.get(key, [])
        if not (isinstance(items, list) and all(isinstance(v, dict) and isinstance(v.get("ticker"), str)
                                                 and TICKER_RE.fullmatch(v["ticker"].upper()) for v in items)):
            log("watch.analysis_malformed", as_of=as_of, list=key)
            return None
        out[key] = [v["ticker"].upper() for v in items]
    return out


def list_mentions(root, lists, since, until):
    """[(as_of, {list: [tickers]})] of the stored runs from `since` to `until`, oldest first. An
    unreadable day is skipped."""
    runs = os.path.join(root, "runs")
    if not os.path.isdir(runs):
        return []
    days = sorted(d for d in os.listdir(runs) if DATE_RE.fullmatch(d) and since <= d <= until)
    return [(as_of, named) for as_of in days if (named := _list_tickers(root, as_of, lists)) is not None]
