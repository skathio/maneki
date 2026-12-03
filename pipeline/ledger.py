# =============================================================================
# Forward-tracked pick ledger: the only honest validation an LLM-driven
# analysis can have, because there is no look-ahead-free way to backtest it.
#
# Rules v2 (2026-10-30): position trades held 2-6 months. The ledger holds
# only rows made under the current rules; a rules change resets the data.
#
# Fill model (deliberately conservative):
#   - Entry is the open of the first session that opens (09:30 ET) AFTER the
#     pick was published, never the signal-day close. A scheduled 07:00 CET
#     run fills at the next session's open; a manual run during US hours
#     can't claim that day's already-printed open (look-ahead).
#   - Open above entry_max (chased too far) -> "not_filled".
#   - Open at or below the stop -> "gap_below_stop" (not filled).
#   - Stop hit intrabar -> exit at the stop, or at the open on a gap down
#     through it. The stop is a wide catastrophic stop; there are no profit
#     targets. `targets` holds the +20% reference level, and `targets_hit`
#     records when it traded before any stop.
#   - Round-trip costs: 0.10% commission + 0.10% slippage of entry, deducted
#     in R and in percent.
# Outcomes are marked at +21/42/63/126 session closes (a stopped trade keeps its
# exit, and still gets a mark at each later horizon) in R and in percent, next to
# SPY and RSP from entry to that horizon, with
# MFE/MAE in R. Rows are priced on their pick date: evaluate() takes bars in
# that basis (daily.py rescales split-adjusted bars back).
#
# Control arm: every in-context mechanical signal of the day (Chart Check's
# A/B rule, below, with the SPY gate recorded rather than required), picked or
# not, plus one matched row per agent pick, is tracked with the same fill
# model at fixed default levels. Picked vs unpicked rows of the control, at identical
# levels, measure the agent's selection; picks vs the control measure
# selection and level choices together.
#
# Exit reviews: the agent's first `exit` review of a filled position is graded
# as a paper exit at the next open after that run was published (paper.py),
# next to the fixed rule's outcome, which it never changes.
# =============================================================================
import datetime as dt
from zoneinfo import ZoneInfo

from . import features as feat_mod

RULES_VERSION = "v2"
RULES_START = "2026-10-30"  # first session under RULES_VERSION
COST_FRACTION = 0.002
HORIZONS = (21, 42, 63, 126)
HEADLINE = 63  # the horizon the dashboard leads with and the low-sample flag counts
LOW_SAMPLE = 30
MIN_PCTILE_SET = 20  # in-context names with a return, the pick included, below which a percentile is noise
UPSIDE_REF_PCT = 20.0  # reference marker only, never an exit
ET = ZoneInfo("America/New_York")
US_OPEN = dt.time(9, 30)
# The prompt's default levels. Fixed so the control never tunes itself.
CONTROL_STOP_ATR, CONTROL_CHASE_ATR = 4.5, 0.5


def control_setup(feat, risk_on):
    """Chart Check's in-context signal (hSignal): the SPY gate on, trend stacked, RS rising,
    not extended, and a breakout on volume or a pullback reclaim. Returns the setup or None."""
    if not (risk_on and feat and feat.get("eligible") and feat["trend_stack"] and feat["rs_rising"]):
        return None
    if feat["ext_ema21_atr"] is None or feat["ext_ema21_atr"] > feat_mod.MAX_EXT_ATR:
        return None
    tags = feat.get("tags") or []
    if "breakout" in tags and "volume_surge" in tags:
        return "breakout"
    return "pullback_reclaim" if "pullback_reclaim" in tags else None


def new_pick(as_of, candidate, lv, feat, sector, published_utc, size_scale=None):
    return {
        "id": f"{as_of}:{candidate['ticker']}", "rules_version": RULES_VERSION,
        "as_of": as_of, "published_utc": published_utc, "ticker": candidate["ticker"], "sector": sector,
        "setup": candidate["setup"], "conviction": candidate["conviction"],
        "stop_atr": candidate["stop_atr"], "horizon_sessions": candidate.get("horizon_sessions"),
        "ref_close": lv["ref_close"], "atr": lv["atr"], "stop": lv["stop"],
        "entry_max": lv["entry_max"], "targets": lv["targets"], "targets_r": lv.get("targets_r", []),
        "position_pct": lv.get("position_pct"),
        "status": "pending", "entry_date": None, "entry": None,
        "r": {}, "pct": {}, "spy_pct": {}, "rsp_pct": {}, "mfe_r": None, "mae_r": None, "mark": None,
        "exit_date": None, "exit_r": None, "exit_pct": None, "exit_reason": None, "tags": feat.get("tags", []),
        # Momentum-health size scale that day (features.momentum_health): recorded, never applied
        # to R, so the live ledger can test scaled vs unscaled results later.
        "size_scale": size_scale,
    }


