"""v3 Ranked NSE F&O Momentum Engines (separate per-engine signals, zero-lookahead, fail-closed).

Four distinct engine groups (separately emitted, separately tracked):
A. pre_results_anticipation - Pre-results directional bias + gap-risk flag (1-5 sessions before results)
B. brokerage_action         - Firm rating/target actions (UNVALIDATED live-track only)
C. overnight_catalyst       - Material post-close/pre-open filings + coverage diagnostics + catalyst WATCH
D. daily_momentum           - Top gainers/losers continuation + oi_quadrant / results_pead / pullback_breakout / sector_laggard
"""
import datetime as dt
import re
import statistics as st

import analysis as A
from nse import parse_date

HORIZON = {
    "pre_results_anticipation": 4,
    "brokerage_action": 3,
    "overnight_catalyst": 3,
    "daily_momentum": 3,
    "results_pead": 3,
    "oi_quadrant": 3,
    "sector_laggard": 3,
    "pullback_breakout": 3,
}

ENGINE_GROUP = {
    "pre_results_anticipation": "pre_results",
    "brokerage_action": "brokerage",
    "overnight_catalyst": "catalyst",
    "daily_momentum": "daily_momentum",
    "results_pead": "daily_momentum",
    "oi_quadrant": "daily_momentum",
    "sector_laggard": "daily_momentum",
    "pullback_breakout": "daily_momentum",
}

MIN_FUT_TRF_CR = 25.0
MIN_EQ_TURNOVER_CR = 15.0
MAX_PICKS = 5
MAX_PER_SECTOR = 2

# Fail-closed default: all backtested engines disabled if data/backtest_oos.json is missing/corrupt.
DEFAULT_ENGINE_POLICY = {
    "pre_results_anticipation": {"enabled": False, "status": "WATCH-BIAS", "bias_only": True, "score_threshold": 30.0},
    "brokerage_action": {"enabled": True, "status": "UNVALIDATED", "score_threshold": 55.0},
    "overnight_catalyst": {"enabled": False, "status": "DISABLED", "score_threshold": 65.0},
    "daily_momentum": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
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

_TIER1_FIRMS = (
    "jefferies", "clsa", "nomura", "goldman sachs", "goldman", "morgan stanley",
    "citi", "citigroup", "hsbc", "ubs", "bernstein", "bofa", "bank of america",
    "jpmorgan", "jp morgan", "motilal oswal", "kotak", "nuvama", "icici securities",
    "investec", "macquarie", "axis capital",
)
_TIER2_FIRMS = (
    "emkay", "jm financial", "sbi caps", "hdfc securities", "sharekhan",
    "anand rathi", "elara", "dam capital", "prabhudas", "centum", "nirmal bang",
    "antique", "dolat", "phillipcapital", "systematix", "iifl",
)


def confirm_signal_rule(direction, prev_c, open_px, cur_px, vwap=None, vol_pace=None, live_doi=None):
    """Shared 09:30 confirmation rule used identically in live confirm_picks and backtest."""
    if not prev_c or not open_px or not cur_px or prev_c <= 0 or open_px <= 0:
        return "WAIT", "incomplete price fields", {}
    is_long = direction == "LONG"
    gap = open_px / prev_c - 1.0
    chg = cur_px / prev_c - 1.0
    stats = {"gap": gap, "chg": chg, "vwap": vwap, "vol_pace": vol_pace, "live_doi": live_doi}

    if (is_long and gap <= -0.04) or (not is_long and gap >= 0.04):
        return "DROP", f"adverse opening gap {A.pct(gap, 1)}", stats
    if (is_long and chg >= 0.04) or (not is_long and chg <= -0.04):
        return "WAIT", f"already moved {A.pct(chg, 1)} (>=4% in trade direction)", stats
    if is_long and chg <= -0.015 and cur_px < open_px and (vwap is None or cur_px < vwap):
        return "DROP", f"failed below open & VWAP ({A.pct(chg, 1)})", stats
    if not is_long and chg >= 0.015 and cur_px > open_px and (vwap is None or cur_px > vwap):
        return "DROP", f"squeezed above open & VWAP ({A.pct(chg, 1)})", stats

    open_ok = (cur_px >= open_px * 0.997 and chg >= 0.002) if is_long else (cur_px <= open_px * 1.003 and chg <= -0.002)
    vwap_ok = (vwap is None) or (cur_px >= vwap * 0.997 if is_long else cur_px <= vwap * 1.003)
    vol_ok = vol_pace is not None and vol_pace >= 1.10
    oi_ok = live_doi is not None and abs(live_doi) >= 0.03

    if open_ok and vwap_ok and (vol_ok or oi_ok):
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
    if not (vol_ok or oi_ok):
        vp = f"{vol_pace:.1f}x" if vol_pace is not None else "n/a"
        oi = A.pct(live_doi) if live_doi is not None else "n/a"
        why_wait.append(f"weak confirmation (vol pace {vp} < 1.1x, OI {oi})")
    return "WAIT", "WAIT: " + ", ".join(why_wait), stats


def compute_sector_stats(tech_by_sym, ind_of):
    ex5_all = [t["excess_5d"] for t in tech_by_sym.values() if t and t.get("excess_5d") is not None]
    ex21_all = [t["excess_21d"] for t in tech_by_sym.values() if t and t.get("excess_21d") is not None]
    med5 = st.median(ex5_all) if ex5_all else 0.0
    med21 = st.median(ex21_all) if ex21_all else 0.0
    by_ind = {}
    for s, t in tech_by_sym.items():
        if not t:
            continue
        ind = ind_of.get(s, "Other")
        if ind != "Other":
            by_ind.setdefault(ind, []).append(t)
    out = {}
    for ind, ts in by_ind.items():
        if len(ts) < 3:
            continue
        v5 = [t["excess_5d"] for t in ts if t.get("excess_5d") is not None]
        v21 = [t["excess_21d"] for t in ts if t.get("excess_21d") is not None]
        if len(v5) >= 3 and len(v21) >= 3:
            out[ind] = {"n": len(ts), "ex5": st.median(v5) - med5, "ex21": st.median(v21) - med21}
    return out


def compute_season_peer_medians(stocks, ind_of, cutoff_dt):
    """Point-in-time median PAT/rev YoY & beat rate for peers strictly reported <= `cutoff_dt`."""
    by_ind = {}
    all_pat, all_rev, all_beats = [], [], []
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
        beat = None
        if qf.get("pat_yoy") is not None:
            all_pat.append(qf["pat_yoy"])
            beat = int(qf["pat_yoy"] > 0.10 or (qf.get("pat_accel") or 0) > 0.05)
            all_beats.append(beat)
            b = by_ind.setdefault(ind, {"pat": [], "rev": [], "beats": []})
            b["pat"].append(qf["pat_yoy"])
            b["beats"].append(beat)
        if qf.get("rev_yoy") is not None:
            all_rev.append(qf["rev_yoy"])
            by_ind.setdefault(ind, {"pat": [], "rev": [], "beats": []})["rev"].append(qf["rev_yoy"])
    g_pat = st.median(all_pat) if len(all_pat) >= 5 else None
    g_rev = st.median(all_rev) if len(all_rev) >= 5 else None
    g_beat = (sum(all_beats) / len(all_beats)) if len(all_beats) >= 5 else None
    ind_med = {}
    for ind, d in by_ind.items():
        ind_med[ind] = {
            "pat_med": st.median(d["pat"]) if len(d["pat"]) >= 3 else g_pat,
            "rev_med": st.median(d["rev"]) if len(d["rev"]) >= 3 else g_rev,
            "beat_rate": (sum(d["beats"]) / len(d["beats"])) if len(d["beats"]) >= 3 else g_beat,
            "n_ind": len(d["pat"]),
        }
    return ind_med, {"pat_med": g_pat, "rev_med": g_rev, "beat_rate": g_beat, "n_ind": len(all_pat)}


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
             invalidation, confirm_rule, features, lot_size=0, extra=None):
    lv = A.trade_levels(direction, t["close"], t["atr"], engine=engine, horizon=horizon)
    if not lv:
        return None
    obj = {
        "sym": sym,
        "name": name,
        "industry": industry,
        "direction": direction,
        "engine": engine,
        "group": ENGINE_GROUP.get(engine, "daily_momentum"),
        "score": round(score, 1),
        "catalyst": catalyst,
        **lv,
        "lot_size": lot_size or 0,
        "horizon": horizon,
        "invalidation": invalidation,
        "confirm_rule": confirm_rule,
        "features": features,
    }
    if extra:
        obj.update(extra)
    return obj


