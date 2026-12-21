"""Ranked NSE F&O momentum engines (point-in-time, zero-lookahead), shared 09:30 confirmation rule, and avoid-list builder.

Engines:
1. overnight_catalyst  - Post-close / pre-open material announcements & filings
2. results_pead        - Post-earnings drift vs peer median + Day-1 confirmation
3. oi_quadrant         - Rollover-clean OI x price quadrant
4. sector_laggard      - Strong/weak sector vs Nifty with laggard volume pickup
5. pullback_breakout   - Uptrend pullback / delivery-confirmed breakout or breakdown
6. pre_results_watch   - Expectations-gap WATCH only (never emits LONG/SHORT)
"""
import datetime as dt
import statistics as st

import analysis as A
from nse import parse_date

HORIZON = {
    "overnight_catalyst": 3,
    "results_pead": 3,
    "oi_quadrant": 3,
    "sector_laggard": 3,
    "pullback_breakout": 3,
    "pre_results_watch": 5,
}

MIN_FUT_TRF_CR = 25.0       # minimum Rs. 25 cr futures turnover (or equity turnover >= 15 cr)
MIN_EQ_TURNOVER_CR = 15.0
MAX_PICKS = 5
MAX_PER_SECTOR = 2

# Fail-closed default: all trade engines disabled if data/backtest_oos.json is missing or corrupt.
DEFAULT_ENGINE_POLICY = {
    "overnight_catalyst": {"enabled": False, "status": "DISABLED", "score_threshold": 65.0},
    "results_pead": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
    "oi_quadrant": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
    "sector_laggard": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
    "pullback_breakout": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
}

_SEVERE_OPERATIONAL_KWS = {
    "closure of manufacturing", "closure direction", "directing closure", "stop production",
    "import alert", "official action indicated", "plant shutdown", "cancellation of licence",
    "licence cancelled", "usfda approval", "approval from usfda", "establishment inspection report",
    "eir", "bonus issue", "buyback", "buy back", "suspension of operations",
}


def confirm_signal_rule(direction, prev_c, open_px, cur_px, vwap=None, vol_pace=None, live_doi=None):
    """Single source of truth for 09:30 confirmation (used identically in live confirm_picks and backtest).
    Returns (action, reason, stats_dict) where action in {'ENTER', 'WAIT', 'DROP'}.
    """
    if not prev_c or not open_px or not cur_px or prev_c <= 0 or open_px <= 0:
        return "WAIT", "incomplete price fields", {}
    is_long = direction == "LONG"
    gap = open_px / prev_c - 1.0
    chg = cur_px / prev_c - 1.0
    stats = {"gap": gap, "chg": chg, "vwap": vwap, "vol_pace": vol_pace, "live_doi": live_doi}

    # DROP conditions
    if (is_long and gap <= -0.04) or (not is_long and gap >= 0.04):
        return "DROP", f"adverse opening gap {A.pct(gap, 1)}", stats
    if (is_long and chg >= 0.05) or (not is_long and chg <= -0.05):
        return "DROP", f"already spiked {A.pct(chg, 1)}, avoid chasing", stats
    if is_long and chg <= -0.015 and cur_px < open_px and (vwap is None or cur_px < vwap):
        return "DROP", f"failed below open & VWAP ({A.pct(chg, 1)})", stats
    if not is_long and chg >= 0.015 and cur_px > open_px and (vwap is None or cur_px > vwap):
        return "DROP", f"squeezed above open & VWAP ({A.pct(chg, 1)})", stats

    # ENTER conditions: open alignment + VWAP alignment + (vol_pace >= 1.1x OR clean OI confirmation >= 3%)
    open_ok = (cur_px >= open_px * 0.997 and chg >= 0.002) if is_long else (cur_px <= open_px * 1.003 and chg <= -0.002)
    vwap_ok = (vwap is None) or (cur_px >= vwap * 0.997 if is_long else cur_px <= vwap * 1.003)
    vol_ok = vol_pace is not None and vol_pace >= 1.10
    oi_ok = live_doi is not None and abs(live_doi) >= 0.03
    confirm_flow_ok = vol_ok or oi_ok

    if open_ok and vwap_ok and confirm_flow_ok:
        parts = [f"gap {A.pct(gap, 1)}", f"{'above' if is_long else 'below'} open/VWAP"]
        if vol_pace is not None:
            parts.append(f"vol pace {vol_pace:.1f}x")
        if live_doi is not None:
            parts.append(f"OI {A.pct(live_doi)}")
        return "ENTER", f"Confirmed {direction} at {A.inr(cur_px, 2)} ({', '.join(parts)})", stats

    why_wait = []
    if not open_ok:
        why_wait.append(f"price {A.pct(chg, 1)} vs open")
    if not vwap_ok:
        why_wait.append("wrong side of VWAP")
    if not confirm_flow_ok:
        vp = f"{vol_pace:.1f}x" if vol_pace is not None else "n/a"
        oi = A.pct(live_doi) if live_doi is not None else "n/a"
        why_wait.append(f"weak confirmation (vol pace {vp} < 1.1x, OI {oi})")
    return "WAIT", "WAIT: " + ", ".join(why_wait), stats


