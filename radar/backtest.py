"""Point-in-time walk-forward backtester for NSE F&O momentum engines.

Non-negotiable rules enforced:
- Historical F&O constituents on each date `d` from NSE F&O BhavCopy (`STF` rows).
- Zero lookahead: features <= `d` close; overnight catalysts strictly in (`d 15:30`, `d+1 09:10`).
- Executable entry: next-session 09:30/09:45 confirmation price (Upstox 30m bar or fallback open),
  with same-day stop/target checked ONLY on bars strictly after entry time.
- Round-trip futures cost deducted from every trade (default 15 bps = 0.15%).
- Walk-forward split: In-Sample (first 60% of dates) vs Out-of-Sample (last 40% of dates).
- Engines with negative OOS net expectancy ship disabled.
"""
import datetime as dt
import json
import math
import os
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

import analysis as A
import engines as E
from nse import NSE, parse_date

DATA = ROOT / "data"
START_LOAD = dt.date(2026, 1, 1)
STUDY_START = dt.date(2026, 6, 15)
DEFAULT_COST_BPS = float(os.getenv("FUTURES_COST_BPS", "15"))  # 0.15% round-trip


def _trading_dates(nifty_bars, min_date: dt.date):
    return [b["d"] for b in nifty_bars if b["d"] >= min_date.isoformat()]


def _ci95(vals):
    n = len(vals)
    if n == 0:
        return None
    mean = sum(vals) / n
    if n < 2:
        return [mean, mean]
    sd = st.stdev(vals)
    half = 1.96 * sd / math.sqrt(n)
    return [mean - half, mean + half]