# ------------------------------------------------------------------ Engine A: Pre-Results Anticipation
def evaluate_pre_results_anticipation(
    s, x, t, qf, fils, bars, sec_stats, ind_med, global_med, mcap_rev_ratios,
    ind, doi, bm_date, as_of_dt, lot_size, llm_guidance=None, threshold=30.0
):
    """Point-in-time Pre-Results Anticipation engine (LONG/SHORT bias + gap-risk flag + half-risk)."""
    pmed = ind_med.get(ind, global_med)
    peer_pat = pmed.get("pat_med")
    peer_beat = pmed.get("beat_rate")
    peer_n = pmed.get("n_ind") or 0

    bias_score = 0.0
    drivers = []

    # 1. Peer season read-through (strictly peers already filed <= as_of_dt)
    if peer_pat is not None:
        if peer_pat >= 0.15 or (peer_beat is not None and peer_beat >= 0.65):
            bias_score += 25.0
            drivers.append(f"peers PAT {A.pct(peer_pat)} ({int((peer_beat or 0)*100)}% beat, n={peer_n})")
        elif peer_pat <= -0.10 or (peer_beat is not None and peer_beat <= 0.30):
            bias_score -= 25.0
            drivers.append(f"peers weak PAT {A.pct(peer_pat)} ({int((peer_beat or 0)*100)}% beat)")

    # 2. Company acceleration & margin trend + guidance
    pat_yoy = qf.get("pat_yoy")
    accel = qf.get("pat_accel")
    mbps = qf.get("margin_yoy_bps")
    if pat_yoy is not None and not qf.get("exceptional_flag"):
        if pat_yoy >= 0.15 and ((accel or 0) > 0 or (mbps or 0) > 50):
            bias_score += 25.0
            drivers.append(f"PAT {A.pct(pat_yoy)} YoY (accel {A.pct(accel) if accel is not None else 'n/a'})")
        elif pat_yoy <= -0.10 and ((accel or 0) < 0 or (mbps or 0) < -50):
            bias_score -= 25.0
            drivers.append(f"PAT slowing {A.pct(pat_yoy)} YoY")

    if llm_guidance == "raised":
        bias_score += 15.0
        drivers.append("guidance raised")
    elif llm_guidance == "cut":
        bias_score -= 15.0
        drivers.append("guidance cut")

    # 3. Expectations proxy: run-up vs sector, OI buildup, delivery, valuation
    ss = sec_stats.get(ind)
    runup_vs_sec = (t["excess_21d"] - ss["ex21"]) if (ss and t.get("excess_21d") is not None) else t.get("excess_21d")
    r5 = t.get("r5") or 0
    dr = t.get("deliv_ratio")
    if doi is not None and abs(doi) >= 0.04:
        if r5 > 0 and doi >= 0.04:
            bias_score += 15.0
            drivers.append(f"OI buildup {A.pct(doi)}")
        elif r5 < 0 and doi >= 0.04:
            bias_score -= 15.0
            drivers.append(f"short OI {A.pct(doi)}")
    if dr is not None and dr >= 1.20:
        if r5 >= 0:
            bias_score += 10.0
            drivers.append(f"deliv {dr:.1f}x")
        else:
            bias_score -= 5.0

    if ss:
        if ss["ex5"] >= 0.015 and ss["ex21"] >= 0.02:
            bias_score += 12.0
            drivers.append(f"sector {A.pct(ss['ex5'], 1)} 5d")
        elif ss["ex5"] <= -0.015 and ss["ex21"] <= -0.02:
            bias_score -= 12.0
            drivers.append(f"sector weak {A.pct(ss['ex5'], 1)} 5d")

    val_pct = None
    if s in mcap_rev_ratios and len(mcap_rev_ratios) >= 10:
        vals_sorted = sorted(v[1] for v in mcap_rev_ratios.values())
        rank_v = sum(1 for v in vals_sorted if v <= mcap_rev_ratios[s][1])
        val_pct = round(100.0 * rank_v / len(vals_sorted), 1)

    # Priced-in penalty
    if runup_vs_sec is not None:
        if runup_vs_sec >= 0.08 and bias_score > 0:
            bias_score -= 20.0
            drivers.append(f"priced-in check ({A.pct(runup_vs_sec, 1)} vs sec)")
        elif runup_vs_sec <= -0.08 and bias_score < 0:
            bias_score += 20.0
            drivers.append(f"oversold check ({A.pct(runup_vs_sec, 1)} vs sec)")
    if val_pct is not None and val_pct >= 85.0 and bias_score > 0:
        bias_score -= 10.0

    if abs(bias_score) < threshold or not drivers:
        return None

    direction = "LONG" if bias_score > 0 else "SHORT"
    hist_prof = A.historical_results_profile(fils, bars, as_of_dt)
    lv = A.trade_levels(direction, t["close"], t["atr"], engine="pre_results_anticipation", horizon=4)
    if not lv:
        return None
    stop_dist = abs(lv["entry"] - lv["stop"]) / lv["entry"]
    med_gap = hist_prof.get("med_gap")
    max_gap = hist_prof.get("max_gap")
    gap_risk_high = bool(
        (med_gap is not None and med_gap > stop_dist * 0.80)
        or (max_gap is not None and max_gap > stop_dist * 1.30)
    )
    gap_flag = "EXIT-BEFORE-RESULTS" if gap_risk_high else "HOLD-THROUGH-RESULTS"
    days_to_res = max(1, (bm_date - as_of_dt.date()).days)
    horizon = max(2, min(7, days_to_res + 1))

    exp_lo = hist_prof.get("med_move") or (t.get("atr_pct") or 0.02)
    exp_hi = hist_prof.get("p75_move") or (exp_lo * 1.6)
    driver_txt = (
        f"Results {bm_date:%d %b} [{gap_flag}] | "
        + ", ".join(drivers[:3])
        + f" | hist move ±{exp_lo * 100:.1f}–{exp_hi * 100:.1f}%"
    )
    inv_txt = "Breaks below stop or peer read-through flips" if direction == "LONG" else "Breaks above stop or peer read-through flips"

    return _mk_pick(
        s, x.get("name", s), ind, direction, "pre_results_anticipation", abs(bias_score), driver_txt, t,
        horizon, inv_txt,
        "Hold open/VWAP alignment with >=1.1x vol pace or OI confirm (half risk budget)",
        {
            "results_date": bm_date.isoformat(),
            "bias_score": round(bias_score, 1),
            "peer_pat_med": peer_pat,
            "peer_beat_rate": peer_beat,
            "runup_vs_sector": runup_vs_sec,
            "val_percentile": val_pct,
            "deliv_pct": t.get("deliv_pct"),
            "doi": doi,
            "hist_med_move": exp_lo,
            "hist_p75_move": exp_hi,
            "hist_med_gap": med_gap,
            "hist_max_gap": max_gap,
            "gap_flag": gap_flag,
        },
        lot_size=lot_size,
        extra={"half_risk_budget": True, "gap_flag": gap_flag, "results_date": bm_date.isoformat()},
    )