def compute_sector_stats(tech_by_sym, ind_of):
    """Industry 5d and 21d excess returns vs F&O median (only industries with >=3 F&O stocks)."""
    ex5_all = [t["excess_5d"] for t in tech_by_sym.values() if t and t.get("excess_5d") is not None]
    ex21_all = [t["excess_21d"] for t in tech_by_sym.values() if t and t.get("excess_21d") is not None]
    med5 = st.median(ex5_all) if ex5_all else 0.0
    med21 = st.median(ex21_all) if ex21_all else 0.0
    by_ind = {}
    for s, t in tech_by_sym.items():
        if not t:
            continue
        ind = ind_of.get(s, "Other")
        if ind == "Other":
            continue
        by_ind.setdefault(ind, []).append(t)
    out = {}
    for ind, ts in by_ind.items():
        if len(ts) < 3:
            continue
        v5 = [t["excess_5d"] for t in ts if t.get("excess_5d") is not None]
        v21 = [t["excess_21d"] for t in ts if t.get("excess_21d") is not None]
        if len(v5) >= 3 and len(v21) >= 3:
            out[ind] = {
                "n": len(ts),
                "ex5": st.median(v5) - med5,
                "ex21": st.median(v21) - med21,
            }
    return out


def compute_season_peer_medians(stocks, ind_of, cutoff_dt):
    """Point-in-time median PAT/rev YoY reported BEFORE `cutoff_dt` for the current/latest quarter."""
    by_ind = {}
    all_pat, all_rev = [], []
    recent_cut = cutoff_dt - dt.timedelta(days=55)
    for s, x in stocks.items():
        fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= cutoff_dt]
        if not fils:
            continue
        latest_dt = dt.datetime.fromisoformat(fils[0]["when"])
        if latest_dt < recent_cut:
            continue
        qf = A.quarter_facts(fils[:6])
        if not qf or qf.get("exceptional_flag"):
            continue
        ind = ind_of.get(s, "Other")
        if qf.get("pat_yoy") is not None:
            all_pat.append(qf["pat_yoy"])
            by_ind.setdefault(ind, {"pat": [], "rev": []})["pat"].append(qf["pat_yoy"])
        if qf.get("rev_yoy") is not None:
            all_rev.append(qf["rev_yoy"])
            by_ind.setdefault(ind, {"pat": [], "rev": []})["rev"].append(qf["rev_yoy"])
    global_pat = st.median(all_pat) if len(all_pat) >= 5 else None
    global_rev = st.median(all_rev) if len(all_rev) >= 5 else None
    ind_med = {}
    for ind, d in by_ind.items():
        ind_med[ind] = {
            "pat_med": st.median(d["pat"]) if len(d["pat"]) >= 3 else global_pat,
            "rev_med": st.median(d["rev"]) if len(d["rev"]) >= 3 else global_rev,
            "n_ind": len(d["pat"]),
        }
    return ind_med, {"pat_med": global_pat, "rev_med": global_rev}


def _passes_liquidity(fo_rec, eq_rec):
    fut_cr = ((fo_rec or {}).get("trf_val") or 0) / 1e7
    eq_cr = (eq_rec or {}).get("turnover_cr") or 0
    if fo_rec and eq_rec:
        return fut_cr >= MIN_FUT_TRF_CR or eq_cr >= MIN_EQ_TURNOVER_CR
    if fo_rec:
        return fut_cr >= MIN_FUT_TRF_CR
    if eq_rec:
        return eq_cr >= MIN_EQ_TURNOVER_CR
    return True


