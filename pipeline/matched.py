# =============================================================================
# Matched control rows for past picks. Every agent pick gets one row in the
# control arm at the control's fixed levels and the pick's own setup
# (daily._update_control writes today's). A pick stored before that, or on a day
# its row could not be made, gets its row here on a later publish, from that
# day's own stored run, so the matched group covers every pick of the rules.
# =============================================================================
from . import analysis, ledger, runs
from .common import log


def candidate(ticker, setup):
    """A candidate at the control's fixed levels (see ledger.py)."""
    return {"ticker": ticker, "setup": setup, "conviction": 0, "stop_atr": ledger.CONTROL_STOP_ATR,
            "max_chase_atr": ledger.CONTROL_CHASE_ATR, "horizon_sessions": max(ledger.HORIZONS)}


def _matched_open_on(rows, pick):
    """Whether the pick's ticker had a matched row from an earlier day still open on the pick's
    date. A closed row counts up to the day it closed, as the daily run would have seen it."""
    def last_day(r):
        return r.get("exit_date") or (r.get("mark") or {}).get("date") or r.get("entry_date") or ""
    return any(r.get("source") == "matched" and r["ticker"] == pick["ticker"] and r["as_of"] < pick["as_of"]
               and (ledger.is_open(r) or last_day(r) >= pick["as_of"]) for r in rows.values())


def backfill(root, as_of, rows, picks):
    """Give every pick made before `as_of` under the current rules its matched row if it has none,
    from that day's own stored run: its features for the levels, its SPY gate, and the pick's
    publish time, sector and size scale. A day that can't be read is skipped (logged by runs)."""
    past = sorted((p for p in picks if p.get("rules_version") == ledger.RULES_VERSION and p["as_of"] < as_of
                   and f"{p['id']}:matched" not in rows), key=lambda p: (p["as_of"], p["ticker"]))
    stored = {d: runs.matched_day(root, d) for d in sorted({p["as_of"] for p in past})}
    for p in past:
        if stored[p["as_of"]] is None or _matched_open_on(rows, p):
            continue
        feats, gate_on = stored[p["as_of"]]
        f = feats.get(p["ticker"])
        if not runs.has_levels(f):
            log("matched.features_malformed", as_of=p["as_of"], ticker=p["ticker"])
            continue
        c = candidate(p["ticker"], p["setup"])
        row = ledger.new_pick(p["as_of"], c, analysis.levels(c, f), f, p["sector"], p.get("published_utc"),
                              p.get("size_scale"))
        row["id"] += ":matched"
        row.update(source="matched", gate_on=gate_on, picked=True)
        rows[row["id"]] = row
