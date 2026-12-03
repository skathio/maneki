# =============================================================================
# Paper grading of the agent's exit reviews. The first `exit` review of a filled
# ledger position (runs/*/analysis.json, read by runs.exit_reviews) sells a
# paper copy at the open of the first session that opens after that run was
# published, net of the ledger's round-trip cost. The fixed-rule row is never
# changed: `paper` sits next to it, and ledger.review_stats compares the two.
# trim, hold and add reviews are not graded.
# =============================================================================
from .ledger import COST_FRACTION, HORIZONS, _opens_after, _sessions_after


def paper_exit(pick, days, bars, review):
    """`review` ({"as_of", "published_utc"}) of a filled pick graded as a paper exit, or None until
    it has happened (or when it falls outside the stored window or the 126-session hold).

    A sale with no publish time waits for the review's as-of close. A fixed-rule stop before the
    sale session wins: the paper copy was stopped out too. Before its exit the paper copy is the
    position, so earlier horizons keep the fixed rule's %; RSP runs to each horizon date, as for a
    stopped trade. `bars` are in the pick's price basis."""
    if not days or days[0].isoformat() > pick["as_of"] or pick.get("entry") is None:
        return None
    held = [(d, b) for d, b in _sessions_after(days, bars, pick["as_of"]) if d >= pick["entry_date"]]
    held = held[:max(HORIZONS)]
    sale = next(((d, b) for d, b in held if d > review["as_of"] and _opens_after(d, review["published_utc"])), None)
    if sale is None:
        return None
    out = {"review_date": review["as_of"], "exit_date": sale[0],
           "exit_pct": round(100 * (sale[1][0] / pick["entry"] - 1) - 100 * COST_FRACTION, 2)}
    if pick.get("exit_reason") == "stop" and pick["exit_date"] < sale[0]:
        out.update(exit_date=pick["exit_date"], exit_pct=pick["exit_pct"])
    out["pct"], out["rsp_pct"] = {}, {}
    for h in HORIZONS:
        key = str(h)
        if key not in pick["pct"]:
            continue
        after_exit = h > len(held) or held[h - 1][0] >= out["exit_date"]
        out["pct"][key] = out["exit_pct"] if after_exit else pick["pct"][key]
        if key in pick["rsp_pct"]:
            out["rsp_pct"][key] = pick["rsp_pct"][key]
    return out


def grade(rows, reviews, days, bars_for):
    """Set each filled row's `paper` from its first exit review on or after its entry and before both
    the fixed-rule stop's session and the ticker's next pick (`reviews`: runs.exit_reviews). Rebuilt on every publish, so a row whose
    review is gone loses it; one whose bars are out of the window keeps what it had.
    `bars_for(row)` gives the row's bars in its price basis, or None."""
    later = {}
    for r in sorted(rows, key=lambda r: r["as_of"], reverse=True):
        until = later.get(r["ticker"], "9999")
        later[r["ticker"]] = r["as_of"]
        # A review written on or after the stop's session came after the position was gone: it is
        # not an exit call, and grading it would add a paper-minus-rule of exactly 0.
        gone = r["exit_date"] if r.get("exit_reason") == "stop" and r.get("exit_date") else "9999"
        review = next((v for v in reviews.get(r["ticker"], ()) if r["entry"] is not None
                       and r["entry_date"] <= v["as_of"] < min(until, gone)), None)
        if review is None:
            r.pop("paper", None)
            continue
        bars = bars_for(r)
        graded = paper_exit(r, days, bars, review) if bars else None
        if graded:
            r["paper"] = graded