def is_open(row):
    return row["status"] in ("pending", "open")


def _sessions_after(days, bars, as_of):
    return [(d.isoformat(), b) for d, b in zip(days, bars) if d.isoformat() > as_of and b is not None]


def _opens_after(day_iso, published_utc):
    if not published_utc:
        return True
    open_et = dt.datetime.combine(dt.date.fromisoformat(day_iso), US_OPEN, ET)
    return open_et > dt.datetime.fromisoformat(published_utc)


def evaluate(pick, days, bars, spy_bars, rsp_bars=None):
    """Recompute a pick's outcome from stored bars (idempotent). Returns the pick.

    `bars` must be in the pick's price basis (see daily._evaluate_and_write for splits)."""
    if not days or days[0].isoformat() > pick["as_of"]:
        return pick  # the entry bar may be older than the stored window: don't refill from a later open
    after = [(d, b) for d, b in _sessions_after(days, bars, pick["as_of"])
             if _opens_after(d, pick.get("published_utc"))]
    bench = {"spy": dict(_sessions_after(days, spy_bars, pick["as_of"])),
             "rsp": dict(_sessions_after(days, rsp_bars, pick["as_of"])) if rsp_bars else {}}
    if not after:
        return pick
    entry_day, (o, h, l, c, _) = after[0]
    if o > pick["entry_max"]:
        pick.update(status="not_filled", entry_date=entry_day, exit_reason="opened_above_entry_max")
        return pick
    if o <= pick["stop"]:
        pick.update(status="gap_below_stop", entry_date=entry_day, exit_reason="opened_below_stop")
        return pick

    entry = o
    risk = entry - pick["stop"]
    cost_r, cost_pct = COST_FRACTION * entry / risk, 100 * COST_FRACTION
    bench_entry = {k: v.get(entry_day, (None,))[0] for k, v in bench.items()}

    def bench_pct(day):
        out = {}
        for k, series in bench.items():
            close = series.get(day, (None, None, None, None))[3]
            if bench_entry[k] and close:
                out[k] = round(100 * (close / bench_entry[k] - 1), 2)
        return out

    pick.update(entry_date=entry_day, entry=round(entry, 2), r={}, pct={}, spy_pct={}, rsp_pct={},
                exit_date=None, exit_r=None, exit_pct=None, exit_reason=None)
    mfe = mae = 0.0
    exit_px = None
    targets_hit = [None] * len(pick["targets"])
    held = after[:max(HORIZONS)]
    for i, (day, (bo, bh, bl, bc, _)) in enumerate(held):
        if exit_px is None:
            if bl <= pick["stop"]:
                exit_px = min(bo, pick["stop"]) if i > 0 else pick["stop"]
                mae = max(mae, (entry - bl) / risk)
                pick.update(exit_date=day, exit_reason="stop")
            else:
                mfe = max(mfe, (bh - entry) / risk)
                mae = max(mae, (entry - bl) / risk)
                for k, target in enumerate(pick["targets"]):
                    if targets_hit[k] is None and bh >= target:
                        targets_hit[k] = day
        session_no = i + 1
        if session_no in HORIZONS:
            px = exit_px if exit_px is not None else bc
            key = str(session_no)
            pick["r"][key] = round((px - entry) / risk - cost_r, 2)
            pick["pct"][key] = round(100 * (px / entry - 1) - cost_pct, 2)
            bp = bench_pct(day)
            if "spy" in bp:
                pick["spy_pct"][key] = bp["spy"]
            if "rsp" in bp:
                pick["rsp_pct"][key] = bp["rsp"]

    last_day, last_bar = held[-1]
    px = exit_px if exit_px is not None else last_bar[3]
    pick["mark"] = {"date": last_day, "sessions": len(held), "pct": round(100 * (px / entry - 1) - cost_pct, 2),
                    **{f"{k}_pct": v for k, v in bench_pct(last_day).items()}}
    pick["mfe_r"], pick["mae_r"] = round(mfe, 2), round(mae, 2)
    pick["targets_hit"] = targets_hit
    if exit_px is not None:
        pick.update(status="stopped", exit_r=round((exit_px - entry) / risk - cost_r, 2),
                    exit_pct=round(100 * (exit_px / entry - 1) - cost_pct, 2))
    elif len(held) >= max(HORIZONS):
        last = str(max(HORIZONS))
        pick.update(status="complete", exit_r=pick["r"][last], exit_pct=pick["pct"][last], exit_reason="time")
    else:
        pick["status"] = "open"
    return pick


