"""v3 Two-stage confirmation, freshness gate, baseline-aware permanent tracker (per engine + per slot), sizing, and scorecard."""
import datetime as dt
import json
import os
import statistics as st
import time
from pathlib import Path

import analysis as A
import engines as E
from nse import parse_date

TRACK = Path(__file__).resolve().parent.parent / "data" / "track.json"
TRACK_META = Path(__file__).resolve().parent.parent / "data" / "track_meta.json"
EVENING_FILE = Path(__file__).resolve().parent.parent / "data" / "evening_picks.json"
SLOT_STATE_FILE = Path(__file__).resolve().parent.parent / "data" / "slot_state.json"
STALE_MAX_SEC = 30 * 60
MARGIN_PCT = 0.22

HORIZON = dict(E.HORIZON)


def risk_budget_rs():
    return float(os.getenv("RISK_PER_TRADE_RS") or os.getenv("RISK_PER_TRADE_INR") or "10000")


def get_tracking_start_date(default_date_iso=None, persist_if_missing=False):
    env_d = (os.getenv("TRACKING_START_DATE") or "").strip()
    if env_d:
        return env_d
    if TRACK_META.exists():
        try:
            meta = json.loads(TRACK_META.read_text())
            if meta.get("start_date"):
                return meta["start_date"]
        except Exception:
            pass
    d = default_date_iso or dt.date.today().isoformat()
    if persist_if_missing:
        A.atomic_write(TRACK_META, json.dumps({"start_date": d}, indent=2))
    return d