# ------------------------------------------------------------------ Engine B: Brokerage Action
def parse_brokerage_headline(title, pub_dt_iso, sym, company_name, cmp=None):
    """Parse firm tier, action direction, and target price from a brokerage news headline."""
    tl = (title or "").lower()
    firm, tier = None, 2
    for f in _TIER1_FIRMS:
        if f in tl:
            firm, tier = f.title(), 1
            break
    if not firm:
        for f in _TIER2_FIRMS:
            if f in tl:
                firm, tier = f.title(), 2
                break

    up_kw = re.search(r"\b(upgrades?|raises?\s+target|hikes?\s+target|initiates?\s+buy|initiates?\s+outperform|buy\s+rating|top\s+pick)\b", tl)
    dn_kw = re.search(r"\b(downgrades?|cuts?\s+target|reduces?\s+target|slashed\s+target|initiates?\s+sell|initiates?\s+underperform|sell\s+rating|underperform)\b", tl)
    if up_kw and not dn_kw:
        act = "upgrade" if "upgrad" in tl else "initiate_buy" if "initiat" in tl else "target_raise"
        direction = "LONG"
    elif dn_kw and not up_kw:
        act = "downgrade" if "downgrad" in tl else "initiate_sell" if "initiat" in tl else "target_cut"
        direction = "SHORT"
    else:
        return None

    m_tp = re.search(r"(?:target\s*(?:price)?\s*(?:at|to|of)?\s*|tp\s*(?:at|of)?\s*|rs\.?\s*|₹\s*)([\d,]+(?:\.\d+)?)", tl)
    tp = None
    if m_tp:
        try:
            cand = float(m_tp.group(1).replace(",", ""))
            if cand > 20 and (not cmp or 0.35 * cmp <= cand <= 3.0 * cmp):
                tp = cand
        except ValueError:
            tp = None
    upside = (tp / cmp - 1.0) if (tp and cmp and cmp > 0) else None
    return {
        "sym": sym,
        "firm": firm or "Brokerage",
        "tier": tier,
        "action_type": act,
        "direction": direction,
        "target_price": tp,
        "upside_pct": upside,
        "published_dt": pub_dt_iso,
        "title": title,
    }


def _match_symbol_in_headline(title_l, sym_l, short_words):
    if re.search(r"(?<![a-z0-9])" + re.escape(sym_l) + r"(?![a-z0-9])", title_l):
        return True
    toks = [w for w in short_words if len(w) >= 4]
    if not toks:
        return False
    need = 1 if len(toks) == 1 else 2
    return sum(1 for w in toks if w in title_l) >= need