def _mk_pick(sym, name, industry, direction, engine, score, catalyst, t, horizon,
             invalidation, confirm_rule, features, lot_size=0):
    lv = A.trade_levels(direction, t["close"], t["atr"], engine=engine, horizon=horizon)
    if not lv:
        return None
    return {
        "sym": sym,
        "name": name,
        "industry": industry,
        "direction": direction,
        "engine": engine,
        "score": round(score, 1),
        "catalyst": catalyst,
        **lv,
        "lot_size": lot_size or 0,
        "horizon": horizon,
        "invalidation": invalidation,
        "confirm_rule": confirm_rule,
        "features": features,
    }


def scan_universe(
    stocks,
    ind_of,
    bench_bars,
    as_of_dt: dt.datetime,
    prev_session_close: dt.datetime,
    fo_bhav_today=None,
    fo_bhav_prev=None,
    eq_bhav_today=None,
    deliv_hist_map=None,
    upcoming_bm=None,
    policy=None,
    llm_extractions=None,
    btst_live_quotes=None,
):
    """Run all 6 point-in-time engines as of `as_of_dt`.
    Fail-closed: uses DEFAULT_ENGINE_POLICY (all trade engines disabled) when `policy` is None.
    Strict zero-lookahead: filters bars, filings, and announcements <= `as_of_dt`."""
    pol = policy if policy is not None else DEFAULT_ENGINE_POLICY
    as_of_d = as_of_dt.date().isoformat()
    bench_before = [b for b in (bench_bars or []) if b["d"] <= as_of_d]
    tech_by_sym = {}
    qf_by_sym = {}
    avoid = []
    disagreements = []

    for s, x in stocks.items():
        if fo_bhav_today is not None and s not in fo_bhav_today:
            continue
        bars = [b for b in (x.get("bars") or []) if b["d"] <= as_of_d]
        if btst_live_quotes and s in btst_live_quotes:
            lq = btst_live_quotes[s]
            if lq.get("last") and (not bars or bars[-1]["d"] < as_of_d):
                bars = bars + [{
                    "d": as_of_d,
                    "o": lq.get("open") or lq["last"],
                    "h": lq.get("high") or lq["last"],
                    "l": lq.get("low") or lq["last"],
                    "c": lq["last"],
                    "pc": lq.get("prev") or (bars[-1]["c"] if bars else lq["last"]),
                    "v": lq.get("vol") or 0,
                }]
        if len(bars) < 30:
            continue
        if any(A.is_split_bar(b) for b in bars[-5:]):
            avoid.append({"sym": s, "name": x.get("name", s), "reason": "unadjusted split/bonus bar in last 5 sessions"})
            continue
        fo_rec = (fo_bhav_today or {}).get(s)
        eq_rec = (eq_bhav_today or {}).get(s)
        if not _passes_liquidity(fo_rec, eq_rec):
            avoid.append({"sym": s, "name": x.get("name", s), "reason": "below min F&O/equity liquidity"})
            continue
        deliv_hist = (deliv_hist_map or {}).get(s)
        t = A.tech(bars, bench_before=bench_before, deliv_hist=deliv_hist)
        if not t or not t.get("atr"):
            continue
        tech_by_sym[s] = t

        fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= as_of_dt]
        qf = A.quarter_facts(fils[:6]) if fils else None
        if qf:
            qf_by_sym[s] = qf

        if t.get("r1") is not None and abs(t["r1"]) >= 0.06:
            avoid.append({"sym": s, "name": x.get("name", s), "reason": f"already moved {A.pct(t['r1'], 1)} today"})
        elif t.get("r5") is not None and abs(t["r5"]) >= 0.14:
            avoid.append({"sym": s, "name": x.get("name", s), "reason": f"extended {A.pct(t['r5'], 1)} over 5 sessions"})

    sec_stats = compute_sector_stats(tech_by_sym, ind_of)
    ind_med, global_med = compute_season_peer_medians(stocks, ind_of, as_of_dt)

    mcap_rev_ratios = {}
    for s, qf in qf_by_sym.items():
        t = tech_by_sym.get(s)
        if t and qf.get("shares") and qf.get("annual_rev_cr") and qf["annual_rev_cr"] > 0:
            mcap_cr = qf["shares"] * t["close"] / 1e7
            mcap_rev_ratios[s] = (mcap_cr, mcap_cr / qf["annual_rev_cr"])

    candidates = []
    watch = []
    oi_info_by_sym = {}
    for s, t in tech_by_sym.items():
        fo_rec = (fo_bhav_today or {}).get(s)
        prev_fo = (fo_bhav_prev or {}).get(s)
        oi_info_by_sym[s] = A.clean_oi_change(fo_rec, prev_fo) if fo_rec else {"doi": None, "rollover": False}

    for s, t in tech_by_sym.items():
        x = stocks[s]
        name = x.get("name", s)
        ind = ind_of.get(s, "Other")
        qf = qf_by_sym.get(s) or {}
        mcap_cr = mcap_rev_ratios[s][0] if s in mcap_rev_ratios else None
        ann_rev_cr = qf.get("annual_rev_cr")
        lot_size = (fo_bhav_today or {}).get(s, {}).get("lot") or 0
        oi_info = oi_info_by_sym[s]
        doi = oi_info.get("doi")
        fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= as_of_dt]
        anns = x.get("anns") or []

        # -------- Engine 1: Overnight / Fresh Catalyst --------
        if pol.get("overnight_catalyst", {}).get("enabled", False):
            cat_cands = []
            for a in anns:
                w = parse_date(a.get("an_dt"))
                if not w or not (prev_session_close < w <= as_of_dt):
                    continue
                desc = a.get("desc") or ""
                if A.is_routine(desc):
                    continue
                raw_txt = (a.get("attchmntText") or "") + " " + (a.get("pdf_text") or "")
                ext = (llm_extractions or {}).get(f"{s}|{a.get('an_dt')}") or {}
                sent, strength, kw = A.classify(desc, a.get("attchmntText"), a.get("pdf_text", ""))

                # LLM extractor never overrides keyword sentiment into a trade by itself; log disagreements.
                if ext:
                    ext_dir = ext.get("direction")
                    kw_dir = {"pos": "positive", "neg": "negative", "neutral": "neutral"}[sent]
                    if sent != "neutral" and ext_dir in ("positive", "negative", "neutral") and ext_dir != kw_dir:
                        disagreements.append(f"{s}: keyword={kw_dir} ({kw}) vs llm={ext_dir} on {desc}")
                        continue
                    if ext.get("material") is False:
                        avoid.append({"sym": s, "name": name, "reason": f"LLM flagged non-material ({desc})"})
                        continue
                if sent == "neutral":
                    continue

                if ext.get("amount_kind") == "rated_debt" or A.is_credit_rating_filing(desc, raw_txt):
                    amt = None
                elif ext and "amount_cr" in ext:
                    amt = ext.get("amount_cr")
                else:
                    amt = A.amount_cr(raw_txt)

                is_prop = bool(ext.get("is_proposed")) or A.is_proposed_notice(desc, raw_txt)
                eff_amt = (amt * 0.25) if (amt and is_prop) else amt
                mat = A.materiality(eff_amt, mcap_cr, ann_rev_cr)

                guidance_ev = ext.get("guidance") in ("raised", "cut")
                gov_ev = kw in A.GOVERNANCE
                sev_op_ev = kw in _SEVERE_OPERATIONAL_KWS

                # Strict materiality gate: medium/high tier required unless guidance/governance/severe-operational.
                if not (guidance_ev or gov_ev or sev_op_ev):
                    if mat["tier"] not in ("medium", "high"):
                        why_skip = (
                            f"amount/mcap missing ({desc})" if mat["tier"] is None
                            else f"low materiality Rs.{A.inr(amt, 1)} cr ({A.pct(mat['pct_mcap'], 2)} mcap, {A.pct(mat['pct_rev'], 2)} rev)"
                        )
                        avoid.append({"sym": s, "name": name, "reason": why_skip})
                        continue

                direction = "LONG" if sent == "pos" else "SHORT"
                r5 = t.get("r5") or 0
                if (direction == "LONG" and r5 >= 0.10) or (direction == "SHORT" and r5 <= -0.10):
                    avoid.append({"sym": s, "name": name, "reason": f"catalyst already priced ({A.pct(r5, 1)} 5d)"})
                    continue

                sc = 45.0 + strength * 6.0
                if mat["tier"] == "high":
                    sc += 22.0
                elif mat["tier"] == "medium":
                    sc += 14.0
                if guidance_ev:
                    sc += 15.0
                if gov_ev or sev_op_ev:
                    sc += 15.0
                if is_prop:
                    sc -= 8.0

                mat_bits = []
                if amt:
                    mat_bits.append(f"Rs.{A.inr(amt, 0)}cr" + (" proposed" if is_prop else ""))
                if mat.get("pct_mcap") is not None:
                    mat_bits.append(f"{mat['pct_mcap'] * 100:.2f}% mcap")
                if mat.get("pct_rev") is not None:
                    mat_bits.append(f"{mat['pct_rev'] * 100:.2f}% rev")
                mat_txt = f" ({', '.join(mat_bits)})" if mat_bits else ""
                cat_txt = (ext.get("summary") or f"{desc} [{kw}]") + (mat_txt if ext.get("summary") and mat_txt and "Rs." not in ext.get("summary", "") else ("" if ext.get("summary") else mat_txt))
                cat_cands.append((sc, direction, cat_txt, w, mat, amt, is_prop))
            if cat_cands:
                cat_cands.sort(reverse=True)
                sc, direction, cat_txt, w, mat, amt, is_prop = cat_cands[0]
                if sc >= pol.get("overnight_catalyst", {}).get("score_threshold", 65.0):
                    inv_txt = (
                        "Gap fails or reverses >1.5% at 09:30 / close < stop" if direction == "LONG"
                        else "Gap reverses >1.5% at 09:30 / close > stop"
                    )
                    pk = _mk_pick(
                        s, name, ind, direction, "overnight_catalyst", sc, cat_txt, t,
                        HORIZON["overnight_catalyst"], inv_txt,
                        "Hold opening gap & trade above/below open + VWAP with >=1.1x vol pace or OI confirm",
                        {"filed_at": w.isoformat(), "amt_cr": amt, "is_proposed": is_prop,
                         "mat_tier": mat.get("tier"), "pct_mcap": mat.get("pct_mcap"),
                         "pct_rev": mat.get("pct_rev"), "r1": t["r1"], "r5": t["r5"], "atr_pct": t["atr_pct"]},
                        lot_size=lot_size,
                    )
                    if pk:
                        candidates.append(pk)

        # -------- Engine 2: Results Follow-Through (PEAD) --------
        if pol.get("results_pead", {}).get("enabled", False) and fils and qf:
            filed_dt = dt.datetime.fromisoformat(fils[0]["when"])
            age_h = (as_of_dt - filed_dt).total_seconds() / 3600.0
            if 0 <= age_h <= 72 and filed_dt <= dt.datetime.combine(as_of_dt.date(), dt.time(15, 30)):
                pmed = ind_med.get(ind, global_med)
                pat_yoy = qf.get("pat_yoy")
                rev_yoy = qf.get("rev_yoy")
                pat_surp = (pat_yoy - pmed["pat_med"]) if (pat_yoy is not None and pmed.get("pat_med") is not None) else None
                rev_surp = (rev_yoy - pmed["rev_med"]) if (rev_yoy is not None and pmed.get("rev_med") is not None) else None
                ex1 = t.get("excess_1d")
                v1 = t.get("vol_1d") or 0
                clv_v = t.get("clv") or 0.5
                mbps = qf.get("margin_yoy_bps") or 0
                accel = qf.get("pat_accel") or 0
                if ex1 is not None and v1 >= 1.4:
                    long_ok = (
                        not qf.get("exceptional_flag")
                        and ((pat_surp is not None and pat_surp > 0.05) or (pat_yoy is not None and pat_yoy > 0.15))
                        and mbps >= -100
                        and 0.015 <= ex1 <= 0.08
                        and clv_v >= 0.55
                    )
                    short_ok = (
                        ((pat_surp is not None and pat_surp < -0.10) or (pat_yoy is not None and pat_yoy < -0.15) or qf.get("loss"))
                        and -0.08 <= ex1 <= -0.02
                        and clv_v <= 0.45
                    )
                    if long_ok or short_ok:
                        direction = "LONG" if long_ok else "SHORT"
                        sc = 54.0 + min(20.0, abs(pat_surp or pat_yoy or 0) * 30.0) + min(12.0, v1 * 3.0)
                        if (direction == "LONG" and accel > 0.05) or (direction == "SHORT" and accel < -0.05):
                            sc += 6.0
                        if (direction == "LONG" and mbps > 100) or (direction == "SHORT" and mbps < -100):
                            sc += 6.0
                        if sc >= pol.get("results_pead", {}).get("score_threshold", 60.0):
                            surp_str = f"PAT {A.pct(pat_yoy)} YoY (vs peer med {A.pct(pmed.get('pat_med'))})"
                            cat = f"{A.quarter_label(qf['qe'])} PEAD: {surp_str}, Day-1 {A.pct(ex1, 1)} vs Nifty on {v1:.1f}x vol"
                            inv_txt = "Reverses below open/VWAP or close < stop" if direction == "LONG" else "Reverses above open/VWAP or close > stop"
                            pk = _mk_pick(
                                s, name, ind, direction, "results_pead", sc, cat, t,
                                HORIZON["results_pead"], inv_txt,
                                "Follow-through with open/VWAP & >=1.1x vol pace at 09:30",
                                {"qe": qf["qe"], "pat_yoy": pat_yoy, "pat_surp": pat_surp, "rev_surp": rev_surp,
                                 "margin_yoy_bps": mbps, "pat_accel": accel, "excess_1d": ex1, "vol_1d": v1, "clv": clv_v},
                                lot_size=lot_size,
                            )
                            if pk:
                                candidates.append(pk)

        # -------- Engine 3: OI + Price Quadrant (rollover-excluded) --------
        if pol.get("oi_quadrant", {}).get("enabled", False) and doi is not None:
            r1 = t.get("r1") or 0
            r5 = t.get("r5") or 0
            ex1 = t.get("excess_1d") if t.get("excess_1d") is not None else r1
            v1 = t.get("vol_1d") or 0
            clv_v = t.get("clv") or 0.5
            s50 = t.get("sma50")
            quad, direction = None, None
            if r1 >= 0.015 and ex1 >= 0.01 and doi >= 0.05 and v1 >= 1.3 and clv_v >= 0.60 and s50 and t["close"] > s50 and r5 < 0.08:
                quad, direction = "long_buildup", "LONG"
            elif r1 <= -0.02 and ex1 <= -0.015 and doi >= 0.05 and v1 >= 1.3 and clv_v <= 0.40 and r5 > -0.08:
                quad, direction = "short_buildup", "SHORT"
            elif r1 >= 0.02 and ex1 >= 0.015 and doi <= -0.05 and v1 >= 1.3 and clv_v >= 0.65 and r5 < 0.08:
                quad, direction = "short_covering", "LONG"
            elif r1 <= -0.02 and ex1 <= -0.015 and doi <= -0.05 and v1 >= 1.3 and clv_v <= 0.35 and r5 > -0.08:
                quad, direction = "long_unwinding", "SHORT"
            if quad and direction:
                allowed_quads = pol.get("oi_quadrant", {}).get("allowed_quads")
                if allowed_quads is None or quad in allowed_quads:
                    sc = 52.0 + min(22.0, abs(doi) * 120.0) + min(14.0, abs(ex1) * 300.0) + min(10.0, (v1 - 1.0) * 4.0)
                    if sc >= pol.get("oi_quadrant", {}).get("score_threshold", 60.0):
                        cat = f"OI {quad.replace('_', ' ')}: {A.pct(r1, 1)} ({A.pct(ex1, 1)} vs Nifty), OI {A.pct(doi)}, {v1:.1f}x vol"
                        inv_txt = "OI reverses or close < stop" if direction == "LONG" else "OI reverses or close > stop"
                        pk = _mk_pick(
                            s, name, ind, direction, "oi_quadrant", sc, cat, t,
                            HORIZON["oi_quadrant"], inv_txt,
                            "Opening price holds direction & live FUT OI / >=1.1x vol pace at 09:30",
                            {"quadrant": quad, "doi": doi, "excess_1d": ex1, "vol_1d": v1, "clv": clv_v,
                             "dte": (fo_bhav_today or {}).get(s, {}).get("dte")},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)

        # -------- Engine 4: Sector Theme + Laggard --------
        ss = sec_stats.get(ind)
        if pol.get("sector_laggard", {}).get("enabled", False) and ss:
            ex5 = t.get("excess_5d")
            s50 = t.get("sma50")
            s20 = t.get("sma20")
            v1 = t.get("vol_1d") or 0
            r1 = t.get("r1") or 0
            clv_v = t.get("clv") or 0.5
            if ex5 is not None and s50 and s20:
                lag5 = ex5 - ss["ex5"]
                if ss["ex5"] >= 0.015 and ss["ex21"] >= 0.02 and lag5 <= -0.015 and t["close"] > s50 and r1 > 0 and v1 >= 1.2 and clv_v >= 0.55:
                    sc = 50.0 + min(20.0, ss["ex5"] * 400.0) + min(15.0, abs(lag5) * 300.0) + min(10.0, v1 * 3.0)
                    if sc >= pol.get("sector_laggard", {}).get("score_threshold", 60.0):
                        cat = f"{ind} strong ({A.pct(ss['ex5'], 1)} 5d vs Nifty), laggard catching up ({v1:.1f}x vol)"
                        pk = _mk_pick(
                            s, name, ind, "LONG", "sector_laggard", sc, cat, t,
                            HORIZON["sector_laggard"],
                            "Sector reverses below Nifty or close < stop",
                            "Stock > open & VWAP with >=1.1x vol pace at 09:30",
                            {"sec_ex5": ss["ex5"], "sec_ex21": ss["ex21"], "lag5": lag5, "vol_1d": v1, "dist_sma50": t["dist_sma50"]},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)
                elif ss["ex5"] <= -0.015 and ss["ex21"] <= -0.02 and lag5 >= 0.015 and t["close"] < s20 and r1 < 0 and v1 >= 1.2 and clv_v <= 0.45:
                    sc = 50.0 + min(20.0, abs(ss["ex5"]) * 400.0) + min(15.0, lag5 * 300.0) + min(10.0, v1 * 3.0)
                    if sc >= pol.get("sector_laggard", {}).get("score_threshold", 60.0):
                        cat = f"{ind} weak ({A.pct(ss['ex5'], 1)} 5d vs Nifty), laggard breaking down ({v1:.1f}x vol)"
                        pk = _mk_pick(
                            s, name, ind, "SHORT", "sector_laggard", sc, cat, t,
                            HORIZON["sector_laggard"],
                            "Sector bounces above Nifty or close > stop",
                            "Stock < open & VWAP with >=1.1x vol pace at 09:30",
                            {"sec_ex5": ss["ex5"], "sec_ex21": ss["ex21"], "lag5": lag5, "vol_1d": v1, "dist_sma20": t["dist_sma20"]},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)

        # -------- Engine 5: Pullback in Uptrend / Delivery-Confirmed Breakout --------
        if pol.get("pullback_breakout", {}).get("enabled", False):
            ex21 = t.get("excess_21d")
            s20, s50 = t.get("sma20"), t.get("sma50")
            r1, r5 = t.get("r1") or 0, t.get("r5") or 0
            ap = t.get("atr_pct") or 0.02
            v1 = t.get("vol_1d") or 0
            vr = t.get("vol_ratio") or 1.0
            clv_v = t.get("clv") or 0.5
            dr = t.get("deliv_ratio")
            d52 = t.get("dist_52w_high")
            if ex21 is not None and s20 and s50:
                atr_move = r1 / ap if ap > 0 else 0
                if (
                    ex21 >= 0.02 and t["close"] > s20 > s50
                    and (d52 is not None and d52 >= -0.05)
                    and atr_move >= 1.0 and v1 >= 1.8 and clv_v >= 0.70 and r5 <= 0.08
                    and (dr is None or dr >= 1.10)
                ):
                    sc = 54.0 + min(18.0, atr_move * 8.0) + min(14.0, (v1 - 1.0) * 5.0) + (8.0 if (dr or 0) >= 1.3 else 0.0)
                    if sc >= pol.get("pullback_breakout", {}).get("score_threshold", 60.0):
                        del_txt = f", deliv {dr:.1f}x" if dr else ""
                        cat = f"Near-52w breakout (+{atr_move:.1f}x ATR, {v1:.1f}x vol{del_txt}, CLV {clv_v:.2f})"
                        pk = _mk_pick(
                            s, name, ind, "LONG", "pullback_breakout", sc, cat, t,
                            HORIZON["pullback_breakout"],
                            "Fails breakout below 20-DMA or close < stop",
                            "Holds above open/VWAP with >=1.1x vol pace at 09:30",
                            {"setup": "breakout", "atr_move": atr_move, "vol_1d": v1, "vol_ratio": vr, "deliv_ratio": dr, "clv": clv_v},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)
                elif (
                    ex21 >= 0.03 and t["close"] > s50
                    and -0.035 <= (t.get("dist_sma20") or 0) <= 0.015
                    and r5 <= -0.035 and (doi is None or doi < 0.04)
                    and (clv_v >= 0.55 or (dr is not None and dr >= 1.15))
                ):
                    sc = 52.0 + min(18.0, abs(r5) * 200.0) + min(12.0, ex21 * 150.0) + (8.0 if clv_v >= 0.65 else 0.0)
                    if sc >= pol.get("pullback_breakout", {}).get("score_threshold", 60.0):
                        cat = f"Uptrend pullback ({A.pct(r5, 1)} 5d vs +{A.pct(ex21, 1)} 21d RS, above 50-DMA)"
                        pk = _mk_pick(
                            s, name, ind, "LONG", "pullback_breakout", sc, cat, t,
                            HORIZON["pullback_breakout"],
                            "Breaks 50-DMA or close < stop",
                            "Opens firm & holds above VWAP with >=1.1x vol pace at 09:30",
                            {"setup": "pullback", "r5": r5, "excess_21d": ex21, "doi": doi, "deliv_ratio": dr, "clv": clv_v},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)
                elif (
                    ex21 <= -0.03 and t["close"] < s20 < s50
                    and atr_move <= -1.0 and v1 >= 1.8 and clv_v <= 0.30 and r5 >= -0.08
                ):
                    sc = 54.0 + min(18.0, abs(atr_move) * 8.0) + min(14.0, (v1 - 1.0) * 5.0)
                    if sc >= pol.get("pullback_breakout", {}).get("score_threshold", 60.0):
                        cat = f"Downtrend breakdown ({atr_move:.1f}x ATR, {v1:.1f}x vol, CLV {clv_v:.2f})"
                        pk = _mk_pick(
                            s, name, ind, "SHORT", "pullback_breakout", sc, cat, t,
                            HORIZON["pullback_breakout"],
                            "Reclaims 20-DMA or close > stop",
                            "Stays below open/VWAP with >=1.1x vol pace at 09:30",
                            {"setup": "breakdown", "atr_move": atr_move, "vol_1d": v1, "clv": clv_v},
                            lot_size=lot_size,
                        )
                        if pk:
                            candidates.append(pk)

        # -------- Engine 6: Pre-Results Watch (WATCH ONLY, never emits LONG/SHORT) --------
        if upcoming_bm and s in upcoming_bm:
            bm_date = upcoming_bm[s]
            expected_qe = _last_qtr_end(bm_date)
            already_reported = bool(fils and fils[0]["qe"] >= expected_qe.isoformat())
            if not already_reported and qf:
                pmed = ind_med.get(ind, global_med)
                runup_vs_sec = None
                if ss and t.get("excess_21d") is not None:
                    runup_vs_sec = t["excess_21d"] - ss["ex21"]
                val_pct = None
                if s in mcap_rev_ratios and len(mcap_rev_ratios) >= 10:
                    vals_sorted = sorted(v[1] for v in mcap_rev_ratios.values())
                    rank_v = sum(1 for v in vals_sorted if v <= mcap_rev_ratios[s][1])
                    val_pct = round(100.0 * rank_v / len(vals_sorted), 1)
                watch.append({
                    "sym": s,
                    "name": name,
                    "industry": ind,
                    "direction": "WATCH",
                    "engine": "pre_results_watch",
                    "results_date": bm_date.isoformat(),
                    "peer_pat_med": pmed.get("pat_med"),
                    "runup_vs_sector": runup_vs_sec,
                    "deliv_pct": t.get("deliv_pct"),
                    "deliv_ratio": t.get("deliv_ratio"),
                    "oi_doi": doi,
                    "val_percentile": val_pct,
                    "cmp": round(t["close"], 2),
                    "confirm_rule": "Wait for XBRL filing + Day-1 >+1.5%/-2% excess move on >=1.4x volume (results_pead)",
                })

    candidates.sort(key=lambda c: (-c["score"], c["sym"]))
    best_by_sym = {}
    for c in candidates:
        if c["sym"] not in best_by_sym:
            best_by_sym[c["sym"]] = c
    ranked = sorted(best_by_sym.values(), key=lambda c: (-c["score"], c["sym"]))

    picks = []
    sec_counts = {}
    for c in ranked:
        if len(picks) >= MAX_PICKS:
            break
        ind = c["industry"]
        if ind != "Other" and sec_counts.get(ind, 0) >= MAX_PER_SECTOR:
            continue
        sec_counts[ind] = sec_counts.get(ind, 0) + 1
        picks.append(c)

    avoid_seen = {}
    for a in avoid:
        if a["sym"] not in avoid_seen:
            avoid_seen[a["sym"]] = a

    return {
        "picks": picks,
        "all_candidates": ranked,
        "avoid": sorted(avoid_seen.values(), key=lambda a: a["sym"])[:25],
        "watch": sorted(watch, key=lambda w: (w["results_date"], w["sym"])),
        "disagreements": disagreements,
        "abstain": len(picks) == 0,
    }


def _last_qtr_end(d: dt.date):
    for m in (12, 9, 6, 3):
        cand = dt.date(d.year, m, 31 if m in (12, 3) else 30)
        if cand < d:
            return cand
    return dt.date(d.year - 1, 12, 31)
