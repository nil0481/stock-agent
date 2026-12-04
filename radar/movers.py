import json
import datetime as dt
from pathlib import Path

import analysis as A

TRACK = Path(__file__).resolve().parent.parent / "data" / "track.json"
CONFIRM_UP = 0.02
CONFIRM_DN = -0.03


def lean_of(fil):
    """Direction lean from the reported quarter: acceleration (x2), profit YoY, revenue YoY."""
    f = A.quarter_facts(fil[:5])
    fp = A.quarter_facts(fil[1:6]) if len(fil) >= 6 else None
    if not f:
        return None, 0, None
    accel = None
    if fp and f.get("pat_yoy") is not None and fp.get("pat_yoy") is not None:
        accel = f["pat_yoy"] - fp["pat_yoy"]
    sc = 0
    if accel is not None:
        sc += 2 if accel > 0 else -2
    for k in ("pat_yoy", "rev_yoy"):
        if f.get(k) is not None:
            sc += 1 if f[k] > 0 else -1
    if f.get("loss"):
        sc -= 2
    return f, sc, accel


def build(job):
    """Returns (board rows, signals, set of symbols whose move is results-driven)."""
    board, signals, results_syms = [], [], set()
    session_date = job.today.isoformat()
    for s, x in job.stocks.items():
        fil, bars = x["filings"], x["bars"]
        if not fil or len(bars) < 30:
            continue
        when = dt.datetime.fromisoformat(fil[0]["when"])
        age_days = (job.now - when).days
        if age_days > 8:
            continue
        ri = A.reaction_index(bars, when)
        f, sc, accel = lean_of(fil)
        if not f:
            continue
        results_syms.add(s)
        t = A.tech(bars)
        lean = "UP" if sc >= 2 else "DOWN" if sc <= -2 else "MIXED"
        facts = (f"{A.quarter_label(f['qe'])}: profit {A.pct(f.get('pat_yoy'))} YoY, revenue {A.pct(f.get('rev_yoy'))} YoY"
                 + (f", profit growth {'accelerating' if accel > 0 else 'slowing'} vs previous quarter" if accel is not None else ""))
        row = {"sym": s, "name": x["name"], "filed": when.strftime("%a %d %b %H:%M"), "lean": lean, "facts": facts,
               "pat_yoy": f.get("pat_yoy"), "rev_yoy": f.get("rev_yoy")}
        if ri is None:
            q = None
            try:
                q = job.n.live_quote(s)
            except RuntimeError:
                pass
            live = q and q.get("open") and q.get("time", "").startswith(job.now.strftime("%d-%b-%Y"))
            row.update(stage="fresh", live_chg=q["chg"] if live else None,
                       gap=(q["open"] / q["prev"] - 1) if live and q.get("prev") else None)
            sig, why = None, None
            if live:
                c = q["chg"]
                if c >= CONFIRM_UP:
                    sig = "STRONG BUY" if c >= .05 and lean != "DOWN" else "BUY"
                    why = (f"Results reaction confirmed up ({A.pct(c, 1)} today). Backtest (May-Nov 2026): "
                           f"results +2% open gained +0.9% to +1.0% over 3 sessions (59-65% win, >40% top-10 gainer).")
                elif c <= CONFIRM_DN:
                    sig = "STRONG SELL" if c <= -.05 and lean != "UP" else "SELL"
                    why = (f"Results reaction confirmed down ({A.pct(c, 1)} today). Backtest (May-Nov 2026): "
                           f"-3% drops fell further intraday (62-74% top-10 loser; 1-session exit).")
                row["status"] = "confirmed " + ("up" if c >= CONFIRM_UP else "down") if sig else f"no confirmation yet ({A.pct(c, 1)})"
            else:
                row["status"] = "reacts next session"
                sig = {"UP": "WATCH UP", "DOWN": "WATCH DOWN"}.get(lean)
                why = (f"Fresh results, market has not reacted yet. Lean {lean.lower()} from the numbers; "
                       f"confirm with +2% move up (or -3% down) after 9:15.")
            if sig:
                price = q["last"] if live else (t["close"] if t else None)
                tt = dict(t, close=price) if t and price else t
                lv = A.levels(sig.replace("WATCH UP", "BUY").replace("WATCH DOWN", "SELL"), tt)
                if lv:
                    kind = "results-short" if "SELL" in sig else "results"
                    signals.append({"signal": sig, "name": x["name"], "sym": s, **lv, "kind": kind,
                                    "horizon": HORIZON[kind],
                                    "trigger": f"Results filed {when:%d %b %H:%M}", "event_date": f"{when:%a %d %b %Y, %H:%M}",
                                    "event_kind": "Results", "why": f"{facts}. {why}",
                                    "live": bool(live), "today": q["chg"] if live else None})
        else:
            r1 = A.chain_ret(bars, ri, 1)
            since = A.chain_ret(bars, ri, len(bars) - ri)
            sessions = len(bars) - ri
            row.update(stage="reacted", r1=r1, since=since, sessions=sessions,
                       status=f"day 1 {A.pct(r1, 1)}, {A.pct(since, 1)} over {sessions} session(s)")
        board.append(row)
    board.sort(key=lambda r: (r["stage"] != "fresh", -abs(r.get("live_chg") or r.get("r1") or 0)))
    return board, signals, results_syms


