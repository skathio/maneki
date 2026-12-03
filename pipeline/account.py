# =============================================================================
# Account-level series for the dashboard: one point per stored session from the
# first filled v2 entry to the publish date. The book is a non-compounded sum of
# position_pct/100 x each position's net % from its entry open (after the
# ledger's round-trip cost), frozen at the exit once it has closed; cash counts
# as 0. A plain sum reconciles exactly with the per-position marks, which a
# compounded curve would not. Gross is the sum of the weights still in the market
# at that close; an exited position leaves it, though its frozen % stays in the book. Next to it: the book at the
# weights before the momentum-health size scale, and RSP at the same weights
# over each position's own window (entry-day open to the date, frozen at the
# position's exit as its own % is, so both legs hold the same exposure).
# =============================================================================
from . import history, ledger
from .common import log, read_json


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _weights(row):
    """(stored weight, weight before the size scale). A weight that is not a number counts as 0; a
    scale missing or not above 0 leaves the weight unchanged."""
    w = row.get("position_pct") if _number(row.get("position_pct")) else 0.0
    scale = row.get("size_scale")
    unscaled = w / scale if _number(scale) and scale > 0 else w
    return w, unscaled


def _entry_left_window(row, days):
    """Whether an exited position's entry is older than the stored window."""
    exited = row.get("exit_date") and row.get("exit_pct") is not None
    return bool(days) and days[0].isoformat() > row["entry_date"] and bool(exited)


def _frozen(row, day):
    """{day: (exit_pct, RSP % at the last stored horizon or None)}."""
    rsp_pct = row.get("rsp_pct") or {}
    last = max(rsp_pct, key=int, default=None)
    return {day: (row["exit_pct"], rsp_pct[last] if last else None)}


def _exit_day(row, held):
    """The exit date, or the last horizon's date once the hold is complete (sold at that close)."""
    if row.get("exit_date") is None and len(held) >= max(ledger.HORIZONS):
        return held[-1][0]
    return row.get("exit_date")


def _path(row, days, bars, rsp_bars):
    """{date: (net %, RSP %)} over the position's held sessions.
    From the exit date on, own % is frozen at exit_pct and RSP at its exit-date close. An exited
    position whose entry has left the window is one frozen point at the window's first day: own %
    at exit_pct, RSP at its last stored horizon (the window's closes can't price its entry)."""
    if _entry_left_window(row, days):
        return _frozen(row, days[0].isoformat())
    held = [(d, b) for d, b in ledger._sessions_after(days, bars, row["as_of"]) if d >= row["entry_date"]]
    held = held[:max(ledger.HORIZONS)]
    rsp = dict(ledger._sessions_after(days, rsp_bars or [], row["as_of"]))
    rsp_entry = (rsp.get(row["entry_date"]) or (None,))[0]
    exit_day = _exit_day(row, held)
    out = {}
    for d, b in held:
        exited = exit_day and d >= exit_day
        own = row["exit_pct"] if exited and row.get("exit_pct") is not None \
            else 100 * (b[3] / row["entry"] - 1) - 100 * ledger.COST_FRACTION
        close = (rsp.get(exit_day if exited else d) or (None,) * 4)[3]
        out[d] = (own, 100 * (close / rsp_entry - 1) if rsp_entry and close else None)
    return out


def _positions(root, filled, to_basis):
    """(days, [(row, weight, unscaled weight, path)]) for the filled rows with stored bars."""
    days, panel = history.load_panel(root, sorted({p["ticker"] for p in filled} | {"RSP"}))
    splits = history.split_factors(read_json(history._paths(root)["splits"], []), days[-1]) if days else {}
    out = []
    for p in filled:
        if not any(panel.get(p["ticker"]) or []):
            log("account.no_bars", ticker=p["ticker"], as_of=p["as_of"])
            continue
        bars = to_basis(panel[p["ticker"]], splits.get(p["ticker"]), p["as_of"])
        out.append((p, *_weights(p), _path(p, days, bars, panel.get("RSP"))))
    return days, out


def _closed(p, d, path):
    """Whether the position is out of the market at `d`'s close: on or after a stop's session, or
    after the last session of its hold."""
    if p.get("exit_reason") == "stop" and p.get("exit_date"):
        return d >= p["exit_date"]
    return bool(path) and d > max(path)


def _point(d, positions, last, warned):
    """One date's point. `last` keeps each position's latest (net %, RSP %): a session missing from
    its bars, or past its hold, carries that value. A position with no RSP value yet adds nothing to
    the RSP leg and is logged once (`warned`), so the gap is never silent."""
    gross = book = unscaled = rsp = 0.0
    for p, w, wu, path in positions:
        if d < p["entry_date"]:
            continue
        own, bench = last[p["id"]] = path.get(d, last.get(p["id"], (0.0, None)))
        if not _closed(p, d, path):
            gross += w
        book += w / 100 * own
        unscaled += wu / 100 * own
        if bench is None:
            if p["id"] not in warned:
                warned.add(p["id"])
                log("account.no_rsp", ticker=p["ticker"], as_of=p["as_of"], date=d)
            continue
        rsp += w / 100 * bench
    return {"date": d, "gross_pct": round(gross, 2), "book_pct": round(book, 2),
            "book_unscaled_pct": round(unscaled, 2), "rsp_same_weights_pct": round(rsp, 2)}


def series(root, as_of, picks, to_basis):
    """[{date, gross_pct, book_pct, book_unscaled_pct, rsp_same_weights_pct}] from the first filled
    entry to `as_of`. `to_basis` (daily.to_pick_basis) puts bars back in each pick's price basis.
    gross_pct sums the weights of the positions still in the market at that close."""
    filled = [p for p in picks if p.get("rules_version") == ledger.RULES_VERSION and p.get("entry") is not None]
    if not filled:
        return []
    days, positions = _positions(root, filled, to_basis)
    start = min(p["entry_date"] for p in filled)
    last, warned = {}, set()
    return [_point(d.isoformat(), positions, last, warned) for d in days if start <= d.isoformat() <= as_of]