def mark_stopped(pick, days, spy_bars, rsp_bars=None):
    """Give a stopped row its mark at every horizon that has passed since the stop (idempotent).

    Own % and R stay at the stop exit; SPY and RSP run from the entry-day open to the horizon
    close, as evaluate() measures them. The exit fields are never touched, so a later run whose
    bars no longer show the stop can't rewrite it. Sessions are counted on SPY's calendar."""
    if not days or days[0].isoformat() > pick["as_of"] or not pick.get("entry_date"):
        return pick
    held = [(d, b) for d, b in _sessions_after(days, spy_bars, pick["as_of"]) if d >= pick["entry_date"]]
    if not held or held[0][0] != pick["entry_date"]:
        return pick
    bench = {"spy_pct": dict(held)}
    if rsp_bars:
        bench["rsp_pct"] = dict(_sessions_after(days, rsp_bars, pick["as_of"]))
    for h in HORIZONS:
        key = str(h)
        if h > len(held) or key in pick["pct"]:
            continue
        day = held[h - 1][0]
        pick["pct"][key], pick["r"][key] = pick["exit_pct"], pick["exit_r"]
        for field, series in bench.items():
            entry_bar, close_bar = series.get(pick["entry_date"]), series.get(day)
            if entry_bar and close_bar:
                pick[field][key] = round(100 * (close_bar[3] / entry_bar[0] - 1), 2)
    return pick


def needs_marks(row):
    """A stopped row is re-evaluated until its last horizon has passed."""
    return row["status"] == "stopped" and str(max(HORIZONS)) not in row["pct"]


def in_context(feat):
    """Chart Check's context without its trigger: eligible, trend stacked, RS rising, not extended.
    Anything not plainly typed is out, so a malformed features file can't fail a publish."""
    if not isinstance(feat, dict):
        return False
    ext = feat.get("ext_ema21_atr")
    return (feat.get("eligible") is True and feat.get("trend_stack") is True and feat.get("rs_rising") is True
            and isinstance(ext, (int, float)) and not isinstance(ext, bool) and ext <= feat_mod.MAX_EXT_ATR)


def percentile_of(value, values):
    """Percentile (0-100) of `value` within `values`, which include it once; ties count half."""
    below = sum(v < value for v in values)
    tied = sum(v == value for v in values)
    return round(100 * (below + tied / 2) / len(values), 1)


def pick_pctile(pick, days, panel, feats):
    """{horizon: percentile} of the pick's forward return within its day's in-context set, for each
    horizon passed since `as_of` (sessions counted on SPY's calendar). Close to close from the as-of
    close, no stops, no costs: it grades selection only. The set is every in-context name of
    `feats` plus the pick; fewer than MIN_PCTILE_SET names with a return, or `feats` None
    (unreadable), gives None. Returns None when the as-of bar is outside the stored window."""
    index = {d.isoformat(): i for i, d in enumerate(days)}
    start = index.get(pick["as_of"])
    if start is None:
        return None
    calendar = [d for d, _ in _sessions_after(days, panel.get("SPY") or [], pick["as_of"])]
    names = {t for t, f in (feats or {}).items() if in_context(f)} | {pick["ticker"]}

    def ret(ticker, i):
        bars = panel.get(ticker) or []
        base, last = (bars[start], bars[i]) if i < len(bars) else (None, None)
        return last[3] / base[3] - 1 if base and last and base[3] > 0 else None

    out = {}
    for h in HORIZONS:
        if h > len(calendar):
            break
        i = index[calendar[h - 1]]
        rets = {t: r for t in names if (r := ret(t, i)) is not None}
        own = rets.get(pick["ticker"])
        ok = feats is not None and own is not None and len(rets) >= MIN_PCTILE_SET
        out[str(h)] = percentile_of(own, list(rets.values())) if ok else None
    return out


def _avg(vals, nd=2):
    return round(sum(vals) / len(vals), nd) if vals else None


