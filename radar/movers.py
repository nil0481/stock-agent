"""Two-stage confirmation (09:30), freshness gate, permanent ENTER/WAIT/DROP live tracker, sizing, and scorecard."""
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
EVENING_FILE = Path(__file__).resolve().parent.parent / "data" / "evening_picks.json"
STALE_MAX_SEC = 30 * 60
MARGIN_PCT = 0.22  # approx SPAN + exposure margin for NSE stock futures

HORIZON = dict(E.HORIZON)


def compute_sizing(lot_size, entry, stop, risk_budget=None):
    """Compute F&O lot value, approx margin, 1-lot risk at stop, and suggested lots for budget."""
    budget = float(risk_budget if risk_budget is not None else os.getenv("RISK_PER_TRADE_INR", "10000"))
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


def check_freshness(now_dt: dt.datetime, live_quotes=None, live_oi=None, prev_bhav=None, ann_age_sec=None, require_live=False):
    """Gate live confirmation / BTST decisions on data freshness (<30 min in market hours + bhavcopy present)."""
    reasons = []
    in_mkt = dt.time(9, 15) <= now_dt.time() <= dt.time(15, 30) and now_dt.weekday() < 5
    if prev_bhav is not None and len(prev_bhav) == 0:
        reasons.append("prior-session F&O bhavcopy missing")
    if ann_age_sec is not None and in_mkt and ann_age_sec > STALE_MAX_SEC:
        reasons.append(f"announcements cache stale ({int(ann_age_sec // 60)}m > 30m)")

    if require_live or in_mkt:
        now_epoch = time.time()
        if not live_quotes:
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