def evaluate_brokerage_actions(stocks, tech_by_sym, ind_of, brokerage_feed, as_of_dt, fo_bhav_today):
    """Engine B: Brokerage / analyst rating & target price actions (UNVALIDATED live-track only)."""
    items = (brokerage_feed or {}).get("items") or []
    if not items:
        return []
    by_sym = {}
    for s, x in stocks.items():
        t = tech_by_sym.get(s)
        if not t:
            continue
        short = (x.get("name") or s).split(" Ltd")[0].split(" Limited")[0].lower()
        words = [w for w in re.split(r"[^a-z0-9]+", short) if w not in ("india", "the", "and", "of")]
        sym_l = s.lower()
        for it in items:
            pub = it.get("published_dt")
            if not pub or dt.datetime.fromisoformat(pub) > as_of_dt:
                continue
            if not _match_symbol_in_headline(it["title"].lower(), sym_l, words):
                continue
            parsed = parse_brokerage_headline(it["title"], pub, s, x.get("name", s), cmp=t["close"])
            if parsed:
                by_sym.setdefault(s, []).append(parsed)

    out = []
    for s, acts in by_sym.items():
        t = tech_by_sym[s]
        x = stocks[s]
        acts.sort(key=lambda a: a["published_dt"], reverse=True)
        top = acts[0]
        direction = top["direction"]
        same_dir = [a for a in acts if a["direction"] == direction]
        upside = top["upside_pct"]
        r1 = t.get("r1") or 0.0

        if direction == "LONG":
            if upside is not None and upside <= 0.10:
                continue
            if upside is None and top["action_type"] == "target_raise":
                continue
            if r1 >= 0.03:
                continue
        else:
            if upside is not None and upside >= -0.10:
                continue
            if r1 <= -0.03:
                continue

        sc = 55.0 + (12.0 if top["tier"] == 1 else 6.0) + (12.0 if len(same_dir) >= 2 else 0.0)
        if upside is not None:
            sc += min(15.0, abs(upside) * 40.0)

        tp_txt = f", TP {A.inr(top['target_price'], 0)} ({A.pct(upside, 1)})" if top.get("target_price") else ""
        multi_txt = f" [{len(same_dir)} firms]" if len(same_dir) >= 2 else ""
        cat = f"{top['firm']} {top['action_type'].replace('_', ' ')}{tp_txt}{multi_txt}"
        inv_txt = "Closes below stop" if direction == "LONG" else "Closes above stop"
        lot_size = (fo_bhav_today or {}).get(s, {}).get("lot") or 0
        pk = _mk_pick(
            s, x.get("name", s), ind_of.get(s, "Other"), direction, "brokerage_action",
            sc, cat, t, HORIZON["brokerage_action"], inv_txt,
            "Open/VWAP aligned & not already >=3% extended",
            {"firm": top["firm"], "tier": top["tier"], "action_type": top["action_type"],
             "target_price": top["target_price"], "upside_pct": upside,
             "published_dt": top["published_dt"], "n_firms": len(same_dir)},
            lot_size=lot_size,
        )
        if pk:
            out.append(pk)
    return out