def summarize(group):
    """Aggregate one group of picks. Small samples are flagged, never hidden."""
    filled = [p for p in group if p["entry"] is not None]
    out = {"picks": len(group), "filled": len(filled),
           "not_filled": sum(p["status"] in ("not_filled", "gap_below_stop") for p in group),
           "stopped": sum(p["status"] == "stopped" for p in group),
           "open": sum(p["status"] == "open" for p in group),
           "reached_upside": sum(bool(p.get("targets_hit") and p["targets_hit"][0]) for p in filled)}
    for h in HORIZONS:
        key = str(h)
        done = [p for p in filled if key in p.get("pct", {})]
        pct = [p["pct"][key] for p in done]
        ex_rsp = [p["pct"][key] - p["rsp_pct"][key] for p in done if key in p.get("rsp_pct", {})]
        ex_spy = [p["pct"][key] - p["spy_pct"][key] for p in done if key in p.get("spy_pct", {})]
        out[f"n_{h}"] = len(done)
        # Same-week entries share the market: distinct entry weeks are the honest sample size.
        out[f"weeks_{h}"] = len({dt.date.fromisoformat(p["entry_date"]).isocalendar()[:2] for p in done})
        out[f"avg_pct_{h}"] = _avg(pct)
        out[f"avg_r_{h}"] = _avg([p["r"][key] for p in done if key in p["r"]])
        out[f"win_rate_{h}"] = round(100 * sum(v > 0 for v in pct) / len(pct), 1) if pct else None
        out[f"avg_ex_rsp_{h}"] = _avg(ex_rsp)
        out[f"avg_ex_spy_{h}"] = _avg(ex_spy)
        out[f"beat_rsp_{h}"] = round(100 * sum(v > 0 for v in ex_rsp) / len(ex_rsp), 1) if ex_rsp else None
        ranks = [v for p in group if (v := (p.get("pctile") or {}).get(key)) is not None]
        out[f"avg_pctile_{h}"] = _avg(ranks, 1)
        out[f"n_pctile_{h}"] = len(ranks)
    marks = [p["mark"] for p in filled if p.get("mark")]
    out["avg_mark_pct"] = _avg([m["pct"] for m in marks])
    out["avg_mark_ex_rsp"] = _avg([m["pct"] - m["rsp_pct"] for m in marks if "rsp_pct" in m])
    out["avg_mfe_r"] = _avg([p["mfe_r"] for p in filled if p["mfe_r"] is not None])
    out["low_sample"] = out[f"n_{HEADLINE}"] < LOW_SAMPLE
    return out


def control_stats(rows):
    """Agent selection vs the bare signal (identical levels). The signal groups hold signal rows
    only; matched rows (one per agent pick, at the control's levels) are summarized apart. Rows
    stored before `source`/`gate_on` existed are signals taken with the gate on."""
    signal = [r for r in rows if r.get("source", "signal") == "signal"]
    return {"version": RULES_VERSION,
            "all": summarize(signal),
            "picked": summarize([r for r in signal if r["picked"]]),
            "unpicked": summarize([r for r in signal if not r["picked"]]),
            # The control is mostly pullbacks, the picks mostly breakouts: compare within a setup.
            "by_setup": {f"{label} · {'picked' if arm else 'passed on'}":
                         summarize([r for r in signal if r["setup"] == setup and r["picked"] == arm])
                         for setup, label in (("breakout", "Breakout"), ("pullback_reclaim", "Pullback")) for arm in (True, False)},
            "by_gate": {f"gate {'on' if on else 'off'}": summarize([r for r in signal if r.get("gate_on", True) == on])
                        for on in (True, False)},
            "matched": summarize([r for r in rows if r.get("source") == "matched"]),
            "rule": (f"Every in-context A/B signal (trend stacked, RS rising, not extended, "
                     f"breakout on {feat_mod.VOL_SURGE}x volume or pullback reclaim; the SPY gate is recorded, not required) "
                     f"and one matched row per agent pick at its setup, at fixed levels: "
                     f"stop {CONTROL_STOP_ATR} ATR, buy up to +{CONTROL_CHASE_ATR} ATR, one open row per ticker and source")}


def review_stats(picks):
    """The agent's exit calls vs the fixed rule, over the positions with a paper exit. The
    difference is paper minus fixed rule: positive means the call added return."""
    graded = [p for p in picks if p.get("paper")]
    out = {"n": len(graded)}
    for h in HORIZONS:
        key = str(h)
        # paper.paper_exit only marks a horizon the fixed-rule row has.
        pairs = [(p["pct"][key], p["paper"]["pct"][key]) for p in graded if key in p["paper"]["pct"]]
        out[f"n_{h}"] = len(pairs)
        out[f"avg_rule_pct_{h}"] = _avg([rule for rule, _ in pairs])
        out[f"avg_paper_pct_{h}"] = _avg([paper for _, paper in pairs])
        out[f"avg_paper_vs_rule_{h}"] = _avg([paper - rule for rule, paper in pairs])
    out["low_sample"] = len(graded) < LOW_SAMPLE
    return out


def stats(picks):
    """Aggregate track record. Small samples are flagged, never hidden."""
    by_conviction = {str(k): summarize([p for p in picks if p["conviction"] == k]) for k in range(1, 6)}
    by_setup = {}
    for p in picks:
        by_setup.setdefault(p["setup"], []).append(p)
    return {"version": RULES_VERSION, "headline": HEADLINE, "horizons": list(HORIZONS),
            "all": summarize(picks),
            "by_conviction": {k: v for k, v in by_conviction.items() if v["picks"]},
            "by_setup": {k: summarize(v) for k, v in sorted(by_setup.items())},
            "reviews": review_stats(picks),
            "cost_assumption": "Costs: 0.10% commission + 0.10% slippage round trip"}