def compute_sizing(lot_size, entry, stop, risk_budget=None, half_risk=False):
    """Compute F&O lot value, approx margin, 1-lot risk at stop, and suggested lots (over-budget -> ENTER-WATCH)."""
    base_budget = float(risk_budget if risk_budget is not None else risk_budget_rs())
    budget = base_budget * (0.5 if half_risk else 1.0)
    if not lot_size or lot_size <= 0 or not entry or not stop:
        return {
            "lot_size": lot_size or 0,
            "lot_value": None,
            "approx_margin": None,
            "risk_per_lot": None,
            "risk_budget": round(budget),
            "suggested_lots": None,
            "exceeds_budget": False,
        }
    lot_val = lot_size * entry
    risk_lot = lot_size * abs(entry - stop)
    lots = int(budget // risk_lot) if (risk_lot > 0 and risk_lot <= budget) else 0
    return {
        "lot_size": int(lot_size),
        "lot_value": round(lot_val),
        "approx_margin": round(lot_val * MARGIN_PCT),
        "risk_per_lot": round(risk_lot),
        "risk_budget": round(budget),
        "suggested_lots": lots,
        "exceeds_budget": bool(risk_lot > budget),
    }


def check_freshness(
    now_dt: dt.datetime,
    live_quotes=None,
    live_oi=None,
    prev_bhav=None,
    ann_age_sec=None,
    require_live=False,
    quote_errors=None,
):
    reasons = []
    in_mkt = dt.time(9, 15) <= now_dt.time() <= dt.time(15, 30) and now_dt.weekday() < 5
    if prev_bhav is not None and len(prev_bhav) == 0:
        reasons.append("prior-session F&O bhavcopy missing")
    if ann_age_sec is not None and in_mkt and ann_age_sec > STALE_MAX_SEC:
        reasons.append(f"announcements cache stale ({int(ann_age_sec // 60)}m > 30m)")

    if require_live:
        now_epoch = time.time()
        if not live_quotes:
            if quote_errors:
                reasons.append("live quotes unavailable (" + "; ".join(quote_errors) + ")")
            else:
                reasons.append("live quotes unavailable")
        else:
            ages = []
            for q in live_quotes.values():
                if not q:
                    continue
                if q.get("fetched_at"):
                    ages.append(now_epoch - q["fetched_at"])
                qt = parse_date(q.get("time"))
                if qt:
                    ages.append(abs((now_dt - qt).total_seconds()))
            if not ages:
                reasons.append("quote timestamps missing")
            elif max(ages) > STALE_MAX_SEC:
                reasons.append(f"quotes stale ({int(max(ages) // 60)}m > 30m)")
        if live_oi is not None and isinstance(live_oi, dict) and live_oi.get("time"):
            ot = parse_date(live_oi.get("time"))
            if ot and abs((now_dt - ot).total_seconds()) > STALE_MAX_SEC:
                reasons.append(f"live OI stale ({int(abs((now_dt - ot).total_seconds()) // 60)}m > 30m)")

    return {"stale": bool(reasons), "reasons": reasons}


def _is_fresh_catalyst_under_60m(pick, now_dt: dt.datetime):
    feats = pick.get("features") or {}
    ts_iso = feats.get("filed_at") or feats.get("published_dt")
    if not ts_iso:
        return False
    try:
        t0 = dt.datetime.fromisoformat(ts_iso)
        return 0 <= (now_dt - t0).total_seconds() <= 3600
    except Exception:
        return False


def confirm_picks(
    job, evening_picks, live_quotes, live_oi_map, prev_bhav, now_dt: dt.datetime,
    ann_age_sec=None, quote_errors=None,
):
    """Evaluate picks at confirmation/scan time using shared `E.confirm_signal_rule`.
    Applies:
    - Respects 08:45 overnight decisions: CANCEL -> DROP, DOWNGRADE-TO-WATCH -> WAIT (only KEEP/unflagged confirm)
    - WATCH-BIAS restriction on OOS-negative pre-results picks
    - Already moved >=4% downgrade to WAIT (unless fresh catalyst <60m old)
    - Over-budget 1-lot SL -> ENTER-WATCH
    """
    active_for_live = [p for p in evening_picks if p.get("overnight_status") not in ("CANCEL", "DOWNGRADE-TO-WATCH")]
    fresh = check_freshness(
        now_dt,
        live_quotes={p["sym"]: live_quotes.get(p["sym"]) for p in active_for_live if live_quotes.get(p["sym"])},
        live_oi=live_oi_map,
        prev_bhav=prev_bhav,
        ann_age_sec=ann_age_sec,
        require_live=bool(active_for_live),
        quote_errors=quote_errors,
    )
    elapsed_min = max(15.0, (now_dt - dt.datetime.combine(now_dt.date(), dt.time(9, 15))).total_seconds() / 60.0)
    expected_vol_frac = min(1.0, max(0.03, elapsed_min / 375.0))
    oi_data = (live_oi_map or {}).get("data", {}) if isinstance(live_oi_map, dict) else {}

    out = []
    for p in evening_picks:
        s = p["sym"]
        row = dict(p)
        lot_size = p.get("lot_size") or ((prev_bhav or {}).get(s) or {}).get("lot") or 0
        ov_status = p.get("overnight_status")
        if ov_status == "CANCEL":
            row.update(
                action="DROP", stale=False, lot_size=lot_size,
                entry_date=now_dt.date().isoformat(), entry_time=now_dt.strftime("%H:%M"),
                confirm_reason=f"Overnight CANCEL (08:45): {p.get('overnight_reason') or 'cancelled overnight'}",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue
        if ov_status == "DOWNGRADE-TO-WATCH":
            row.update(
                action="WAIT", stale=False, lot_size=lot_size,
                entry_date=now_dt.date().isoformat(), entry_time=now_dt.strftime("%H:%M"),
                confirm_reason=f"Overnight DOWNGRADE-TO-WATCH (08:45): {p.get('overnight_reason') or 'downgraded overnight'}",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue
        if fresh["stale"]:
            row.update(
                action="WAIT", stale=True,
                entry_date=now_dt.date().isoformat(), entry_time=now_dt.strftime("%H:%M"),
                confirm_reason="STALE: " + "; ".join(fresh["reasons"]) + " (no ENTER emitted)",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue

        q = (live_quotes or {}).get(s)
        if not q or not q.get("last") or not q.get("open") or not q.get("prev"):
            row.update(
                action="WAIT", stale=True,
                entry_date=now_dt.date().isoformat(), entry_time=now_dt.strftime("%H:%M"),
                confirm_reason="STALE: live quote fields incomplete (no ENTER emitted)",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue

        last, opn, prev, vwap = q["last"], q["open"], q["prev"], q.get("vwap")
        bars = job.stocks.get(s, {}).get("bars") or []
        avg20_vol = (sum(b.get("v") or 0 for b in bars[-20:]) / min(20, len(bars))) if bars else 0
        vol_pace = (q["vol"] / (avg20_vol * expected_vol_frac)) if (q.get("vol") is not None and avg20_vol > 0) else None
        live_doi = (oi_data.get(s) or {}).get("doi")

        action, reason, st_dict = E.confirm_signal_rule(
            p["direction"], prev, opn, last, vwap=vwap, vol_pace=vol_pace, live_doi=live_doi
        )

        # Fresh catalyst <60m exempt from >=4% already-moved downgrade if direction aligned
        chg = st_dict.get("chg") or 0.0
        moved_4pct = (p["direction"] == "LONG" and chg >= 0.04) or (p["direction"] == "SHORT" and chg <= -0.04)
        if moved_4pct and action == "WAIT" and _is_fresh_catalyst_under_60m(p, now_dt):
            if (vol_pace or 0) >= 1.1 or (live_doi is not None and abs(live_doi) >= 0.03):
                action = "ENTER"
                reason = f"Fresh catalyst (<60m) confirmed at {A.inr(last, 2)} ({A.pct(chg, 1)})"

        atr_val = (A.tech(bars) or {}).get("atr") or max(0.01 * last, abs(p["entry"] - p["stop"]) / 1.5)
        lv = A.trade_levels(p["direction"], last, atr_val, engine=p["engine"], horizon=p.get("horizon") or 3)
        sizing = compute_sizing(lot_size, last, lv["stop"] if lv else p.get("stop"), half_risk=bool(p.get("half_risk_budget")))

        if p.get("bias_only") and action == "ENTER":
            action = "WATCH-BIAS"
            reason = f"WATCH-BIAS only (OOS <= 0): {reason}"
        elif action == "ENTER" and sizing.get("exceeds_budget"):
            action = "ENTER-WATCH"
            reason = f"{reason} [over-budget: 1-lot SL Rs.{A.inr(sizing['risk_per_lot'])} > Rs.{A.inr(sizing['risk_budget'])}]"

        row.update(
            **(lv or {}),
            **sizing,
            action=action,
            stale=False,
            entry_time=now_dt.strftime("%H:%M"),
            entry_date=now_dt.date().isoformat(),
            gap=st_dict.get("gap"),
            live_chg=chg,
            vwap=vwap,
            vol_pace=vol_pace,
            live_oi_doi=live_doi,
            source_quote=q.get("source"),
            confirm_reason=reason,
            confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
        )
        out.append(row)
    return out, fresh


def _intraday_after_entry(job, sym, entry_date, entry_time):
    u = getattr(getattr(job, "n", None), "upstox", None)
    if not u:
        return []
    try:
        if entry_date == job.today.isoformat():
            bars = u.intraday_candles(sym, interval="1minute")
        else:
            d0 = dt.date.fromisoformat(entry_date)
            bars = u.hist_30m(sym, d0, d0)
        return [b for b in bars if b.get("d") == entry_date and b.get("hm", "") > entry_time]
    except Exception:
        return []


def _summarize_group(rows):
    closed = [r for r in rows if r.get("closed") and r.get("net_ret") is not None]
    n = len(closed)
    if n == 0:
        return {
            "n": 0, "open": sum(1 for r in rows if not r.get("closed")),
            "win_rate": None, "avg_net": None, "median_net": None,
            "excess_vs_nifty": None, "max_dd": None,
        }
    nets = [r["net_ret"] for r in closed]
    exs = [r["excess_vs_nifty"] for r in closed if r.get("excess_vs_nifty") is not None]
    eq, peak, max_dd = 1.0, 1.0, 0.0
    for r in sorted(closed, key=lambda x: x["closed"]):
        eq *= (1.0 + 0.20 * r["net_ret"])
        peak = max(peak, eq)
        max_dd = min(max_dd, eq / peak - 1.0)
    return {
        "n": n,
        "open": sum(1 for r in rows if not r.get("closed")),
        "win_rate": sum(x > 0 for x in nets) / n,
        "avg_net": sum(nets) / n,
        "median_net": st.median(nets),
        "excess_vs_nifty": (sum(exs) / len(exs)) if exs else None,
        "max_dd": max_dd,
    }


def evaluate_overnight_picks(
    epicks,
    recent_anns_by_sym,
    global_ctx,
    now_dt: dt.datetime,
    mcap_rev_map=None,
    llm_extractions=None,
    upcoming_bm=None,
):
    """Evaluate prior 20:30 evening picks at 08:45 overnight update.
    Returns list of updated pick dicts with `overnight_status` in
    ('KEEP', 'DOWNGRADE-TO-WATCH', 'CANCEL'), `overnight_reason`, and `overnight_ann_flags`.
    """
    sp_chg = ((global_ctx or {}).get("sp500") or {}).get("chg")
    ndq_chg = ((global_ctx or {}).get("nasdaq") or {}).get("chg")
    crude_chg = ((global_ctx or {}).get("crude") or {}).get("chg")
    usdinr_chg = ((global_ctx or {}).get("usdinr") or {}).get("chg")
    gift_chg = ((global_ctx or {}).get("gift_nifty") or {}).get("chg")
    us_vals = [x for x in (sp_chg, ndq_chg) if x is not None]

    out = []
    for p in epicks:
        row = dict(p)
        sym = p["sym"]
        direction = p.get("direction") or "LONG"
        ind = (p.get("industry") or "").lower()
        mcap_cr, ann_rev_cr = (mcap_rev_map or {}).get(sym, (None, None))
        anns = (recent_anns_by_sym or {}).get(sym) or []

        status = "KEEP"
        reasons = []
        ann_flags = []

        # 1. Overnight announcements (post 20:30 -> now)
        for a in anns:
            desc = (a.get("desc") or "").strip()
            if A.is_routine(desc):
                continue
            raw_txt = (a.get("attchmntText") or "") + " " + (a.get("pdf_text") or "")
            rl = (desc + " " + raw_txt).lower()
            is_cr = A.is_credit_rating_filing(desc, raw_txt)
            is_bad_cr = is_cr and any(
                k in rl for k in ("downgrad", "outlook revised to negative", "rating watch negative", "default")
            )
            if is_cr and not is_bad_cr:
                continue

            ext = (llm_extractions or {}).get(f"{sym}|{a.get('an_dt')}") or {}
            sent, strength, kw = A.classify(desc, a.get("attchmntText"), a.get("pdf_text", ""))
            if is_bad_cr and sent != "neg":
                sent, strength, kw = "neg", max(strength, 3), "rating_downgrade"

            if ext.get("amount_kind") == "rated_debt" or is_cr:
                amt = None
            elif ext and ext.get("amount_cr") is not None:
                amt = ext.get("amount_cr")
            else:
                amt = A.amount_cr(raw_txt)

            is_prop = bool(ext.get("is_proposed")) or A.is_proposed_notice(desc, raw_txt)
            eff_amt = (amt * 0.25) if (amt and is_prop) else amt
            mat = A.materiality(eff_amt, mcap_cr, ann_rev_cr)
            guidance_cut = ext.get("guidance") == "cut"
            guidance_raised = ext.get("guidance") == "raised"
            if guidance_cut:
                sent = "neg"
            elif guidance_raised and sent == "neutral":
                sent = "pos"

            amt_str = ""
            if amt:
                amt_str = f" Rs.{A.inr(amt, 0)}cr"
                if mat.get("pct_mcap") is not None:
                    amt_str += f" ({A.pct(mat['pct_mcap'], 1)} mcap)"

            tag = "neg" if sent == "neg" else "pos" if sent == "pos" else "neutral"
            ann_flags.append(f"{tag}: {desc[:55]}{amt_str}")

            adverse = (direction == "LONG" and sent == "neg") or (direction == "SHORT" and sent == "pos")
            if adverse:
                severe = (
                    mat.get("tier") in ("medium", "high")
                    or kw in A.GOVERNANCE
                    or strength >= 3
                    or is_bad_cr
                    or (direction == "LONG" and guidance_cut)
                    or (direction == "SHORT" and guidance_raised)
                )
                if severe:
                    status = "CANCEL"
                    reasons.append(f"Adverse overnight filing: {desc[:55]}{amt_str}")
                elif status != "CANCEL":
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append(f"Minor adverse overnight filing: {desc[:55]}{amt_str}")
            elif sent != "neutral":
                reasons.append(f"Supportive overnight filing: {desc[:50]}{amt_str}")

        # 2. Global overnight shock / sector headwind
        if status != "CANCEL":
            if direction == "LONG":
                if (us_vals and min(us_vals) <= -0.02) or (gift_chg is not None and gift_chg <= -0.015):
                    status = "CANCEL"
                    reasons.append(f"Overnight global risk-off ({(global_ctx or {}).get('summary_line', 'US/GIFT down')})")
                elif (us_vals and min(us_vals) <= -0.01) or (gift_chg is not None and gift_chg <= -0.008):
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append("Overnight global headwind (US/GIFT weak)")
                elif "technology" in ind or "it " in ind or "software" in ind:
                    if ndq_chg is not None and ndq_chg <= -0.025:
                        status = "CANCEL"
                        reasons.append(f"Nasdaq selloff {A.pct(ndq_chg, 1)} vs IT LONG")
                    elif ndq_chg is not None and ndq_chg <= -0.012:
                        status = "DOWNGRADE-TO-WATCH"
                        reasons.append(f"Nasdaq headwind {A.pct(ndq_chg, 1)} vs IT LONG")
                elif any(k in ind for k in ("oil", "petro", "paint", "aviation", "chemical", "tyre")) and crude_chg is not None and crude_chg >= 0.04:
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append(f"Brent spike {A.pct(crude_chg, 1)} headwind")
                elif any(k in ind for k in ("financial", "bank")) and usdinr_chg is not None and usdinr_chg >= 0.008:
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append(f"USDINR jump {A.pct(usdinr_chg, 1)} headwind")
            else:  # SHORT
                if (us_vals and max(us_vals) >= 0.02) or (gift_chg is not None and gift_chg >= 0.015):
                    status = "CANCEL"
                    reasons.append(f"Overnight global risk-on rally vs SHORT ({(global_ctx or {}).get('summary_line', 'US/GIFT up')})")
                elif (us_vals and max(us_vals) >= 0.01) or (gift_chg is not None and gift_chg >= 0.008):
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append("Overnight global tailwind against SHORT")
                elif ("technology" in ind or "it " in ind or "software" in ind) and ndq_chg is not None and ndq_chg >= 0.015:
                    status = "DOWNGRADE-TO-WATCH"
                    reasons.append(f"Nasdaq rally {A.pct(ndq_chg, 1)} against IT SHORT")

        # 3. Gap risk check (results today on EXIT-BEFORE-RESULTS or GIFT gap > stop)
        if status == "KEEP":
            bm_d = (upcoming_bm or {}).get(sym)
            if p.get("gap_risk_flag") == "EXIT-BEFORE-RESULTS" and bm_d == now_dt.date():
                status = "DOWNGRADE-TO-WATCH"
                reasons.append("Results today — gap-risk vs stop")
        if gift_chg is not None and p.get("entry") and p.get("stop"):
            stop_pct = abs(p["entry"] - p["stop"]) / p["entry"]
            gap_against = (-gift_chg) if direction == "LONG" else gift_chg
            if stop_pct > 0 and gap_against >= stop_pct:
                status = "CANCEL"
                reasons.append(f"GIFT Nifty implied gap ({A.pct(gift_chg, 1)}) exceeds stop ({A.pct(stop_pct, 1)})")

        if not reasons:
            reasons.append("No adverse overnight filing; global context neutral")

        row["overnight_status"] = status
        row["overnight_reason"] = "; ".join(reasons)
        row["overnight_ann_flags"] = ann_flags
        row["overnight_updated_at"] = now_dt.strftime("%Y-%m-%d %H:%M")
        row["action"] = status
        row["entry_date"] = now_dt.date().isoformat()
        row["entry_time"] = now_dt.strftime("%H:%M")
        row["confirm_time"] = now_dt.strftime("%Y-%m-%d %H:%M")
        row["confirm_reason"] = row["overnight_reason"]
        out.append(row)
    return out


def _slot_group_of(pick, default_slot):
    if default_slot == "overnight":
        return "overnight"
    eng = pick.get("engine") or ""
    if eng == "pre_results_anticipation":
        return "pre_results"
    if eng == "brokerage_action":
        return "brokerage"
    if default_slot in ("confirm", "evening"):
        return "evening_confirm"
    if default_slot == "intraday":
        return "intraday"
    return default_slot


def track(job, picks_to_log, live_quotes=None, nifty_bars=None, slot_name="evening_confirm", tracking_start_date=None):
    """Permanently log signals by engine & slot_group.
    - Dedupe by (sym, direction, engine, entry_date, slot_group); manual intraday refreshes update status without duplicating.
    - Cumulative stats filter strictly to `entry_date >= TRACKING_START_DATE`.
    """
    try:
        log = json.loads(TRACK.read_text())
    except Exception:
        log = []

    start_date = tracking_start_date or get_tracking_start_date()
    cost_bps = float(os.getenv("FUTURES_COST_BPS", "15"))
    cost_rt = cost_bps / 10000.0
    today = job.today.isoformat()

    by_key = {}
    for r in log:
        k = (
            r["sym"],
            r.get("direction") or "LONG",
            r.get("engine") or r.get("kind") or "unknown",
            r.get("entry_date") or (r.get("first_seen") or "")[:10],
            r.get("slot_group") or "evening_confirm",
        )
        by_key[k] = r

    for s in picks_to_log:
        eng = s.get("engine") or s.get("kind") or "unknown"
        edate = s.get("entry_date") or today
        entry_px = s.get("entry")
        if not entry_px:
            continue
        direction = s.get("direction") or ("LONG" if "BUY" in (s.get("signal") or "") else "SHORT")
        sg = s.get("slot_group") or _slot_group_of(s, slot_name)
        key = (s["sym"], direction, eng, edate, sg)
        action = s.get("action") or "ENTER"
        if key in by_key:
            existing = by_key[key]
            if not existing.get("closed"):
                if existing.get("action") == "PENDING" or sg == "intraday":
                    existing.update(
                        action=action,
                        confirm_reason=s.get("confirm_reason") or existing.get("confirm_reason", ""),
                    )
                    if existing.get("action") == "PENDING":
                        existing.update(entry=entry_px, stop=s.get("stop"), target=s.get("target"))
            continue

        row = {
            "sym": s["sym"],
            "name": s.get("name", s["sym"]),
            "direction": direction,
            "engine": eng,
            "slot_group": sg,
            "action": action,
            "entry_date": edate,
            "entry_time": s.get("entry_time") or job.now.strftime("%H:%M"),
            "first_seen": s.get("confirm_time") or job.now.strftime("%Y-%m-%d %H:%M"),
            "entry": entry_px,
            "target": s.get("target"),
            "stop": s.get("stop"),
            "lot_size": s.get("lot_size") or 0,
            "horizon": s.get("horizon") or HORIZON.get(eng, 3),
            "cost_bps": cost_bps,
            "catalyst": s.get("catalyst") or s.get("why") or "",
            "confirm_reason": s.get("confirm_reason") or "",
        }
        log.append(row)
        by_key[key] = row

    nifty_map = {b["d"]: b for b in (nifty_bars or [])}
    live_nifty = None
    try:
        live_nifty = job.n.live_nifty()
    except Exception:
        live_nifty = None

    for r in log:
        if r.get("closed"):
            continue
        sym = r["sym"]
        edate = r.get("entry_date") or (r.get("first_seen") or "")[:10]
        etime = r.get("entry_time") or (r.get("first_seen") or "09:30")[11:16]
        is_long = (r.get("direction") or "LONG") == "LONG"
        horizon = r.get("horizon") or HORIZON.get(r.get("engine") or r.get("kind"), 3)

        bars = list(job.stocks.get(sym, {}).get("bars") or [])
        q = (live_quotes or {}).get(sym)
        if q is None:
            try:
                q = job.n.live_quote(sym, ttl=120)
            except Exception:
                q = None
        if q and q.get("last") and (q.get("time") or "").startswith(job.now.strftime("%d-%b-%Y")) and (not bars or bars[-1]["d"] < today):
            bars.append({"d": today, "o": q.get("open"), "h": q.get("high") or q["last"], "l": q.get("low") or q["last"], "c": q["last"], "live": True})

        exit_px, exit_d, status, exit_reason, used = None, None, None, None, 0
        d0_bars = [b for b in bars if b["d"] == edate]
        if d0_bars:
            used = 1
            for ib in _intraday_after_entry(job, sym, edate, etime):
                hit_stop = r.get("stop") and (ib["l"] <= r["stop"] if is_long else ib["h"] >= r["stop"])
                hit_tgt = r.get("target") and (ib["h"] >= r["target"] if is_long else ib["l"] <= r["target"])
                if hit_stop:
                    exit_px, exit_d, exit_reason, status = r["stop"], edate, "stop", "stopped (intraday)"
                    break
                if hit_tgt:
                    exit_px, exit_d, exit_reason, status = r["target"], edate, "target", "target hit (intraday)"
                    break

        if not status:
            after = [b for b in bars if b["d"] > edate]
            for k, b in enumerate(after):
                used = (1 if d0_bars else 0) + k + 1
                o = b.get("o")
                hit_stop = r.get("stop") and (b["l"] <= r["stop"] if is_long else b["h"] >= r["stop"])
                hit_tgt = r.get("target") and (b["h"] >= r["target"] if is_long else b["l"] <= r["target"])
                if hit_stop:
                    gap_through = o and (o <= r["stop"] if is_long else o >= r["stop"])
                    exit_px = o if gap_through else r["stop"]
                    exit_d, exit_reason, status = b["d"], "stop", "stopped (gapped through)" if gap_through else "stopped"
                    break
                if hit_tgt:
                    gap_through = o and (o >= r["target"] if is_long else o <= r["target"])
                    exit_px = o if gap_through else r["target"]
                    exit_d, exit_reason, status = b["d"], "target", "target hit (gapped through)" if gap_through else "target hit"
                    break
                if used >= horizon and not b.get("live"):
                    exit_px, exit_d, exit_reason, status = b["c"], b["d"], "horizon", "closed at horizon"
                    break

        if status:
            r.update(closed=exit_d, exit=exit_px, exit_reason=exit_reason)

        last = exit_px or (q.get("last") if q and q.get("last") else None) or (bars[-1]["c"] if bars else None)
        if not last:
            continue
        raw_ret = (last / r["entry"] - 1.0) if is_long else -(last / r["entry"] - 1.0)
        net_ret = raw_ret - cost_rt

        end_d = exit_d or (bars[-1]["d"] if bars else today)
        nifty_ret = None
        if nifty_map:
            n_dates = sorted(d for d in nifty_map if edate < d <= end_d)
            nr = 1.0
            for nd in n_dates:
                nb = nifty_map[nd]
                if nb.get("pc"):
                    nr *= nb["c"] / nb["pc"]
            if not exit_d and live_nifty and live_nifty.get("chg") is not None and end_d == today and today not in nifty_map:
                nr *= (1.0 + live_nifty["chg"])
            nifty_ret = (nr - 1.0) if is_long else -(nr - 1.0)

        r["last"] = round(last, 2)
        r["ret"] = last / r["entry"] - 1.0
        r["with_signal"] = raw_ret
        r["net_ret"] = net_ret
        r["win"] = bool(net_ret > 0)
        r["nifty_ret"] = nifty_ret
        r["excess_vs_nifty"] = (net_ret - nifty_ret) if nifty_ret is not None else None
        r["sessions"] = used
        r["horizon"] = horizon
        r["status"] = status or ("open, working" if net_ret > 0.002 else "open, against" if net_ret < -0.002 else "open, flat")

    A.atomic_write(TRACK, json.dumps(log, indent=1))

    # Cumulative stats count ONLY picks on/after TRACKING_START_DATE
    cum_rows = [r for r in log if (r.get("entry_date") or (r.get("first_seen") or "")[:10]) >= start_date]
    enter_rows = [r for r in cum_rows if r.get("action", "ENTER") in ("ENTER", "ENTER-WATCH")]
    by_action = {
        act: _summarize_group([r for r in cum_rows if r.get("action") == act])
        for act in ("ENTER", "ENTER-WATCH", "WAIT", "DROP", "WATCH-BIAS")
    }
    engines_seen = sorted({r.get("engine") or r.get("kind") or "unknown" for r in cum_rows})
    by_engine = {
        eng: _summarize_group([r for r in enter_rows if (r.get("engine") or r.get("kind")) == eng])
        for eng in engines_seen
    }
    slots_seen = sorted({r.get("slot_group") or "evening_confirm" for r in cum_rows})
    by_slot = {
        sg: _summarize_group([r for r in enter_rows if (r.get("slot_group") or "evening_confirm") == sg])
        for sg in slots_seen
    }
    summary = {
        **_summarize_group(enter_rows),
        "tracking_start_date": start_date,
        "by_action": by_action,
        "by_engine": by_engine,
        "by_slot": by_slot,
        "total_logged": len(cum_rows),
        "all_history_logged": len(log),
    }
    return sorted(log, key=lambda r: r.get("first_seen", ""), reverse=True), summary


def daily_scorecard(evening_prev, confirm_rows, tracker_rows):
    by_sym_trk = {}
    for r in tracker_rows:
        key = (r["sym"], r.get("engine") or r.get("kind"))
        if key not in by_sym_trk:
            by_sym_trk[key] = r
    by_sym_conf = {c["sym"]: c for c in (confirm_rows or [])}
    rows = []
    ev_picks = (evening_prev or {}).get("picks") or []
    if not ev_picks and (evening_prev or {}).get("by_group"):
        ev_picks = [p for grp_rows in evening_prev["by_group"].values() for p in grp_rows]
    for p in ev_picks:
        s = p["sym"]
        c = by_sym_conf.get(s) or {}
        t = by_sym_trk.get((s, p["engine"])) or {}
        act = c.get("action") or t.get("action") or "PENDING"
        rows.append({
            "sym": s,
            "name": p["name"],
            "direction": p["direction"],
            "engine": p["engine"],
            "action": act,
            "confirm_reason": c.get("confirm_reason") or t.get("confirm_reason") or "",
            "entry": t.get("entry") or c.get("entry"),
            "current": t.get("last") or c.get("cmp"),
            "net_ret": t.get("net_ret"),
            "excess_vs_nifty": t.get("excess_vs_nifty"),
            "exit_reason": t.get("exit_reason"),
            "status": t.get("status") or act.lower(),
        })
    return rows


def themes(job, ind_of):
    try:
        mv = job.n.fo_movers()
    except RuntimeError:
        return []
    if not mv.get("time") or not mv["time"].startswith(job.now.strftime("%d-%b-%Y")):
        return []
    out = []
    for side in ("gainers", "losers"):
        grp = {}
        for r in mv[side]:
            grp.setdefault(ind_of.get(r["sym"], "Other"), []).append(r)
        for ind, rs in grp.items():
            if len(rs) >= 3 and ind != "Other":
                members = [s for s, i in ind_of.items() if i == ind and s in job.stocks]
                listed = {r["sym"] for r in rs}
                out.append({
                    "side": "up" if side == "gainers" else "down",
                    "industry": ind,
                    "time": mv["time"],
                    "movers": [{"sym": r["sym"], "name": job.stocks.get(r["sym"], {}).get("name", r["sym"]), "chg": r["chg"]} for r in rs],
                    "others": [job.stocks[s]["name"] for s in members if s not in listed][:12],
                })
    out.sort(key=lambda t: -len(t["movers"]))
    return out


def live_movers_oi(job):
    try:
        mv = job.n.fo_movers()
    except RuntimeError:
        return None
    if not mv.get("time") or not mv["time"].startswith(job.now.strftime("%d-%b-%Y")):
        return None
    try:
        oi_map = (job.n.live_oi_spurts() or {}).get("data", {})
    except RuntimeError:
        oi_map = {}

    def enrich(rows):
        out = []
        for idx, r in enumerate(rows[:6]):
            s = r["sym"]
            oi = oi_map.get(s)
            name = job.stocks.get(s, {}).get("name", s)
            out.append({
                "sym": s, "name": name, "chg": r["chg"], "ltp": r["ltp"],
                "oi_chg": oi["doi"] if oi else None,
                "rollover": oi.get("rollover") if oi else False,
            })
        return out

    return {"time": mv["time"], "gainers": enrich(mv.get("gainers", [])), "losers": enrich(mv.get("losers", []))}