HORIZON = {
    "news": 2,
    "news-short": 1,
    "news (old rules)": 2,
    "results": 3,
    "results-short": 1,
    "open-long": 3,
    "open-short": 1,
    "btst-buy": 3,
    "btst-sell": 3,
    "btst-sell-2d": 2,
    "pre-results": 5,
}


def _is_up(sig):
    return "BUY" in sig or sig == "WATCH UP"


def track(job, signals):
    """Log every signal, then follow it bar by bar: target hit, stopped out, or closed at its holding period.
    Stops are checked before targets on the same day (conservative)."""
    try:
        log = json.loads(TRACK.read_text())
    except Exception:
        log = []
    today = job.today.isoformat()
    have = {(r["sym"], r["signal"], r["event_date"]) for r in log}
    for s in signals:
        key = (s["sym"], s["signal"], s.get("event_date") or today)
        if key in have or not s.get("entry") or s["signal"].startswith("WATCH"):
            continue
        log.append({"sym": s["sym"], "name": s["name"], "signal": s["signal"], "event_date": key[2],
                    "kind": s.get("kind", "news"), "first_seen": job.now.strftime("%Y-%m-%d %H:%M"),
                    "entry": s["entry"], "target": s.get("target"), "stop": s.get("stop")})
    cutoff = (job.today - dt.timedelta(days=21)).isoformat()
    log = [r for r in log if r["first_seen"][:10] >= cutoff]
    for r in log:
        if r.get("closed"):
            continue
        bars = list(job.stocks.get(r["sym"], {}).get("bars") or [])
        q = None
        try:
            q = job.n.live_quote(r["sym"], ttl=120)
        except RuntimeError:
            pass
        if q and q.get("last") and q.get("high") and (q.get("time") or "").startswith(job.now.strftime("%d-%b-%Y")) \
                and (not bars or bars[-1]["d"] < today):
            bars.append({"d": today, "o": q.get("open"), "h": q["high"], "l": q["low"], "c": q["last"], "live": True})
        seen = dt.datetime.strptime(r["first_seen"], "%Y-%m-%d %H:%M")
        after = [b for b in bars if b["d"] > seen.date().isoformat()
                 or (b["d"] == seen.date().isoformat() and seen.time() < dt.time(15, 30))]
        up = _is_up(r["signal"])
        horizon = HORIZON.get(r["kind"], 3)
        exit_px, status, used = None, None, len(after)
        for k, b in enumerate(after):
            o = b.get("o")
            first_day = k == 0 and b["d"] == seen.date().isoformat() and seen.time() >= dt.time(9, 15)
            hit_stop = r.get("stop") and (b["l"] <= r["stop"] if up else b["h"] >= r["stop"])
            hit_tgt = r.get("target") and (b["h"] >= r["target"] if up else b["l"] <= r["target"])
            if hit_stop:
                gap_through = o and not first_day and (o <= r["stop"] if up else o >= r["stop"])
                exit_px, status = (o, "stopped (gapped through, exit at open)") if gap_through else (r["stop"], "stopped")
            elif hit_tgt:
                gap_through = o and not first_day and (o >= r["target"] if up else o <= r["target"])
                exit_px, status = (o, "target hit (gapped through, exit at open)") if gap_through else (r["target"], "target hit")
            elif k + 1 >= horizon and not b.get("live"):
                exit_px, status = b["c"], "closed at horizon"
            if status:
                r.update(closed=b["d"], exit=exit_px)
                used = k + 1
                break
        last = exit_px or (after[-1]["c"] if after else (q or {}).get("last") or (bars[-1]["c"] if bars else None))
        if not last:
            continue
        r["last"] = last
        r["ret"] = last / r["entry"] - 1
        r["with_signal"] = r["ret"] if up else -r["ret"]
        r["sessions"] = used
        r["horizon"] = horizon
        r["status"] = status or ("open, working" if r["with_signal"] > 0.002 else "open, against" if r["with_signal"] < -0.002 else "open, flat")
    TRACK.parent.mkdir(parents=True, exist_ok=True)
    TRACK.write_text(json.dumps(log, indent=1))
    closed = [r for r in log if r.get("closed") and r.get("with_signal") is not None]
    summary = None
    if closed:
        summary = {"n": len(closed), "working": sum(r["with_signal"] > 0 for r in closed) / len(closed),
                   "avg": sum(r["with_signal"] for r in closed) / len(closed),
                   "open": sum(1 for r in log if not r.get("closed"))}
    return sorted(log, key=lambda r: r["first_seen"], reverse=True), summary


