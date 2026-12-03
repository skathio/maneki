# =============================================================================
# Watchlist and avoid shadow arms. The first mention of a ticker in the agent's
# `watchlist` or `avoid` under rules v2 becomes a row in <data root>/watch.json,
# marked close to close from the as-of close at each horizon, next to SPY and
# RSP over the same window. No stops, no costs, no fill model: the rows grade
# what the agent chose to watch or avoid, not a trade. Each list keeps one open
# row per ticker; a new one starts only after the last has passed its final
# horizon. Rebuilt from the stored runs on every publish, so it keeps no state.
# =============================================================================
import os

from . import history, ledger, runs
from .common import log, read_json, write_json
from .ledger import RULES_START  # earlier mentions belong to other rules
LISTS = ("watchlist", "avoid")


def _sessions(calendar, start, end):
    return sum(start < d <= end for d in calendar)


def _shadow_rows(mentions, calendar):
    """[{"list", "ticker", "as_of"}] of each first mention per list and ticker, and of each later
    one made once the previous row has passed max(HORIZONS) sessions."""
    last, out = {}, []
    for as_of, named in mentions:
        for lst in LISTS:
            for ticker in dict.fromkeys(named[lst]):
                prev = last.get((lst, ticker))
                if prev is None or _sessions(calendar, prev, as_of) >= max(ledger.HORIZONS):
                    last[(lst, ticker)] = as_of
                    out.append({"list": lst, "ticker": ticker, "as_of": as_of})
    return out


def _close_pct(series, start, i):
    """% from the close at index `start` to the close at `i`, or None when either bar is missing."""
    first, last = (series[start], series[i]) if series and i < len(series) else (None, None)
    return round(100 * (last[3] / first[3] - 1), 2) if first and last and first[3] > 0 else None


def _mark(row, days, panel, as_of_close):
    """Set the as-of close and the close-to-close % of the ticker, SPY and RSP at each horizon
    passed since `as_of` (sessions on SPY's calendar)."""
    index = {d.isoformat(): i for i, d in enumerate(days)}
    start = index.get(row["as_of"])
    bars = panel.get(row["ticker"]) or []
    base = bars[start] if start is not None and start < len(bars) else None
    row.update(close=as_of_close(row, bars, start) if base else None, pct={}, spy_pct={}, rsp_pct={})
    calendar = [d for d, _ in ledger._sessions_after(days, panel.get("SPY") or [], row["as_of"])]
    passed = [h for h in ledger.HORIZONS if start is not None and h <= len(calendar)]
    for h in passed:
        i = index[calendar[h - 1]]
        for field, series in (("pct", bars), ("spy_pct", panel.get("SPY")), ("rsp_pct", panel.get("RSP"))):
            if (pct := _close_pct(series, start, i)) is not None:
                row[field][str(h)] = pct
    return row


MARKS = ("close", "pct", "spy_pct", "rsp_pct")


def _stored_marks(root):
    """{(list, ticker, as_of): marks} of the stored watch.json, or {} (logged) when it is unreadable."""
    try:
        stored = read_json(os.path.join(root, "watch.json"), [])
    except (OSError, ValueError) as exc:
        log("watch.stored_unreadable", error=type(exc).__name__)
        return {}
    rows = [r for r in stored if _well_formed(r)] if isinstance(stored, list) else []
    return {(r["list"], r["ticker"], r["as_of"]): {k: r[k] for k in MARKS} for r in rows}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _well_formed(row):
    """A stored row with string keys, a numeric or null close and dicts of numbers for its marks."""
    if not (isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("list", "ticker", "as_of"))):
        return False
    close_ok = "close" in row and (row["close"] is None or _number(row["close"]))
    return close_ok and all(isinstance(row.get(k), dict) and all(map(_number, row[k].values())) for k in MARKS[1:])


def _keep_old_marks(rows, root, first_day):
    """A row whose as-of close has left the stored window can't be re-marked: keep what was stored,
    as paper.grade keeps a past grade."""
    stored = _stored_marks(root) if any(r["as_of"] < first_day for r in rows) else {}
    for r in rows:
        if r["as_of"] < first_day and (marks := stored.get((r["list"], r["ticker"], r["as_of"]))):
            r.update(marks)


def update(root, as_of, to_basis):
    """Rebuild and write watch.json from the stored runs up to `as_of`. `to_basis(bars, factors,
    as_of)` (daily.to_pick_basis) puts split-adjusted bars back into the as-of share basis, so the
    stored close is the one quoted that day. Returns the rows."""
    mentions = runs.list_mentions(root, LISTS, RULES_START, as_of)
    tickers = {t for _, named in mentions for lst in LISTS for t in named[lst]}
    days, panel = history.load_panel(root, sorted(tickers | {"SPY", "RSP"}))
    splits = history.split_factors(read_json(history._paths(root)["splits"], []), days[-1]) if days else {}

    def as_of_close(row, bars, start):
        return round(to_basis(bars, splits.get(row["ticker"]), row["as_of"])[start][3], 4)

    calendar = [d.isoformat() for d in days]
    rows = [_mark(r, days, panel, as_of_close) for r in _shadow_rows(mentions, calendar)]
    if calendar:
        _keep_old_marks(rows, root, calendar[0])
    rows.sort(key=lambda r: (r["as_of"], r["list"], r["ticker"]))
    write_json(os.path.join(root, "watch.json"), rows)
    return rows


def _summary(rows):
    """One list's rows. Small samples are flagged, never hidden: the same rule as the ledger."""
    out = {"n": len(rows)}
    for h in ledger.HORIZONS:
        key = str(h)
        done = [r for r in rows if key in r["pct"]]
        ex_rsp = [r["pct"][key] - r["rsp_pct"][key] for r in done if key in r["rsp_pct"]]
        out[f"n_{h}"] = len(done)
        out[f"avg_pct_{h}"] = ledger._avg([r["pct"][key] for r in done])
        out[f"avg_ex_rsp_{h}"] = ledger._avg(ex_rsp)
        out[f"beat_rsp_{h}"] = round(100 * sum(v > 0 for v in ex_rsp) / len(ex_rsp), 1) if ex_rsp else None
    out["low_sample"] = out[f"n_{ledger.HEADLINE}"] < ledger.LOW_SAMPLE
    return out


def summary(rows):
    return {lst: _summary([r for r in rows if r["list"] == lst]) for lst in LISTS}