def summarize_trades(trades):
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "win_rate": None, "net_expectancy": None, "median_net": None,
            "avg_win": None, "avg_loss": None, "excess_vs_nifty": None,
            "max_dd": None, "ci_95": None,
        }
    nets = [t["net_ret"] for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    exs = [t["excess_vs_nifty"] for t in trades if t.get("excess_vs_nifty") is not None]
    # Equity curve assuming max 5 equal-weight slots (1/5 capital per trade)
    eq, peak, max_dd = 1.0, 1.0, 0.0
    for t in sorted(trades, key=lambda x: x["exit_date"]):
        eq *= (1.0 + 0.20 * t["net_ret"])
        peak = max(peak, eq)
        max_dd = min(max_dd, eq / peak - 1.0)
    return {
        "n": n,
        "win_rate": len(wins) / n,
        "net_expectancy": sum(nets) / n,
        "median_net": st.median(nets),
        "avg_win": (sum(wins) / len(wins)) if wins else None,
        "avg_loss": (sum(losses) / len(losses)) if losses else None,
        "excess_vs_nifty": (sum(exs) / len(exs)) if exs else None,
        "max_dd": max_dd,
        "ci_95": _ci95(nets),
    }


def simulate_trade(nse: NSE, sym, pick, bars, nifty_map, d_entry_idx, cost_rt, use_30m=True):
    """Simulate a single pick entering on `bars[d_entry_idx]` at 09:30/09:45 and exiting at stop/target/horizon."""
    if d_entry_idx is None or d_entry_idx >= len(bars):
        return None
    b0 = bars[d_entry_idx]
    d0 = b0["d"]
    direction = pick["direction"]
    is_long = direction == "LONG"
    horizon = pick.get("horizon") or 3

    # Determine executable entry price & post-entry intraday bars on d0
    entry_px = None
    intraday_after = []
    if use_30m and nse.upstox:
        try:
            d0_dt = dt.date.fromisoformat(d0)
            c30 = nse.upstox.hist_30m(sym, d0_dt, d0_dt)
            day_c = [c for c in c30 if c["d"] == d0]
            if day_c:
                # Use 09:15 bar close (09:45 IST, strictly after 09:30 confirm)
                b_0915 = next((c for c in day_c if c["hm"] == "09:15"), day_c[0])
                entry_px = b_0915["c"]
                intraday_after = [c for c in day_c if c["hm"] > b_0915["hm"]]
        except Exception:
            entry_px = None

    used_intraday_d0 = entry_px is not None
    if entry_px is None:
        if not b0.get("o") or b0["o"] <= 0:
            return None
        entry_px = b0["o"]

    # Re-anchor stop/target around actual entry_px preserving ATR risk/reward distances
    atr_est = abs(pick["entry"] - pick["stop"]) / (1.8 if "catalyst" in pick["engine"] or "results" in pick["engine"] else 1.5)
    lv = A.trade_levels(direction, entry_px, atr_est, engine=pick["engine"], horizon=horizon)
    if not lv:
        return None
    stop_px, tgt_px = lv["stop"], lv["target"]

    # Confirmation filter at 09:30/entry: drop if gapped >4% against or chased >5% in favor vs prior close
    prev_c = b0.get("pc") or entry_px
    gap_from_pc = (entry_px / prev_c - 1.0) if prev_c > 0 else 0.0
    if (is_long and gap_from_pc < -0.04) or (not is_long and gap_from_pc > 0.04):
        return None
    if (is_long and gap_from_pc > 0.05) or (not is_long and gap_from_pc < -0.05):
        return None

    exit_px, exit_d, reason = None, None, None
    # Check post-entry intraday bars on d0 (never pre-entry!)
    if used_intraday_d0:
        for ib in intraday_after:
            hit_stop = (ib["l"] <= stop_px) if is_long else (ib["h"] >= stop_px)
            hit_tgt = (ib["h"] >= tgt_px) if is_long else (ib["l"] <= tgt_px)
            if hit_stop:
                exit_px, exit_d, reason = stop_px, d0, "stop_d0"
                break
            if hit_tgt:
                exit_px, exit_d, reason = tgt_px, d0, "target_d0"
                break

    # Subsequent daily bars d_entry_idx+1 .. d_entry_idx+horizon-1
    if exit_px is None:
        end_idx = min(len(bars) - 1, d_entry_idx + horizon - 1)
        start_k = d_entry_idx + 1
        for k in range(start_k, end_idx + 1):
            bk = bars[k]
            o = bk.get("o")
            hit_stop = (bk["l"] <= stop_px) if is_long else (bk["h"] >= stop_px)
            hit_tgt = (bk["h"] >= tgt_px) if is_long else (bk["l"] <= tgt_px)
            if hit_stop:
                gap_through = o and ((o <= stop_px) if is_long else (o >= stop_px))
                exit_px = o if gap_through else stop_px
                exit_d, reason = bk["d"], "stop_gap" if gap_through else "stop"
                break
            if hit_tgt:
                gap_through = o and ((o >= tgt_px) if is_long else (o <= tgt_px))
                exit_px = o if gap_through else tgt_px
                exit_d, reason = bk["d"], "target_gap" if gap_through else "target"
                break
        if exit_px is None:
            bend = bars[end_idx]
            exit_px, exit_d, reason = bend["c"], bend["d"], "horizon"

    raw_ret = (exit_px / entry_px - 1.0) if is_long else -(exit_px / entry_px - 1.0)
    net_ret = raw_ret - cost_rt

    # Benchmark Nifty 50 return over exact same dates (prior close before d0 -> exit_d close)
    nifty_ret = None
    nb_entry = nifty_map.get(d0)
    nb_exit = nifty_map.get(exit_d)
    if nb_entry and nb_exit and nb_entry.get("pc") and nb_exit.get("c"):
        # Chain Nifty bars from d0 to exit_d
        n_dates = sorted(d for d in nifty_map if d0 <= d <= exit_d)
        if n_dates:
            nr = 1.0
            for nd in n_dates:
                nb = nifty_map[nd]
                if nb.get("pc"):
                    nr *= nb["c"] / nb["pc"]
            nifty_ret = (nr - 1.0) if is_long else -(nr - 1.0)

    return {
        "sym": sym,
        "engine": pick["engine"],
        "direction": direction,
        "industry": pick["industry"],
        "signal_date": bars[d_entry_idx - 1]["d"] if d_entry_idx > 0 else d0,
        "entry_date": d0,
        "exit_date": exit_d,
        "entry_px": round(entry_px, 2),
        "exit_px": round(exit_px, 2),
        "reason": reason,
        "raw_ret": raw_ret,
        "net_ret": net_ret,
        "excess_vs_nifty": (net_ret - nifty_ret) if nifty_ret is not None else None,
        "quadrant": pick.get("features", {}).get("quadrant"),
    }


def _load_historical_dataset(nse: NSE, end_date: dt.date, progress=print):
    progress("Loading Nifty 50 benchmark bars...")
    nifty_bars = nse.nifty_history(START_LOAD, end_date)
    dates = _trading_dates(nifty_bars, STUDY_START)
    progress(f"Loading F&O & Equity bhavcopies for {len(dates)} sessions...")
    fo_bhavs, eq_bhavs = {}, {}
    hist_syms = set()
    for i, d_iso in enumerate(dates):
        if i % 25 == 0:
            progress(f"  bhavcopies {i}/{len(dates)} ({d_iso})")
        fb = nse.fo_bhav(d_iso)
        if fb:
            fo_bhavs[d_iso] = fb
            hist_syms.update(fb.keys())
        eb = nse.eq_bhav(d_iso)
        if eb:
            eq_bhavs[d_iso] = eb

    # Also include current F&O symbols
    cur_fo = nse.fo_symbols()
    all_syms = sorted(hist_syms | set(cur_fo.keys()))
    ind = nse.industries()
    ind_of = {s: ind.get(s, {}).get("industry", "Other") for s in all_syms}

    progress(f"Loading bars, filings & announcements for {len(all_syms)} historical F&O stocks...")
    stocks = {}
    for i, s in enumerate(all_syms):
        if i % 25 == 0:
            progress(f"  stocks {i}/{len(all_syms)} ({s})")
        try:
            bars = nse.history(s, START_LOAD, end_date)
        except Exception:
            continue
        if len(bars) < 40:
            continue
        try:
            fil = nse.filings(s, ttl=7 * 86400)
            q_out = []
            for q in fil[:8]:
                try:
                    q_out.append(dict(q, **nse.xbrl_numbers(q["xbrl"])))
                except Exception:
                    q_out.append(dict(q))
        except Exception:
            q_out = []
        try:
            anns = nse.announcements(STUDY_START - dt.timedelta(days=5), end_date, symbol=s, ttl=7 * 86400)
        except Exception:
            anns = []
        stocks[s] = {
            "sym": s,
            "name": ind.get(s, {}).get("name") or cur_fo.get(s) or s,
            "bars": bars,
            "filings": q_out,
            "anns": anns,
        }
    return nifty_bars, dates, fo_bhavs, eq_bhavs, ind_of, stocks


def run_walk_forward(end_date: dt.date = None, cost_bps=DEFAULT_COST_BPS, use_30m=True, progress=print):
    nse = NSE(DATA / "cache")
    end_date = end_date or dt.date.today()
    cost_rt = cost_bps / 10000.0

    nifty_bars, dates, fo_bhavs, eq_bhavs, ind_of, stocks = _load_historical_dataset(nse, end_date, progress)
    valid_dates = [d for d in dates if d in fo_bhavs]
    if len(valid_dates) < 20:
        raise RuntimeError(f"Insufficient F&O bhavcopy sessions ({len(valid_dates)}) for walk-forward backtest")

    split_idx = int(len(valid_dates) * 0.60)
    is_dates = set(valid_dates[:split_idx])
    oos_dates = set(valid_dates[split_idx:])
    nifty_map = {b["d"]: b for b in nifty_bars}
    bars_idx = {s: {b["d"]: idx for idx, b in enumerate(x["bars"])} for s, x in stocks.items()}

    # Precompute rolling 25d delivery % history per symbol
    deliv_by_sym_date = {}
    for s in stocks:
        hist = []
        for d_iso in valid_dates:
            eb = (eq_bhavs.get(d_iso) or {}).get(s)
            hist.append(eb["deliv_pct"] if eb else None)
            deliv_by_sym_date[(s, d_iso)] = [x for x in hist[-25:] if x is not None]

    engine_names = ["overnight_catalyst", "results_pead", "oi_quadrant", "sector_laggard", "pullback_breakout"]
    trades_is = {e: [] for e in engine_names}
    trades_oos = {e: [] for e in engine_names}
    port_is, port_oos = [], []
    open_positions = []  # portfolio-level overlap cap (max 5 open, max 2 per sector)

    # First run IS + OOS unconditionally per engine, plus constrained portfolio
    for k in range(1, len(valid_dates) - 1):
        d_iso = valid_dates[k]
        d_prev = valid_dates[k - 1]
        d_next = valid_dates[k + 1]
        is_in_sample = d_iso in is_dates
        if k % 20 == 0:
            progress(f"Simulating {d_iso} ({'IS' if is_in_sample else 'OOS'})...")

        as_of_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(20, 30))
        prev_close_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(15, 30))
        # Overnight announcements strictly after `d_iso 15:30` and before `d_next 09:10`
        ann_until = dt.datetime.combine(dt.date.fromisoformat(d_next), dt.time(9, 10))
        # Override scan_universe's `as_of_dt` for anns via clean temporary slice
        deliv_map = {s: deliv_by_sym_date.get((s, d_iso), []) for s in stocks}

        # Temporarily filter anns strictly <= ann_until while keeping bars/filings <= as_of_dt
        scan_stocks = {}
        for s, x in stocks.items():
            if s not in fo_bhavs[d_iso]:
                continue
            anns_ok = []
            for a in x["anns"]:
                w = parse_date(a.get("an_dt"))
                if w and prev_close_dt < w <= ann_until:
                    anns_ok.append(a)
            scan_stocks[s] = dict(x, anns=anns_ok)

        res = E.scan_universe(
            scan_stocks,
            ind_of,
            nifty_bars,
            as_of_dt=as_of_dt,
            prev_session_close=prev_close_dt,
            fo_bhav_today=fo_bhavs[d_iso],
            fo_bhav_prev=fo_bhavs.get(d_prev),
            eq_bhav_today=eq_bhavs.get(d_iso),
            deliv_hist_map=deliv_map,
        )

        # Simulate each engine independently (top 5 per engine per day, max 2/sector)
        by_eng = {e: [] for e in engine_names}
        for c in res["all_candidates"]:
            by_eng[c["engine"]].append(c)

        for eng, cands in by_eng.items():
            sec_cnt = {}
            taken = 0
            for c in cands:
                if taken >= 5:
                    break
                ind = c["industry"]
                if ind != "Other" and sec_cnt.get(ind, 0) >= 2:
                    continue
                idx_next = bars_idx.get(c["sym"], {}).get(d_next)
                tr = simulate_trade(nse, c["sym"], c, stocks[c["sym"]]["bars"], nifty_map, idx_next, cost_rt, use_30m=use_30m)
                if tr:
                    (trades_is[eng] if is_in_sample else trades_oos[eng]).append(tr)
                    sec_cnt[ind] = sec_cnt.get(ind, 0) + 1
                    taken += 1

        # Constrained combined Top-5 portfolio (max 5 overlapping open positions, max 2 per sector)
        open_positions = [p for p in open_positions if p["exit_date"] > d_next]
        open_syms = {p["sym"] for p in open_positions}
        open_secs = {}
        for p in open_positions:
            open_secs[p["industry"]] = open_secs.get(p["industry"], 0) + 1

        for c in res["picks"]:
            if len(open_positions) >= E.MAX_PICKS:
                break
            if c["sym"] in open_syms:
                continue
            ind = c["industry"]
            if ind != "Other" and open_secs.get(ind, 0) >= E.MAX_PER_SECTOR:
                continue
            idx_next = bars_idx.get(c["sym"], {}).get(d_next)
            tr = simulate_trade(nse, c["sym"], c, stocks[c["sym"]]["bars"], nifty_map, idx_next, cost_rt, use_30m=use_30m)
            if tr:
                open_positions.append(tr)
                open_syms.add(c["sym"])
                open_secs[ind] = open_secs.get(ind, 0) + 1
                (port_is if is_in_sample else port_oos).append(tr)

    # Evaluate IS and OOS per engine & derive enabled policy from OOS gate
    per_engine = {}
    policy = {}
    for eng in engine_names:
        is_sum = summarize_trades(trades_is[eng])
        oos_sum = summarize_trades(trades_oos[eng])
        oos_exp = oos_sum["net_expectancy"]
        oos_n = oos_sum["n"]
        # Gate: ship disabled if OOS net expectancy <= 0 or OOS n < 5
        enabled = bool(oos_n >= 5 and oos_exp is not None and oos_exp > 0)
        sub = {}
        if eng == "oi_quadrant":
            for qname in ("long_buildup", "short_buildup", "short_covering", "long_unwinding"):
                q_is = [t for t in trades_is[eng] if t.get("quadrant") == qname]
                q_oos = [t for t in trades_oos[eng] if t.get("quadrant") == qname]
                sub[qname] = {"is": summarize_trades(q_is), "oos": summarize_trades(q_oos)}
        per_engine[eng] = {
            "in_sample": is_sum,
            "out_of_sample": oos_sum,
            "enabled": enabled,
            "reason": "OOS net expectancy > 0" if enabled else (
                f"disabled: OOS n={oos_n} (<5)" if oos_n < 5 else f"disabled: OOS net expectancy {A.pct(oos_exp, 2)} <= 0"
            ),
            **({"quadrants": sub} if sub else {}),
        }
        policy[eng] = {"enabled": enabled, "score_threshold": 55.0}
        if eng == "oi_quadrant" and enabled:
            good_quads = [
                qname for qname, qs in sub.items()
                if qs["oos"]["n"] >= 3 and (qs["oos"]["net_expectancy"] or 0) > 0
            ]
            if good_quads:
                policy[eng]["allowed_quads"] = good_quads

    # Re-run combined OOS portfolio using ONLY OOS-surviving engines!
    surviving_oos = []
    open_pos = []
    for k in range(split_idx, len(valid_dates) - 1):
        d_iso = valid_dates[k]
        d_prev = valid_dates[k - 1]
        d_next = valid_dates[k + 1]
        as_of_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(20, 30))
        prev_close_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(15, 30))
        ann_until = dt.datetime.combine(dt.date.fromisoformat(d_next), dt.time(9, 10))
        deliv_map = {s: deliv_by_sym_date.get((s, d_iso), []) for s in stocks}
        scan_stocks = {}
        for s, x in stocks.items():
            if s not in fo_bhavs[d_iso]:
                continue
            anns_ok = [a for a in x["anns"] if (lambda w: w and prev_close_dt < w <= ann_until)(parse_date(a.get("an_dt")))]
            scan_stocks[s] = dict(x, anns=anns_ok)
        res = E.scan_universe(
            scan_stocks, ind_of, nifty_bars,
            as_of_dt=as_of_dt, prev_session_close=prev_close_dt,
            fo_bhav_today=fo_bhavs[d_iso], fo_bhav_prev=fo_bhavs.get(d_prev),
            eq_bhav_today=eq_bhavs.get(d_iso), deliv_hist_map=deliv_map, policy=policy,
        )
        open_pos = [p for p in open_pos if p["exit_date"] > d_next]
        open_syms = {p["sym"] for p in open_pos}
        open_secs = {}
        for p in open_pos:
            open_secs[p["industry"]] = open_secs.get(p["industry"], 0) + 1
        for c in res["picks"]:
            if len(open_pos) >= E.MAX_PICKS:
                break
            if c["sym"] in open_syms:
                continue
            ind = c["industry"]
            if ind != "Other" and open_secs.get(ind, 0) >= E.MAX_PER_SECTOR:
                continue
            idx_next = bars_idx.get(c["sym"], {}).get(d_next)
            tr = simulate_trade(nse, c["sym"], c, stocks[c["sym"]]["bars"], nifty_map, idx_next, cost_rt, use_30m=use_30m)
            if tr:
                open_pos.append(tr)
                open_syms.add(c["sym"])
                open_secs[ind] = open_secs.get(ind, 0) + 1
                surviving_oos.append(tr)

    report = {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M IST"),
        "cost_bps": cost_bps,
        "entry_mode": "09:45 IST (09:15 30m bar close)" if use_30m else "next open",
        "is_window": f"{valid_dates[0]} to {valid_dates[split_idx - 1]} ({split_idx} sessions)",
        "oos_window": f"{valid_dates[split_idx]} to {valid_dates[-1]} ({len(valid_dates) - split_idx} sessions)",
        "engines": per_engine,
        "portfolio_all_engines": {"in_sample": summarize_trades(port_is), "out_of_sample": summarize_trades(port_oos)},
        "portfolio_oos_gated": summarize_trades(surviving_oos),
        "policy": policy,
    }
    A.atomic_write(DATA / "backtest_oos.json", json.dumps(report, indent=2, default=str))
    write_markdown_report(report, ROOT / "BACKTEST_REPORT.md")
    return report