def likely(job):
    """Next-session 'likely big movers': stocks whose features as of the last close match buckets that the
    day-before study (radar/daystudy.py) found 2x+ more likely to finish among the top-10 gainers or losers.
    Direction is only given where the evidence has one (results lean, negative news)."""
    path = TRACK.parent / "daystudy.json"
    if not path.exists():
        return []
    st = json.loads(path.read_text())
    B, base = st["buckets"], st["base"]["top10"] + st["base"]["bot10"]
    prob = {k: v["top10"] + v["bot10"] for k, v in B.items()}
    last_d = max((x["bars"][-1]["d"] for x in job.stocks.values() if x["bars"]), default=None)
    if not last_d:
        return []
    rets = {s: x["bars"][-1]["c"] / x["bars"][-1]["pc"] - 1 for s, x in job.stocks.items()
            if x["bars"] and x["bars"][-1]["d"] == last_d and not A.is_split_bar(x["bars"][-1])}
    med = sorted(rets.values())[len(rets) // 2] if rets else 0
    oi = job.n.fo_oi(last_d) or {}
    close_dt = dt.datetime.combine(dt.date.fromisoformat(last_d), dt.time(15, 30))
    out = []
    for s, x in job.stocks.items():
        bars = x["bars"]
        if len(bars) < 25 or bars[-1]["d"] != last_d or s not in rets:
            continue
        b, hist = bars[-1], bars[-21:-1]
        avgv = sum(h["v"] or 0 for h in hist) / 20
        r, volx = rets[s] - med, ((b["v"] or 0) / avgv if avgv else 0)
        reasons, lean = [], None
        fil = x["filings"]
        if fil and dt.datetime.fromisoformat(fil[0]["when"]) > close_dt:
            f, sc, _ = lean_of(fil)
            reasons.append(("Overnight results filing", f"results filed {dt.datetime.fromisoformat(fil[0]['when']):%a %H:%M}"))
            lean = "UP" if sc >= 2 else "DOWN" if sc <= -2 else None
        neg = [e for e in x["events"] if e["when"] > close_dt and e["sent"] == "neg"]
        if neg and not lean:
            reasons.append(("Overnight news: negative (rules)", neg[0]["line"]))
            lean = "DOWN"
        if r >= .05:
            reasons.append(("Today >= +5% vs market", f"{A.pct(r, 1)} vs market"))
        if r <= -.05:
            reasons.append(("Today <= -5% vs market", f"{A.pct(r, 1)} vs market"))
        if volx >= 3:
            reasons.append(("Volume >= 3x, closed up" if r > 0 else "Volume >= 3x, closed down", f"volume {volx:.1f}x"))
        sma50 = A.sma([k["c"] for k in bars], 50)
        raw_r = b["c"] / b["pc"] - 1
        r5 = A.chain_ret(bars, len(bars) - 5, 5)
        doi = None
        if s in oi and oi[s][0] - oi[s][1] > 0:
            doi = oi[s][1] / (oi[s][0] - oi[s][1])
            if doi > .15:
                reasons.append(("OI: big OI jump (+15%) any direction", f"futures OI {A.pct(doi)}"))
            elif doi > .05 and r < -.02:
                reasons.append(("OI: short build-up (down >2%, OI +5%)", f"short build-up, OI {A.pct(doi)}"))
        if not lean and sma50:
            if raw_r < -.02 and (doi or 0) > .05 and b["c"] > sma50:
                lean = "DOWN"
            elif raw_r < -.02 and (r5 or 0) < -.05 and b["c"] > sma50 and (doi is None or doi <= .05):
                lean = "UP"
        scored = [(prob[k], k, why) for k, why in reasons if k in prob]
        if not scored:
            continue
        p = max(scored)[0]
        if p < 2 * base:
            continue
        out.append({"sym": s, "name": x["name"], "p": p, "lift": p / base, "lean": lean or "EITHER",
                    "why": "; ".join(w for _, _, w in sorted(scored, reverse=True)), "as_of": last_d})
    nxt = job.next_trading_day(dt.date.fromisoformat(last_d))
    for r in out:
        r["for_session"] = nxt.isoformat()
    out.sort(key=lambda r: -r["p"])
    return out[:20]


def themes(job, ind_of):
    """During market hours: industries with 3+ F&O names in NSE's live top-20 gainers or losers."""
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
                out.append({"side": "up" if side == "gainers" else "down", "industry": ind, "time": mv["time"],
                            "movers": [{"sym": r["sym"], "name": job.stocks.get(r["sym"], {}).get("name", r["sym"]),
                                        "chg": r["chg"]} for r in rs],
                            "others": [job.stocks[s]["name"] for s in members if s not in listed][:12]})
    out.sort(key=lambda t: -len(t["movers"]))
    return out


def _live_today(job, sym):
    try:
        q = job.n.live_quote(sym)
    except RuntimeError:
        return None
    stamp = job.now.strftime("%d-%b-%Y")
    if q and q.get("open") and q.get("last") and q.get("prev") and (q.get("time") or "").startswith(stamp):
        return q
    return None


def live_movers_oi(job):
    """During market hours: top live F&O gainers and losers enriched with live OI change %."""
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
            news_head = None
            if idx < 3:
                try:
                    heads = job.n.news_10d(name, limit=1, ttl=900, symbol=s)
                    news_head = heads[0] if heads else None
                except Exception:
                    news_head = None
            out.append({
                "sym": s,
                "name": name,
                "chg": r["chg"],
                "ltp": r["ltp"],
                "oi_chg": oi["doi"] if oi else None,
                "news": news_head,
            })
        return out

    return {"time": mv["time"], "gainers": enrich(mv.get("gainers", [])), "losers": enrich(mv.get("losers", []))}


def open_signals(job):
    """09:15-09:30+ confirmed signals (backtest-confirmed across Pre-Nov & Nov-26):
    1) Open up >= +1.5% after prior-day OI buildup > +5% -> BUY (3 sessions)
    2) Open down <= -3% (or gap <= -3%) -> SELL (1 session intraday/close)
    """
    out = []
    last_d = max((x["bars"][-1]["d"] for x in job.stocks.values() if x["bars"]), default=None)
    today_iso = job.today.isoformat()
    if not last_d:
        return out
    prev_d = last_d if last_d < today_iso else max(
        (x["bars"][-2]["d"] for x in job.stocks.values() if len(x["bars"]) >= 2), default=None
    )
    oi_prev = (job.n.fo_oi(prev_d) or {}) if prev_d else {}
    seen = set(getattr(job, "results_syms", ()))

    # 1. Prior-day OI buildup > +5% + today open/live up >= +1.5%
    oi_cands = []
    for s, vals in oi_prev.items():
        if s in seen or s not in job.stocks:
            continue
        bars = job.stocks[s]["bars"]
        if len(bars) < 30 or A.is_split_bar(bars[-1]):
            continue
        prev = vals[0] - vals[1]
        if prev > 0:
            doi = vals[1] / prev
            if 0.05 < doi < 0.70:
                oi_cands.append((doi, s))
    oi_cands.sort(reverse=True)
    for prev_doi, s in oi_cands[:30]:
        q = _live_today(job, s)
        if not q:
            continue
        gap = q["open"] / q["prev"] - 1
        chg = q["chg"]
        if chg > 0.045:
            continue  # already spiked intraday; do not chase peak
        if not (gap >= 0.015 or (chg >= 0.02 and q["last"] >= q["open"])):
            continue
        x = job.stocks[s]
        t = A.tech(x["bars"])
        if not t or t["r21"] > 0.15:
            continue
        qf = A.quarter_facts(x["filings"][:5]) or {}
        strong_qtr = qf.get("strong_qtr", False)
        sig = "STRONG BUY" if strong_qtr else "BUY"
        lv = A.levels(sig, dict(t, close=q["last"]))
        if not lv:
            continue
        fut_oi = None
        try:
            fut_oi = job.n.live_futures_oi(s)
        except RuntimeError:
            pass
        oi_note = f"yesterday OI {A.pct(prev_doi)}" + (f", live FUT OI {A.pct(fut_oi['doi'])}" if fut_oi and fut_oi.get("doi") is not None else "")
        q_note = " + strong YoY/QoQ growth" if strong_qtr else ""
        out.append({
            "signal": sig, "name": x["name"], "sym": s, **lv,
            "kind": "open-long", "horizon": HORIZON["open-long"],
            "trigger": f"Open {A.pct(gap, 1)} / live {A.pct(chg, 1)} + {oi_note}{q_note}",
            "event_date": job.now.strftime("%a %d %b %Y, %H:%M"),
            "event_kind": "Open + OI confirmation",
            "why": f"Prior-day OI surge ({A.pct(prev_doi)}) broke up at open ({A.pct(gap, 1)}, now {A.pct(chg, 1)}){q_note}. "
                   f"Backtest (May-Nov 2026): {'+1.2% to +2.3% avg (56-73% win)' if strong_qtr else '+0.5% to +1.4% avg (57-61% win)'} over 3 sessions.",
            "live": True, "today": chg, "oi_chg": fut_oi["doi"] if fut_oi else prev_doi,
        })
        seen.add(s)

    # 2. Sharp open drop <= -3% -> SELL (1-session exit)
    try:
        mv = job.n.fo_movers()
    except RuntimeError:
        mv = {}
    if mv.get("time", "").startswith(job.now.strftime("%d-%b-%Y")):
        for r in mv.get("losers", []):
            s = r["sym"]
            if s in seen or s not in job.stocks or r["chg"] > -0.03:
                continue
            q = _live_today(job, s)
            if not q:
                continue
            bars = job.stocks[s]["bars"]
            if any(A.is_split_bar(b) for b in bars[-15:]):
                continue
            gap = q["open"] / q["prev"] - 1
            chg = q["chg"]
            if not (q["last"] <= q["open"] * 1.01):
                continue
            x = job.stocks[s]
            t = A.tech(bars)
            if not t:
                continue
            fut_oi = None
            try:
                fut_oi = job.n.live_futures_oi(s)
            except RuntimeError:
                pass
            fdoi = fut_oi.get("doi") if fut_oi else None
            if not (gap <= -0.03 or (chg <= -0.03 and (fdoi or 0) >= 0.05)):
                continue
            qf = A.quarter_facts(x["filings"][:5]) or {}
            if qf.get("strong_qtr") and (fdoi or 0) < 0.05:
                continue  # backtest: strong YoY+QoQ growers bounce on -3% drops unless OI shorts pile in
            sig = "STRONG SELL" if chg <= -0.04 and (fdoi or 0) > 0.05 else "SELL"
            lv = A.levels(sig, dict(t, close=q["last"]))
            if not lv:
                continue
            oi_note = f", live FUT OI {A.pct(fdoi)}" if fdoi is not None else ""
            out.append({
                "signal": sig, "name": x["name"], "sym": s, **lv,
                "kind": "open-short", "horizon": HORIZON["open-short"],
                "trigger": f"Gap {A.pct(gap, 1)}, live {A.pct(chg, 1)}{oi_note}",
                "event_date": job.now.strftime("%a %d %b %Y, %H:%M"),
                "event_kind": "Open breakdown (-3%+)",
                "why": f"Weak open/morning sell-off ({A.pct(chg, 1)}{oi_note}). Backtest (May-Nov 2026): "
                       f"-3% opens fell further intraday (62-74% top-10 loser; exit at close/target).",
                "live": True, "today": chg, "oi_chg": fdoi,
            })
            seen.add(s)
    return out


def _btst_eval(job, x, s, r1, r5, sma50, price, t, doi, live, when_label, prev_doi=None):
    """Evaluate confirmed 15:00 BTST / BT-Sell rules with quarterly YoY+QoQ filter."""
    if not sma50 or not t or r1 >= -0.02:
        return None
    qf = A.quarter_facts(x["filings"][:5]) or {}
    strong_qtr = qf.get("strong_qtr", False)
    tt = dict(t, close=price)
    if doi is not None and doi > 0.05 and not strong_qtr:
        if price > sma50:
            sig = "STRONG SELL" if (prev_doi is not None and prev_doi > 0.10) else "SELL"
            lv = A.levels(sig, tt)
            if lv:
                oi_note = f"{A.pct(doi)} OI" + (f" (after {A.pct(prev_doi)} prev)" if prev_doi and prev_doi > 0.05 else "")
                return {
                    "signal": sig, "name": x["name"], "sym": s, **lv,
                    "kind": "btst-sell", "horizon": HORIZON["btst-sell"],
                    "trigger": f"{A.pct(r1, 1)} today, FUT OI {A.pct(doi)}, above 50-DMA (no strong qtr)",
                    "event_date": when_label, "event_kind": "BT-Sell (short buildup)",
                    "why": f"Fresh short buildup ({oi_note}) on {A.pct(r1, 1)} drop above 50-DMA without strong YoY+QoQ growth. "
                           f"Backtest (May-Nov 2026): +2.2% to +2.8% over 3 sessions (68-77% win).",
                    "live": live, "today": r1, "oi_chg": doi,
                }
        elif prev_doi is not None and prev_doi > 0.10:
            sig = "STRONG SELL" if r1 <= -0.04 else "SELL"
            lv = A.levels(sig, tt)
            if lv:
                return {
                    "signal": sig, "name": x["name"], "sym": s, **lv,
                    "kind": "btst-sell-2d", "horizon": HORIZON["btst-sell-2d"],
                    "trigger": f"{A.pct(r1, 1)} today, FUT OI {A.pct(doi)} after {A.pct(prev_doi)} prev OI",
                    "event_date": when_label, "event_kind": "2-day OI short breakdown",
                    "why": f"2-day consecutive OI surge ({A.pct(prev_doi)} prev -> {A.pct(doi)} live) on {A.pct(r1, 1)} drop without strong YoY+QoQ growth. "
                           f"Backtest: +1.46% avg over 2 sessions (65.2% win).",
                    "live": live, "today": r1, "oi_chg": doi,
                }
    if price > sma50 and r5 is not None and r5 < -0.05 and (doi is None or doi <= 0.05):
        sig = "STRONG BUY" if strong_qtr else "BUY"
        lv = A.levels(sig, tt)
        if lv:
            q_note = " + strong YoY/QoQ growth" if strong_qtr else ""
            return {
                "signal": sig, "name": x["name"], "sym": s, **lv,
                "kind": "btst-buy", "horizon": HORIZON["btst-buy"],
                "trigger": f"5d {A.pct(r5, 1)}, today {A.pct(r1, 1)}, above 50-DMA{q_note}",
                "event_date": when_label, "event_kind": "BTST (uptrend pullback)",
                "why": f"Deep 5-day pullback ({A.pct(r5, 1)}) above 50-DMA without short buildup{q_note}. "
                       f"Backtest (May-Nov 2026): +0.4% to +1.5% over 3 sessions (53-86% win).",
                "live": live, "today": r1, "oi_chg": doi,
            }
    return None


def _doi_from_bhav(vals):
    if vals and vals[0] > vals[1] > -vals[0] and vals[0] - vals[1] > 0:
        return vals[1] / (vals[0] - vals[1])
    return None


def btst_signals(job):
    """15:00 pre-close BTST / BT-Sell signals (backtest-confirmed across Pre-Nov & Nov-26):
    1) Fresh short buildup above 50-DMA without strong YoY+QoQ growth -> SELL (3 sessions)
    2) 2-day consecutive OI short breakdown (prev OI >+10%, today <=-2% + OI >+5%) -> SELL (2 sessions)
    3) Deep pullback in uptrend without short buildup -> BUY / STRONG BUY (3 sessions)
    """
    out = []
    today_iso = job.today.isoformat()
    last_d = max((x["bars"][-1]["d"] for x in job.stocks.values() if x["bars"]), default=None)
    eod_ready = last_d == today_iso and bool(job.n.fo_oi(today_iso))
    prev_d = None
    if eod_ready:
        prev_d = max((x["bars"][-2]["d"] for x in job.stocks.values() if len(x["bars"]) >= 2), default=None)
    elif last_d:
        prev_d = last_d if last_d < today_iso else max(
            (x["bars"][-2]["d"] for x in job.stocks.values() if len(x["bars"]) >= 2), default=None
        )
    oi_prev = (job.n.fo_oi(prev_d) or {}) if prev_d else {}

    if eod_ready:
        oi_today = job.n.fo_oi(today_iso)
        for s, x in job.stocks.items():
            bars = x["bars"]
            if len(bars) < 51 or bars[-1]["d"] != today_iso or A.is_split_bar(bars[-1]):
                continue
            b = bars[-1]
            sma50 = A.sma([k["c"] for k in bars], 50)
            r1 = b["c"] / b["pc"] - 1
            r5 = A.chain_ret(bars, len(bars) - 5, 5)
            doi = _doi_from_bhav(oi_today.get(s))
            pdoi = _doi_from_bhav(oi_prev.get(s))
            sig = _btst_eval(job, x, s, r1, r5, sma50, b["c"], A.tech(bars), doi, False, f"{today_iso} 15:00", prev_doi=pdoi)
            if sig:
                out.append(sig)
        return out

    # Live 15:00 IST screening using oi-spurts + losers + pre-pullback + prev-day OI buildup candidates
    try:
        oi_map = (job.n.live_oi_spurts() or {}).get("data", {})
    except RuntimeError:
        oi_map = {}
    try:
        mv = job.n.fo_movers()
    except RuntimeError:
        mv = {}
    losers = {r["sym"] for r in mv.get("losers", [])} if mv.get("time", "").startswith(job.now.strftime("%d-%b-%Y")) else set()

    cands = set()
    for s, x in job.stocks.items():
        bars = x["bars"]
        if len(bars) < 50:
            continue
        sma50 = A.sma([k["c"] for k in bars], 50)
        pdoi = _doi_from_bhav(oi_prev.get(s))
        oi_s = oi_map.get(s)
        r4 = A.chain_ret(bars, len(bars) - 4, 4)
        consec_oi = bool(pdoi and pdoi > 0.10 and oi_s and oi_s["doi"] >= 0.04)
        if not consec_oi and (not sma50 or bars[-1]["c"] <= sma50 * 0.98):
            continue
        if (oi_s and oi_s["doi"] >= 0.04) or s in losers or (r4 is not None and r4 <= -0.03):
            cands.add(s)

    for s in sorted(cands):
        q = _live_today(job, s)
        if not q or q["chg"] >= -0.02:
            continue
        x = job.stocks[s]
        bars = x["bars"]
        sma50 = A.sma([k["c"] for k in bars] + [q["last"]], 50)
        r4 = A.chain_ret(bars, len(bars) - 4, 4)
        r5 = ((1 + (r4 or 0)) * (1 + q["chg"])) - 1 if r4 is not None else None
        fut_oi = None
        try:
            fut_oi = job.n.live_futures_oi(s)
        except RuntimeError:
            pass
        fdoi = fut_oi.get("doi") if fut_oi else None
        pdoi = _doi_from_bhav(oi_prev.get(s))
        sig = _btst_eval(job, x, s, q["chg"], r5, sma50, q["last"], A.tech(bars), fdoi, True,
                         job.now.strftime("%a %d %b %Y, %H:%M"), prev_doi=pdoi)
        if sig:
            out.append(sig)
    return out