# ------------------------------------------------------------------ Unified Universe Scan
def _pick_top_per_group(cands, max_n=MAX_PICKS, max_sec=MAX_PER_SECTOR):
    cands.sort(key=lambda c: (-c["score"], c["sym"]))
    best_by_sym = {}
    for c in cands:
        if c["sym"] not in best_by_sym:
            best_by_sym[c["sym"]] = c
    out, sec_cnt = [], {}
    for c in sorted(best_by_sym.values(), key=lambda x: (-x["score"], x["sym"])):
        if len(out) >= max_n:
            break
        ind = c["industry"]
        if ind != "Other" and sec_cnt.get(ind, 0) >= max_sec:
            continue
        sec_cnt[ind] = sec_cnt.get(ind, 0) + 1
        out.append(c)
    return out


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
    brokerage_feed=None,
):
    """Run all 4 v3 engine groups as of `as_of_dt` (fail-closed if `policy` is None)."""
    pol = policy if policy is not None else DEFAULT_ENGINE_POLICY
    as_of_d = as_of_dt.date().isoformat()
    bench_before = [b for b in (bench_bars or []) if b["d"] <= as_of_d]
    tech_by_sym, qf_by_sym = {}, {}
    avoid, disagreements = [], []

    for s, x in stocks.items():
        if fo_bhav_today is not None and s not in fo_bhav_today:
            continue
        bars = [b for b in (x.get("bars") or []) if b["d"] <= as_of_d]
        if btst_live_quotes and s in btst_live_quotes:
            lq = btst_live_quotes[s]
            if lq.get("last") and (not bars or bars[-1]["d"] < as_of_d):
                bars = bars + [{
                    "d": as_of_d, "o": lq.get("open") or lq["last"],
                    "h": lq.get("high") or lq["last"], "l": lq.get("low") or lq["last"],
                    "c": lq["last"], "pc": lq.get("prev") or (bars[-1]["c"] if bars else lq["last"]),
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
        t = A.tech(bars, bench_before=bench_before, deliv_hist=(deliv_hist_map or {}).get(s))
        if not t or not t.get("atr"):
            continue
        tech_by_sym[s] = t

        fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= as_of_dt]
        qf = A.quarter_facts(fils[:6]) if fils else None
        if qf:
            qf_by_sym[s] = qf

        ap = t.get("atr_pct") or 0.02
        if t.get("r1") is not None and (abs(t["r1"]) >= 0.05 or (ap > 0 and abs(t["r1"]) / ap >= 3.0)):
            avoid.append({"sym": s, "name": x.get("name", s), "reason": f"already moved {A.pct(t['r1'], 1)} today"})
        elif t.get("r5") is not None and abs(t["r5"]) >= 0.12:
            avoid.append({"sym": s, "name": x.get("name", s), "reason": f"extended {A.pct(t['r5'], 1)} over 5 sessions"})

    sec_stats = compute_sector_stats(tech_by_sym, ind_of)
    ind_med, global_med = compute_season_peer_medians(stocks, ind_of, as_of_dt)

    mcap_rev_ratios = {}
    for s, qf in qf_by_sym.items():
        t = tech_by_sym.get(s)
        if t and qf.get("shares") and qf.get("annual_rev_cr") and qf["annual_rev_cr"] > 0:
            mcap_cr = qf["shares"] * t["close"] / 1e7
            mcap_rev_ratios[s] = (mcap_cr, mcap_cr / qf["annual_rev_cr"])

    oi_info_by_sym = {}
    for s in tech_by_sym:
        fo_rec = (fo_bhav_today or {}).get(s)
        prev_fo = (fo_bhav_prev or {}).get(s)
        oi_info_by_sym[s] = A.clean_oi_change(fo_rec, prev_fo) if fo_rec else {"doi": None, "rollover": False}

    # Engine C diagnostics
    cat_diag = {
        "announcements_seen": 0, "routine_filtered": 0, "rating_filtered": 0,
        "keyword_neutral": 0, "disagreed_llm": 0, "amount_missing": 0,
        "mcap_missing": 0, "low_materiality": 0, "passed_materiality": 0,
        "passed_enter_threshold": 0, "watch_candidates": 0,
    }
    catalyst_watch = []
    by_group_cands = {"pre_results": [], "brokerage": [], "catalyst": [], "daily_momentum": []}

    # Engine B: Brokerage Action
    if pol.get("brokerage_action", {}).get("enabled", False) and brokerage_feed:
        by_group_cands["brokerage"] = evaluate_brokerage_actions(
            stocks, tech_by_sym, ind_of, brokerage_feed, as_of_dt, fo_bhav_today
        )

    # Top Gainers/Losers classification (Engine D board)
    ranked_r1 = sorted(
        [(t["r1"], s) for s, t in tech_by_sym.items() if t.get("r1") is not None],
        reverse=True,
    )
    top_gainers = {s for _, s in ranked_r1[:15]}
    top_losers = {s for _, s in ranked_r1[-15:]}
    top_movers_board = []

    for s, t in tech_by_sym.items():
        x = stocks[s]
        name = x.get("name", s)
        ind = ind_of.get(s, "Other")
        qf = qf_by_sym.get(s) or {}
        mcap_cr = mcap_rev_ratios[s][0] if s in mcap_rev_ratios else None
        ann_rev_cr = qf.get("annual_rev_cr")
        lot_size = (fo_bhav_today or {}).get(s, {}).get("lot") or 0
        doi = oi_info_by_sym[s].get("doi")
        fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= as_of_dt]
        bars = [b for b in (x.get("bars") or []) if b["d"] <= as_of_d]
        anns = x.get("anns") or []

        # -------- Engine A: Pre-Results Anticipation --------
        pre_pol = pol.get("pre_results_anticipation") or {}
        if upcoming_bm and s in upcoming_bm and (pre_pol.get("enabled") or pre_pol.get("bias_only")):
            bm_date = upcoming_bm[s]
            expected_qe = _last_qtr_end(bm_date)
            already_reported = bool(fils and fils[0]["qe"] >= expected_qe.isoformat())
            if not already_reported and qf and 1 <= (bm_date - as_of_dt.date()).days <= 7:
                # Extract any recent guidance in announcements <= as_of_dt
                llm_g = None
                for a in anns:
                    ext = (llm_extractions or {}).get(f"{s}|{a.get('an_dt')}") or {}
                    if ext.get("guidance") in ("raised", "cut"):
                        llm_g = ext["guidance"]
                        break
                pk_a = evaluate_pre_results_anticipation(
                    s, x, t, qf, fils, bars, sec_stats, ind_med, global_med, mcap_rev_ratios,
                    ind, doi, bm_date, as_of_dt, lot_size, llm_guidance=llm_g,
                    threshold=pre_pol.get("score_threshold", 30.0),
                )
                if pk_a:
                    if pre_pol.get("bias_only") or not pre_pol.get("enabled"):
                        pk_a["bias_only"] = True
                    by_group_cands["pre_results"].append(pk_a)

        # -------- Engine C: Overnight / Fresh Catalyst --------
        cat_pol = pol.get("overnight_catalyst") or {}
        cat_cands = []
        for a in anns:
            w = parse_date(a.get("an_dt"))
            if not w or not (prev_session_close < w <= as_of_dt):
                continue
            cat_diag["announcements_seen"] += 1
            desc = a.get("desc") or ""
            if A.is_routine(desc):
                cat_diag["routine_filtered"] += 1
                continue
            raw_txt = (a.get("attchmntText") or "") + " " + (a.get("pdf_text") or "")
            if A.is_credit_rating_filing(desc, raw_txt) and not any(
                k in raw_txt.lower() for k in ("downgrad", "outlook revised to negative", "rating watch negative", "default")
            ):
                cat_diag["rating_filtered"] += 1
                continue
            ext = (llm_extractions or {}).get(f"{s}|{a.get('an_dt')}") or {}
            sent, strength, kw = A.classify(desc, a.get("attchmntText"), a.get("pdf_text", ""))
            if ext:
                ext_dir = ext.get("direction")
                kw_dir = {"pos": "positive", "neg": "negative", "neutral": "neutral"}[sent]
                if sent != "neutral" and ext_dir in ("positive", "negative", "neutral") and ext_dir != kw_dir:
                    cat_diag["disagreed_llm"] += 1
                    disagreements.append(f"{s}: keyword={kw_dir} ({kw}) vs llm={ext_dir} on {desc}")
                    continue
                if ext.get("material") is False:
                    cat_diag["low_materiality"] += 1
                    continue
            if sent == "neutral":
                cat_diag["keyword_neutral"] += 1
                continue

            if ext.get("amount_kind") == "rated_debt" or A.is_credit_rating_filing(desc, raw_txt):
                raw_amt = None
            elif ext and ext.get("amount_cr") is not None:
                raw_amt = ext.get("amount_cr")
            else:
                raw_amt = A.amount_cr(raw_txt)

            is_prop = (
                bool(ext.get("is_proposed"))
                or (ext.get("amount_kind") == "penalty_proposed")
                or A.is_proposed_notice(desc, raw_txt)
            )
            sanity = A.check_amount_sanity(
                raw_amt, mcap_cr, ann_rev_cr,
                amount_kind=ext.get("amount_kind"),
                timeline=ext.get("timeline"),
                is_proposed=is_prop,
            )
            amt_unverified = sanity["unverified"]
            amt = sanity["amt"]
            eff_amt = (amt * 0.25) if (amt and is_prop) else amt
            mat = A.materiality(eff_amt, mcap_cr, ann_rev_cr)
            guidance_ev = ext.get("guidance") in ("raised", "cut")
            gov_ev = kw in A.GOVERNANCE
            sev_op_ev = kw in _SEVERE_OPERATIONAL_KWS

            if not (guidance_ev or gov_ev or sev_op_ev):
                if amt_unverified:
                    cat_diag["amount_missing"] += 1
                    avoid.append({"sym": s, "name": name, "reason": f"{sanity['reason']} ({desc})"})
                    continue
                if amt is None:
                    cat_diag["amount_missing"] += 1
                    avoid.append({"sym": s, "name": name, "reason": f"amount missing ({desc})"})
                    continue
                if mcap_cr is None and ann_rev_cr is None:
                    cat_diag["mcap_missing"] += 1
                    avoid.append({"sym": s, "name": name, "reason": f"mcap/rev missing ({desc})"})
                    continue
                if mat["tier"] not in ("medium", "high"):
                    cat_diag["low_materiality"] += 1
                    avoid.append({"sym": s, "name": name, "reason": f"low materiality Rs.{A.inr(amt, 1)} cr ({A.pct(mat['pct_mcap'], 2)} mcap)"})
                    continue

            cat_diag["passed_materiality"] += 1
            direction = "LONG" if sent == "pos" else "SHORT"
            r5 = t.get("r5") or 0
            if (direction == "LONG" and r5 >= 0.10) or (direction == "SHORT" and r5 <= -0.10):
                avoid.append({"sym": s, "name": name, "reason": f"catalyst already priced ({A.pct(r5, 1)} 5d)"})
                continue

            if is_prop:
                # Strict proposed/show-cause handling: probability-weighted strength & never scored like confirmed deal size
                sc = 45.0 + min(strength, 1) * 6.0 + (12.0 if mat["tier"] in ("medium", "high") else 0.0) - 10.0
            else:
                sc = 45.0 + strength * 6.0
                if mat["tier"] == "high":
                    sc += 22.0
                elif mat["tier"] == "medium":
                    sc += 14.0
                if guidance_ev:
                    sc += 15.0
                if gov_ev or sev_op_ev:
                    sc += 15.0

            mat_bits = []
            if amt_unverified:
                mat_bits.append("amt unverified")
            elif amt:
                mat_bits.append(f"Rs.{A.inr(amt, 0)}cr" + (" proposed" if is_prop else ""))
            if mat.get("pct_mcap") is not None:
                mat_bits.append(f"{mat['pct_mcap'] * 100:.2f}% mcap")
            if mat.get("pct_rev") is not None:
                mat_bits.append(f"{mat['pct_rev'] * 100:.2f}% rev")
            mat_txt = f" ({', '.join(mat_bits)})" if mat_bits else ""
            cat_txt = (ext.get("summary") or f"{desc} [{kw}]") + ("" if ext.get("summary") and "Rs." in ext.get("summary", "") else mat_txt)
            if amt_unverified and "amt unverified" not in cat_txt:
                cat_txt += " [amt unverified]"
            cat_cands.append((sc, direction, cat_txt, w, mat, amt, is_prop, amt_unverified))

        if cat_cands:
            cat_cands.sort(reverse=True)
            sc, direction, cat_txt, w, mat, amt, is_prop, amt_unverified = cat_cands[0]
            thr = cat_pol.get("score_threshold", 65.0)
            if cat_pol.get("enabled", False) and sc >= thr and not is_prop and not amt_unverified:
                cat_diag["passed_enter_threshold"] += 1
                inv_txt = "Gap fails or close < stop" if direction == "LONG" else "Gap reverses or close > stop"
                pk = _mk_pick(
                    s, name, ind, direction, "overnight_catalyst", sc, cat_txt, t,
                    HORIZON["overnight_catalyst"], inv_txt,
                    "Hold opening gap & open/VWAP with >=1.1x vol pace or OI confirm",
                    {"filed_at": w.isoformat(), "amt_cr": amt, "is_proposed": is_prop,
                     "amt_unverified": amt_unverified, "mat_tier": mat.get("tier"),
                     "pct_mcap": mat.get("pct_mcap"), "pct_rev": mat.get("pct_rev"),
                     "r1": t["r1"], "r5": t["r5"], "atr_pct": t["atr_pct"]},
                    lot_size=lot_size,
                )
                if pk:
                    by_group_cands["catalyst"].append(pk)
            else:
                cat_diag["watch_candidates"] += 1
                catalyst_watch.append({
                    "sym": s, "name": name, "direction": direction, "score": round(sc, 1),
                    "amt_cr": amt, "amt_unverified": amt_unverified,
                    "pct_mcap": mat.get("pct_mcap"), "pct_rev": mat.get("pct_rev"),
                    "catalyst": cat_txt, "filed_at": w.isoformat(),
                })

        # -------- Engine D: Top Gainers/Losers Continuation + Existing Momentum Sub-Engines --------
        ss = sec_stats.get(ind)
        r1 = t.get("r1") or 0
        r5 = t.get("r5") or 0
        ap = t.get("atr_pct") or 0.02
        v1 = t.get("vol_1d") or 0
        clv_v = t.get("clv") or 0.5
        dr = t.get("deliv_ratio")
        atr_ext = abs(r1) / ap if ap > 0 else 0

        if s in top_gainers or s in top_losers:
            is_g = s in top_gainers
            if abs(r1) >= 0.05 or abs(r5) >= 0.12 or atr_ext >= 3.0:
                mtag = "avoid_extended"
            elif is_g and clv_v >= 0.65 and 1.0 <= atr_ext <= 2.5 and v1 >= 1.3 and (doi is None or doi >= 0.02) and (dr is None or dr >= 1.05):
                mtag = "continuation"
            elif (not is_g) and clv_v <= 0.35 and 1.0 <= atr_ext <= 2.5 and v1 >= 1.3 and (doi is None or doi >= 0.02):
                mtag = "continuation"
            else:
                mtag = "reversal_watch"
            top_movers_board.append({
                "sym": s, "side": "gainer" if is_g else "loser", "r1": r1, "r5": r5,
                "clv": clv_v, "doi": doi, "deliv_ratio": dr, "atr_ext": round(atr_ext, 2), "tag": mtag,
            })
            if mtag == "continuation" and (pol.get("daily_momentum", {}).get("enabled", False)):
                direction = "LONG" if is_g else "SHORT"
                sec_ok = (not ss) or (ss["ex5"] >= 0 if is_g else ss["ex5"] <= 0)
                if sec_ok:
                    sc = 56.0 + min(18.0, atr_ext * 6.0) + min(12.0, (v1 - 1.0) * 4.0) + (8.0 if (doi or 0) >= 0.04 else 0.0)
                    if sc >= pol.get("daily_momentum", {}).get("score_threshold", 60.0):
                        cat = f"Top {'gainer' if is_g else 'loser'} continuation ({A.pct(r1, 1)}, {atr_ext:.1f}x ATR, CLV {clv_v:.2f})"
                        inv_txt = "Closes below stop" if direction == "LONG" else "Closes above stop"
                        pk = _mk_pick(
                            s, name, ind, direction, "daily_momentum", sc, cat, t,
                            HORIZON["daily_momentum"], inv_txt,
                            "Open/VWAP aligned with >=1.1x vol pace or OI confirm",
                            {"tag": "continuation", "r1": r1, "r5": r5, "atr_ext": atr_ext, "clv": clv_v, "doi": doi, "deliv_ratio": dr},
                            lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)

        # Sub-engine: results_pead
        if pol.get("results_pead", {}).get("enabled", False) and fils and qf:
            filed_dt = dt.datetime.fromisoformat(fils[0]["when"])
            age_h = (as_of_dt - filed_dt).total_seconds() / 3600.0
            if 0 <= age_h <= 72 and filed_dt <= dt.datetime.combine(as_of_dt.date(), dt.time(15, 30)):
                pmed = ind_med.get(ind, global_med)
                pat_yoy = qf.get("pat_yoy")
                pat_surp = (pat_yoy - pmed["pat_med"]) if (pat_yoy is not None and pmed.get("pat_med") is not None) else None
                ex1 = t.get("excess_1d")
                mbps = qf.get("margin_yoy_bps") or 0
                accel = qf.get("pat_accel") or 0
                if ex1 is not None and v1 >= 1.4:
                    long_ok = (
                        not qf.get("exceptional_flag")
                        and ((pat_surp is not None and pat_surp > 0.05) or (pat_yoy is not None and pat_yoy > 0.15))
                        and mbps >= -100 and 0.015 <= ex1 <= 0.08 and clv_v >= 0.55
                    )
                    short_ok = (
                        ((pat_surp is not None and pat_surp < -0.10) or (pat_yoy is not None and pat_yoy < -0.15) or qf.get("loss"))
                        and -0.08 <= ex1 <= -0.02 and clv_v <= 0.45
                    )
                    if long_ok or short_ok:
                        direction = "LONG" if long_ok else "SHORT"
                        sc = 54.0 + min(20.0, abs(pat_surp or pat_yoy or 0) * 30.0) + min(12.0, v1 * 3.0)
                        if (direction == "LONG" and accel > 0.05) or (direction == "SHORT" and accel < -0.05):
                            sc += 6.0
                        if sc >= pol.get("results_pead", {}).get("score_threshold", 60.0):
                            cat = f"{A.quarter_label(qf['qe'])} PEAD: PAT {A.pct(pat_yoy)} YoY (peers {A.pct(pmed.get('pat_med'))}), Day-1 {A.pct(ex1, 1)} vs Nifty"
                            inv_txt = "Closes below stop" if direction == "LONG" else "Closes above stop"
                            pk = _mk_pick(
                                s, name, ind, direction, "results_pead", sc, cat, t,
                                HORIZON["results_pead"], inv_txt,
                                "Follow-through with open/VWAP & >=1.1x vol pace at 09:30",
                                {"qe": qf["qe"], "pat_yoy": pat_yoy, "pat_surp": pat_surp, "excess_1d": ex1, "vol_1d": v1},
                                lot_size=lot_size,
                            )
                            if pk:
                                by_group_cands["daily_momentum"].append(pk)

        # Sub-engine: oi_quadrant
        if pol.get("oi_quadrant", {}).get("enabled", False) and doi is not None:
            ex1 = t.get("excess_1d") if t.get("excess_1d") is not None else r1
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
                sc = 52.0 + min(22.0, abs(doi) * 120.0) + min(14.0, abs(ex1) * 300.0) + min(10.0, (v1 - 1.0) * 4.0)
                if sc >= pol.get("oi_quadrant", {}).get("score_threshold", 60.0):
                    cat = f"OI {quad.replace('_', ' ')}: {A.pct(r1, 1)} ({A.pct(ex1, 1)} vs Nifty), OI {A.pct(doi)}, {v1:.1f}x vol"
                    inv_txt = "OI reverses or close < stop" if direction == "LONG" else "OI reverses or close > stop"
                    pk = _mk_pick(
                        s, name, ind, direction, "oi_quadrant", sc, cat, t,
                        HORIZON["oi_quadrant"], inv_txt,
                        "Open/VWAP aligned & >=1.1x vol pace or live OI confirm",
                        {"quadrant": quad, "doi": doi, "excess_1d": ex1, "vol_1d": v1},
                        lot_size=lot_size,
                    )
                    if pk:
                        by_group_cands["daily_momentum"].append(pk)

        # Sub-engine: sector_laggard
        if pol.get("sector_laggard", {}).get("enabled", False) and ss:
            ex5 = t.get("excess_5d")
            s50, s20 = t.get("sma50"), t.get("sma20")
            if ex5 is not None and s50 and s20:
                lag5 = ex5 - ss["ex5"]
                if ss["ex5"] >= 0.015 and ss["ex21"] >= 0.02 and lag5 <= -0.015 and t["close"] > s50 and r1 > 0 and v1 >= 1.2 and clv_v >= 0.55:
                    sc = 50.0 + min(20.0, ss["ex5"] * 400.0) + min(15.0, abs(lag5) * 300.0) + min(10.0, v1 * 3.0)
                    if sc >= pol.get("sector_laggard", {}).get("score_threshold", 60.0):
                        cat = f"{ind} strong ({A.pct(ss['ex5'], 1)} 5d vs Nifty), laggard catching up ({v1:.1f}x vol)"
                        pk = _mk_pick(
                            s, name, ind, "LONG", "sector_laggard", sc, cat, t,
                            HORIZON["sector_laggard"], "Close < stop",
                            "Stock > open & VWAP with >=1.1x vol pace",
                            {"sec_ex5": ss["ex5"], "lag5": lag5, "vol_1d": v1}, lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)
                elif ss["ex5"] <= -0.015 and ss["ex21"] <= -0.02 and lag5 >= 0.015 and t["close"] < s20 and r1 < 0 and v1 >= 1.2 and clv_v <= 0.45:
                    sc = 50.0 + min(20.0, abs(ss["ex5"]) * 400.0) + min(15.0, lag5 * 300.0) + min(10.0, v1 * 3.0)
                    if sc >= pol.get("sector_laggard", {}).get("score_threshold", 60.0):
                        cat = f"{ind} weak ({A.pct(ss['ex5'], 1)} 5d vs Nifty), laggard breaking down ({v1:.1f}x vol)"
                        pk = _mk_pick(
                            s, name, ind, "SHORT", "sector_laggard", sc, cat, t,
                            HORIZON["sector_laggard"], "Close > stop",
                            "Stock < open & VWAP with >=1.1x vol pace",
                            {"sec_ex5": ss["ex5"], "lag5": lag5, "vol_1d": v1}, lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)

        # Sub-engine: pullback_breakout
        if pol.get("pullback_breakout", {}).get("enabled", False):
            ex21 = t.get("excess_21d")
            s20, s50 = t.get("sma20"), t.get("sma50")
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
                        pk = _mk_pick(
                            s, name, ind, "LONG", "pullback_breakout", sc,
                            f"Near-52w breakout (+{atr_move:.1f}x ATR, {v1:.1f}x vol, CLV {clv_v:.2f})", t,
                            HORIZON["pullback_breakout"], "Closes below stop",
                            "Holds open/VWAP with >=1.1x vol pace", {"setup": "breakout", "atr_move": atr_move}, lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)
                elif (
                    ex21 >= 0.03 and t["close"] > s50
                    and -0.035 <= (t.get("dist_sma20") or 0) <= 0.015
                    and r5 <= -0.035 and (doi is None or doi < 0.04)
                    and (clv_v >= 0.55 or (dr is not None and dr >= 1.15))
                ):
                    sc = 52.0 + min(18.0, abs(r5) * 200.0) + min(12.0, ex21 * 150.0) + (8.0 if clv_v >= 0.65 else 0.0)
                    if sc >= pol.get("pullback_breakout", {}).get("score_threshold", 60.0):
                        pk = _mk_pick(
                            s, name, ind, "LONG", "pullback_breakout", sc,
                            f"Uptrend pullback ({A.pct(r5, 1)} 5d vs +{A.pct(ex21, 1)} 21d RS)", t,
                            HORIZON["pullback_breakout"], "Closes below stop",
                            "Holds open/VWAP with >=1.1x vol pace", {"setup": "pullback", "r5": r5}, lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)
                elif (
                    ex21 <= -0.03 and t["close"] < s20 < s50
                    and atr_move <= -1.0 and v1 >= 1.8 and clv_v <= 0.30 and r5 >= -0.08
                ):
                    sc = 54.0 + min(18.0, abs(atr_move) * 8.0) + min(14.0, (v1 - 1.0) * 5.0)
                    if sc >= pol.get("pullback_breakout", {}).get("score_threshold", 60.0):
                        pk = _mk_pick(
                            s, name, ind, "SHORT", "pullback_breakout", sc,
                            f"Downtrend breakdown ({atr_move:.1f}x ATR, {v1:.1f}x vol, CLV {clv_v:.2f})", t,
                            HORIZON["pullback_breakout"], "Closes above stop",
                            "Stays below open/VWAP with >=1.1x vol pace", {"setup": "breakdown", "atr_move": atr_move}, lot_size=lot_size,
                        )
                        if pk:
                            by_group_cands["daily_momentum"].append(pk)

    by_group = {
        grp: _pick_top_per_group(cands, max_n=MAX_PICKS, max_sec=MAX_PER_SECTOR)
        for grp, cands in by_group_cands.items()
    }
    all_cands = sorted(
        [c for cands in by_group_cands.values() for c in cands],
        key=lambda x: (-x["score"], x["sym"]),
    )
    # Combined picks for trade engines (excluding bias_only pre_results unless enabled)
    trade_pool = [
        c for grp in ("catalyst", "brokerage", "daily_momentum", "pre_results")
        for c in by_group[grp]
        if not c.get("bias_only")
    ]
    picks = _pick_top_per_group(trade_pool, max_n=MAX_PICKS, max_sec=MAX_PER_SECTOR)

    avoid_seen = {}
    for a in avoid:
        if a["sym"] not in avoid_seen:
            avoid_seen[a["sym"]] = a

    return {
        "by_group": by_group,
        "picks": picks,
        "all_candidates": all_cands,
        "catalyst_watch": sorted(catalyst_watch, key=lambda w: -w["score"])[:10],
        "catalyst_diag": cat_diag,
        "top_movers_board": sorted(top_movers_board, key=lambda m: -abs(m["r1"])),
        "avoid": sorted(avoid_seen.values(), key=lambda a: a["sym"])[:25],
        "disagreements": disagreements,
        "abstain": all(len(v) == 0 for v in by_group.values()),
    }


def _last_qtr_end(d: dt.date):
    for m in (12, 9, 6, 3):
        cand = dt.date(d.year, m, 31 if m in (12, 3) else 30)
        if cand < d:
            return cand
    return dt.date(d.year - 1, 12, 31)