def confirm_picks(
    job,
    evening_picks,
    live_quotes,
    live_oi_map,
    prev_bhav,
    now_dt: dt.datetime,
    ann_age_sec=None,
):
    """Stage B (09:30 confirmation): uses `E.confirm_signal_rule` identically to backtest.
    Returns (confirmed_rows, freshness_status). Entry price is confirmation-time price, NEVER prior close."""
    fresh = check_freshness(
        now_dt,
        live_quotes={p["sym"]: live_quotes.get(p["sym"]) for p in evening_picks if live_quotes.get(p["sym"])},
        live_oi=live_oi_map,
        prev_bhav=prev_bhav,
        ann_age_sec=ann_age_sec,
        require_live=True,
    )
    elapsed_min = max(15.0, (now_dt - dt.datetime.combine(now_dt.date(), dt.time(9, 15))).total_seconds() / 60.0)
    expected_vol_frac = min(1.0, max(0.03, elapsed_min / 375.0))
    oi_data = (live_oi_map or {}).get("data", {}) if isinstance(live_oi_map, dict) else {}

    out = []
    for p in evening_picks:
        s = p["sym"]
        row = dict(p)
        lot_size = p.get("lot_size") or ((prev_bhav or {}).get(s) or {}).get("lot") or 0
        if fresh["stale"]:
            row.update(
                action="WAIT",
                stale=True,
                entry_date=now_dt.date().isoformat(),
                entry_time=now_dt.strftime("%H:%M"),
                confirm_reason="STALE: " + "; ".join(fresh["reasons"]) + " (no ENTER emitted)",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue

        q = (live_quotes or {}).get(s)
        if not q or not q.get("last") or not q.get("open") or not q.get("prev"):
            row.update(
                action="WAIT",
                stale=True,
                entry_date=now_dt.date().isoformat(),
                entry_time=now_dt.strftime("%H:%M"),
                confirm_reason="STALE: live quote fields incomplete (no ENTER emitted)",
                confirm_time=now_dt.strftime("%Y-%m-%d %H:%M"),
            )
            out.append(row)
            continue

        last = q["last"]
        opn = q["open"]
        prev = q["prev"]
        vwap = q.get("vwap")
        bars = job.stocks.get(s, {}).get("bars") or []
        avg20_vol = (sum(b.get("v") or 0 for b in bars[-20:]) / min(20, len(bars))) if bars else 0
        vol_pace = None
        if q.get("vol") is not None and avg20_vol > 0:
            vol_pace = q["vol"] / (avg20_vol * expected_vol_frac)

        oi_rec = oi_data.get(s) or {}
        live_doi = oi_rec.get("doi")

        action, reason, st_dict = E.confirm_signal_rule(
            p["direction"], prev, opn, last, vwap=vwap, vol_pace=vol_pace, live_doi=live_doi
        )

        atr_val = (A.tech(bars) or {}).get("atr") or max(0.01 * last, abs(p["entry"] - p["stop"]) / 1.5)
        lv = A.trade_levels(p["direction"], last, atr_val, engine=p["engine"], horizon=p.get("horizon") or 3)
        sizing = compute_sizing(lot_size, last, lv["stop"] if lv else p.get("stop"))

        row.update(
            **(lv or {}),
            **sizing,
            action=action,
            stale=False,
            entry_time=now_dt.strftime("%H:%M"),
            entry_date=now_dt.date().isoformat(),
            gap=st_dict.get("gap"),
            live_chg=st_dict.get("chg"),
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
    """Fetch intraday bars strictly AFTER `entry_time` on `entry_date` (returns [] if unavailable)."""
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


def track(job, picks_to_log, live_quotes=None, nifty_bars=None):
    """Permanently log EVERY evening pick and 09:30 ENTER/WAIT/DROP decision (never truncates/overwrites).
    - Dedupes by (sym, engine, entry_date); re-running the same slot never duplicates or resets closed rows.
    - Scores ENTER, WAIT, and DROP separately over horizon with 0.15% cost & excess vs Nifty.
    - Zero intraday lookahead: checks Day-0 stops/targets ONLY on intraday bars strictly after entry_time.
    """
    try:
        log = json.loads(TRACK.read_text())
    except Exception:
        log = []

    cost_bps = float(os.getenv("FUTURES_COST_BPS", "15"))
    cost_rt = cost_bps / 10000.0
    today = job.today.isoformat()
    by_key = {
        (r["sym"], r.get("engine") or r.get("kind"), r.get("entry_date") or (r.get("first_seen") or "")[:10]): r
        for r in log
    }

    for s in picks_to_log:
        eng = s.get("engine") or s.get("kind") or "unknown"
        edate = s.get("entry_date") or today
        entry_px = s.get("entry")
        if not entry_px:
            continue
        key = (s["sym"], eng, edate)
        action = s.get("action") or "ENTER"
        direction = s.get("direction") or ("LONG" if "BUY" in (s.get("signal") or "") else "SHORT")
        if key in by_key:
            existing = by_key[key]
            # Never overwrite or reset closed trades; only update PENDING -> confirmed action on same day before close
            if not existing.get("closed") and existing.get("action") == "PENDING" and action in ("ENTER", "WAIT", "DROP"):
                existing.update(
                    action=action,
                    entry=entry_px,
                    stop=s.get("stop"),
                    target=s.get("target"),
                    entry_time=s.get("entry_time") or job.now.strftime("%H:%M"),
                    confirm_reason=s.get("confirm_reason") or "",
                )
            continue

        row = {
            "sym": s["sym"],
            "name": s.get("name", s["sym"]),
            "direction": direction,
            "engine": eng,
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
            intra = _intraday_after_entry(job, sym, edate, etime)
            for ib in intra:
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

    enter_rows = [r for r in log if r.get("action", "ENTER") == "ENTER"]
    wait_rows = [r for r in log if r.get("action") == "WAIT"]
    drop_rows = [r for r in log if r.get("action") == "DROP"]
    summary = {
        **_summarize_group(enter_rows),
        "by_action": {
            "ENTER": _summarize_group(enter_rows),
            "WAIT": _summarize_group(wait_rows),
            "DROP": _summarize_group(drop_rows),
        },
        "total_logged": len(log),
    }
    return sorted(log, key=lambda r: r.get("first_seen", ""), reverse=True), summary


def daily_scorecard(evening_prev, confirm_rows, tracker_rows):
    """Build last-session picks scorecard showing ENTER/WAIT/DROP, entry, current/exit, net P&L vs Nifty."""
    by_sym_trk = {}
    for r in tracker_rows:
        key = (r["sym"], r.get("engine") or r.get("kind"))
        if key not in by_sym_trk:
            by_sym_trk[key] = r
    by_sym_conf = {c["sym"]: c for c in (confirm_rows or [])}
    rows = []
    for p in (evening_prev or {}).get("picks", []):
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
                "sym": s,
                "name": name,
                "chg": r["chg"],
                "ltp": r["ltp"],
                "oi_chg": oi["doi"] if oi else None,
                "rollover": oi.get("rollover") if oi else False,
            })
        return out

    return {"time": mv["time"], "gainers": enrich(mv.get("gainers", [])), "losers": enrich(mv.get("losers", []))}