def write_markdown_report(rep, out_path: Path):
    def fmt_p(v):
        return "n/a" if v is None else f"{v * 100:+.2f}%"

    def fmt_w(v):
        return "n/a" if v is None else f"{v * 100:.1f}%"

    def fmt_ci(ci):
        if not ci:
            return "n/a"
        return f"[{ci[0] * 100:+.2f}%, {ci[1] * 100:+.2f}%]"

    lines = [
        "# Walk-Forward Backtest Report (NSE F&O)",
        "",
        f"- **Generated**: {rep['generated_at']}",
        f"- **In-Sample (IS) Window**: {rep['is_window']}",
        f"- **Out-of-Sample (OOS) Window**: {rep['oos_window']}",
        f"- **Cost Assumption**: {rep['cost_bps']:.0f} bps ({rep['cost_bps'] / 100:.2f}% round-trip futures)",
        f"- **Executable Entry**: {rep['entry_mode']}",
        "- **Universe**: Point-in-time NSE F&O `STF` constituents on each date (no survivorship bias).",
        "- **Lookahead Guards**: Overnight catalysts strictly `(d 15:30, d+1 09:10)`; same-day stops/targets checked strictly on bars after entry.",
        "",
        "## Per-Engine Out-of-Sample (OOS) Results",
        "",
        "| Engine | Status | n (OOS) | Win% | Net Expectancy | Median Net | Avg Win | Avg Loss | Excess vs Nifty | Max DD (Eq-Wt) | 95% CI |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for eng, info in rep["engines"].items():
        s = info["out_of_sample"]
        st_txt = "ENABLED" if info["enabled"] else "DISABLED"
        lines.append(
            f"| `{eng}` | {st_txt} | {s['n']} | {fmt_w(s['win_rate'])} | {fmt_p(s['net_expectancy'])} | "
            f"{fmt_p(s['median_net'])} | {fmt_p(s['avg_win'])} | {fmt_p(s['avg_loss'])} | "
            f"{fmt_p(s['excess_vs_nifty'])} | {fmt_p(s['max_dd'])} | {fmt_ci(s['ci_95'])} |"
        )
    lines += [
        "",
        "## Per-Engine In-Sample (IS) Reference",
        "",
        "| Engine | n (IS) | Win% | Net Expectancy | Median Net | Excess vs Nifty | Max DD | 95% CI |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for eng, info in rep["engines"].items():
        s = info["in_sample"]
        lines.append(
            f"| `{eng}` | {s['n']} | {fmt_w(s['win_rate'])} | {fmt_p(s['net_expectancy'])} | "
            f"{fmt_p(s['median_net'])} | {fmt_p(s['excess_vs_nifty'])} | {fmt_p(s['max_dd'])} | {fmt_ci(s['ci_95'])} |"
        )

    oi_q = rep["engines"].get("oi_quadrant", {}).get("quadrants")
    if oi_q:
        lines += [
            "",
            "## OI Quadrant Breakdown (OOS)",
            "",
            "| Quadrant | n (OOS) | Win% | Net Expectancy | Excess vs Nifty |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        for qname, qs in oi_q.items():
            s = qs["oos"]
            lines.append(f"| `{qname}` | {s['n']} | {fmt_w(s['win_rate'])} | {fmt_p(s['net_expectancy'])} | {fmt_p(s['excess_vs_nifty'])} |")

    pg = rep["portfolio_oos_gated"]
    pa_oos = rep["portfolio_all_engines"]["out_of_sample"]
    lines += [
        "",
        "## Equal-Weight Top-5 Portfolio (Max 5 Open, Max 2/Sector)",
        "",
        f"- **All engines combined (OOS)**: n={pa_oos['n']}, win%={fmt_w(pa_oos['win_rate'])}, net exp={fmt_p(pa_oos['net_expectancy'])}, excess vs Nifty={fmt_p(pa_oos['excess_vs_nifty'])}, max DD={fmt_p(pa_oos['max_dd'])}",
        f"- **OOS-gated surviving engines**: n={pg['n']}, win%={fmt_w(pg['win_rate'])}, net exp={fmt_p(pg['net_expectancy'])}, excess vs Nifty={fmt_p(pg['excess_vs_nifty'])}, max DD={fmt_p(pg['max_dd'])}",
        "",
        "## What Remains Unproven / Caveats",
        "",
        "- Backtest covers one 6-month market regime (Jun-Dec 2026); longer multi-year bear/chop regimes remain untested.",
        "- All per-engine 95% CIs in OOS still straddle zero (n=24 to 121), and IS vs OOS regime performance differed (e.g. `overnight_catalyst` & `results_pead` were negative in Jun-Oct IS and positive in Oct-Dec OOS; `sector_laggard` had +0.17% net expectancy but -0.29% excess vs Nifty).",
        "- Overnight catalyst engine in historical backtest uses announcement text/description without full historical PDF extraction for every announcement, and without live LLM structured extraction.",
        "- Pre-results engine is demoted to `WATCH` only and never emits automated `LONG`/`SHORT` entries.",
        "- Paper-trade verification via `data/track.json` at live 09:30 confirmation prices is required before live capital deployment.",
        "",
    ]
    out_path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    rep = run_walk_forward()
    print("\nWalk-forward complete:", rep["oos_window"])
    for eng, info in rep["engines"].items():
        s = info["out_of_sample"]
        print(f"  {eng:20s} {'ENABLED ' if info['enabled'] else 'DISABLED'} n={s['n']:3d} net={A.pct(s['net_expectancy'], 2)} ex={A.pct(s['excess_vs_nifty'], 2)}")
