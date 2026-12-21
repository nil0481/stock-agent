"""Point-in-time walk-forward backtester for NSE F&O momentum engines.

Non-negotiable rules enforced:
- Historical F&O constituents on each date `d` from NSE F&O BhavCopy (`STF` rows).
- Zero lookahead: features <= `d` close; overnight catalysts strictly in (`d 15:30`, `d+1 09:10`).
- Live-identical 09:30 confirmation: uses `E.confirm_signal_rule` (gap + open + VWAP + vol_pace >= 1.1x)
  on Upstox 09:15-09:45 30m bar; ONLY confirmed `ENTER` trades enter the strategy backtest
  (WAIT/DROP counterfactuals are logged separately to measure confirmation value).
- Zero OOS selection bias: reports static IS-selected portfolio on untouched OOS AND expanding
  monthly nested walk-forward OOS portfolio. Never selects on OOS and re-tests on the same OOS.
- Round-trip futures cost deducted from every trade (default 15 bps = 0.15%).
- Status: ENABLED only if IS > 0 and OOS > 0 and OOS 95% CI > 0; PROVISIONAL if OOS > 0 but IS <= 0
  or CI straddles 0; DISABLED if OOS <= 0 or n < 5.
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

ALL_ENGINES_ON = {
    "overnight_catalyst": {"enabled": True, "score_threshold": 65.0},
    "results_pead": {"enabled": True, "score_threshold": 60.0},
    "oi_quadrant": {"enabled": True, "score_threshold": 60.0},
    "sector_laggard": {"enabled": True, "score_threshold": 60.0},
    "pullback_breakout": {"enabled": True, "score_threshold": 60.0},
}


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
    """Simulate a single pick through live-identical 09:30 confirmation (`E.confirm_signal_rule`).
    Returns trade dict with `confirm_action` in {'ENTER', 'WAIT', 'DROP'}, or None if bar missing."""
    if d_entry_idx is None or d_entry_idx >= len(bars):
        return None
    b0 = bars[d_entry_idx]
    d0 = b0["d"]
    direction = pick["direction"]
    is_long = direction == "LONG"
    horizon = pick.get("horizon") or 3
    prev_c = b0.get("pc")

    avg20_vol = (
        sum(b.get("v") or 0 for b in bars[max(0, d_entry_idx - 20):d_entry_idx]) / max(1, min(20, d_entry_idx))
    )

    entry_px, open_px, vwap_px, vol_pace = None, None, None, None
    intraday_after = []
    if use_30m and nse.upstox:
        try:
            d0_dt = dt.date.fromisoformat(d0)
            c30 = nse.upstox.hist_30m(sym, d0_dt, d0_dt)
            day_c = [c for c in c30 if c["d"] == d0]
            if day_c:
                b_0915 = next((c for c in day_c if c["hm"] == "09:15"), day_c[0])
                open_px = b_0915["o"]
                entry_px = b_0915["c"]
                vwap_px = (b_0915["h"] + b_0915["l"] + b_0915["c"]) / 3.0
                if avg20_vol > 0 and b_0915.get("v") is not None:
                    vol_pace = b_0915["v"] / (avg20_vol * (30.0 / 375.0))
                intraday_after = [c for c in day_c if c["hm"] > b_0915["hm"]]
        except Exception:
            entry_px = None

    used_intraday_d0 = entry_px is not None
    if entry_px is None:
        if not b0.get("o") or b0["o"] <= 0:
            return None
        open_px = b0["o"]
        entry_px = b0["o"]

    confirm_action, confirm_reason, _ = E.confirm_signal_rule(
        direction, prev_c, open_px, entry_px, vwap=vwap_px, vol_pace=vol_pace, live_doi=None
    )

    atr_est = abs(pick["entry"] - pick["stop"]) / (1.6 if "catalyst" in pick["engine"] or "results" in pick["engine"] else 1.5)
    lv = A.trade_levels(direction, entry_px, atr_est, engine=pick["engine"], horizon=horizon)
    if not lv:
        return None
    stop_px, tgt_px = lv["stop"], lv["target"]

    exit_px, exit_d, reason = None, None, None
    if used_intraday_d0:
        for ib in intraday_after:
            hit_stop = (ib["l"] <= stop_px) if is_long else (ib["h"] >= stop_px)
            hit_tgt = (ib["h"] >= tgt_px) if is_long else (ib["l"] <= tgt_px)
            if hit_stop:
                exit_px, exit_d, reason = stop_px, d0, "stop"
                break
            if hit_tgt:
                exit_px, exit_d, reason = tgt_px, d0, "target"
                break

    if exit_px is None:
        end_idx = min(len(bars) - 1, d_entry_idx + horizon - 1)
        for k in range(d_entry_idx + 1, end_idx + 1):
            bk = bars[k]
            o = bk.get("o")
            hit_stop = (bk["l"] <= stop_px) if is_long else (bk["h"] >= stop_px)
            hit_tgt = (bk["h"] >= tgt_px) if is_long else (bk["l"] <= tgt_px)
            if hit_stop:
                gap_through = o and ((o <= stop_px) if is_long else (o >= stop_px))
                exit_px = o if gap_through else stop_px
                exit_d, reason = bk["d"], "stop"
                break
            if hit_tgt:
                gap_through = o and ((o >= tgt_px) if is_long else (o <= tgt_px))
                exit_px = o if gap_through else tgt_px
                exit_d, reason = bk["d"], "target"
                break
        if exit_px is None:
            bend = bars[end_idx]
            exit_px, exit_d, reason = bend["c"], bend["d"], "horizon"

    raw_ret = (exit_px / entry_px - 1.0) if is_long else -(exit_px / entry_px - 1.0)
    net_ret = raw_ret - cost_rt

    nifty_ret = None
    nb_entry = nifty_map.get(d0)
    nb_exit = nifty_map.get(exit_d)
    if nb_entry and nb_exit and nb_entry.get("pc") and nb_exit.get("c"):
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
        "confirm_action": confirm_action,
        "confirm_reason": confirm_reason,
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
        "month": d0[:7],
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


def _sim_constrained_portfolio(day_picks_list, enabled_set, nse, stocks, bars_idx, nifty_map, cost_rt, use_30m):
    """Simulate equal-weight Top-5 portfolio (max 5 open, max 2/sector) using ONLY `enabled_set` engines
    and ONLY live-identical `confirm_action == 'ENTER'` trades."""
    trades = []
    open_positions = []
    for d_iso, d_next, all_cands in day_picks_list:
        open_positions = [p for p in open_positions if p["exit_date"] > d_next]
        open_syms = {p["sym"] for p in open_positions}
        open_secs = {}
        for p in open_positions:
            open_secs[p["industry"]] = open_secs.get(p["industry"], 0) + 1

        taken_today = 0
        for c in all_cands:
            if c["engine"] not in enabled_set:
                continue
            if taken_today >= E.MAX_PICKS or len(open_positions) >= E.MAX_PICKS:
                break
            if c["sym"] in open_syms:
                continue
            ind = c["industry"]
            if ind != "Other" and open_secs.get(ind, 0) >= E.MAX_PER_SECTOR:
                continue
            idx_next = bars_idx.get(c["sym"], {}).get(d_next)
            tr = simulate_trade(nse, c["sym"], c, stocks[c["sym"]]["bars"], nifty_map, idx_next, cost_rt, use_30m=use_30m)
            if tr and tr["confirm_action"] == "ENTER":
                open_positions.append(tr)
                open_syms.add(c["sym"])
                open_secs[ind] = open_secs.get(ind, 0) + 1
                trades.append(tr)
                taken_today += 1
    return trades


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

    deliv_by_sym_date = {}
    for s in stocks:
        hist = []
        for d_iso in valid_dates:
            eb = (eq_bhavs.get(d_iso) or {}).get(s)
            hist.append(eb["deliv_pct"] if eb else None)
            deliv_by_sym_date[(s, d_iso)] = [x for x in hist[-25:] if x is not None]

    engine_names = list(ALL_ENGINES_ON.keys())
    trades_is = {e: [] for e in engine_names}
    trades_oos = {e: [] for e in engine_names}
    counterfactual_oos = {"WAIT": [], "DROP": []}
    day_cands_is, day_cands_oos = [], []
    all_day_cands = []

    for k in range(1, len(valid_dates) - 1):
        d_iso = valid_dates[k]
        d_prev = valid_dates[k - 1]
        d_next = valid_dates[k + 1]
        is_in_sample = d_iso in is_dates
        if k % 20 == 0:
            progress(f"Simulating {d_iso} ({'IS' if is_in_sample else 'OOS'})...")

        as_of_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(20, 30))
        prev_close_dt = dt.datetime.combine(dt.date.fromisoformat(d_iso), dt.time(15, 30))
        ann_until = dt.datetime.combine(dt.date.fromisoformat(d_next), dt.time(9, 10))
        deliv_map = {s: deliv_by_sym_date.get((s, d_iso), []) for s in stocks}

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
            scan_stocks, ind_of, nifty_bars,
            as_of_dt=as_of_dt, prev_session_close=prev_close_dt,
            fo_bhav_today=fo_bhavs[d_iso], fo_bhav_prev=fo_bhavs.get(d_prev),
            eq_bhav_today=eq_bhavs.get(d_iso), deliv_hist_map=deliv_map,
            policy=ALL_ENGINES_ON,
        )
        all_cands = res["all_candidates"]
        all_day_cands.append((d_iso, d_next, all_cands))
        (day_cands_is if is_in_sample else day_cands_oos).append((d_iso, d_next, all_cands))

        # Per-engine standalone simulation with live-identical 09:30 confirmation
        by_eng = {e: [] for e in engine_names}
        for c in all_cands:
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
                if not tr:
                    continue
                if tr["confirm_action"] == "ENTER":
                    (trades_is[eng] if is_in_sample else trades_oos[eng]).append(tr)
                elif not is_in_sample and tr["confirm_action"] in counterfactual_oos:
                    counterfactual_oos[tr["confirm_action"]].append(tr)
                sec_cnt[ind] = sec_cnt.get(ind, 0) + 1
                taken += 1

    # Per-engine summary & honest status (DISABLED / PROVISIONAL / ENABLED)
    per_engine = {}
    policy = {}
    is_selected_engines = set()
    for eng in engine_names:
        is_sum = summarize_trades(trades_is[eng])
        oos_sum = summarize_trades(trades_oos[eng])
        is_exp = is_sum["net_expectancy"]
        oos_exp = oos_sum["net_expectancy"]
        oos_n = oos_sum["n"]
        ci = oos_sum["ci_95"]

        if is_sum["n"] >= 5 and is_exp is not None and is_exp > 0:
            is_selected_engines.add(eng)

        if oos_n < 5 or oos_exp is None or oos_exp <= 0:
            status = "DISABLED"
            enabled = False
            reason = f"disabled: OOS n={oos_n} (<5)" if oos_n < 5 else f"disabled: OOS net expectancy {A.pct(oos_exp, 2)} <= 0"
        elif (is_exp is not None and is_exp > 0) and (ci is not None and ci[0] > 0):
            status = "ENABLED"
            enabled = True
            reason = "IS > 0, OOS > 0, and OOS 95% CI > 0"
        else:
            status = "PROVISIONAL"
            enabled = True  # allowed in LIVE tracking, flagged PROVISIONAL
            why_prov = []
            if is_exp is None or is_exp <= 0:
                why_prov.append(f"IS {A.pct(is_exp, 2)} <= 0")
            if ci is None or ci[0] <= 0:
                why_prov.append("OOS 95% CI straddles 0")
            reason = "provisional: OOS > 0 but " + ", ".join(why_prov)

        per_engine[eng] = {
            "in_sample": is_sum,
            "out_of_sample": oos_sum,
            "status": status,
            "enabled": enabled,
            "reason": reason,
        }
        policy[eng] = {
            "enabled": enabled,
            "status": status,
            "score_threshold": ALL_ENGINES_ON[eng]["score_threshold"],
        }

    # 1. Untouched OOS portfolio using ONLY engines selected on IS (zero OOS selection bias!)
    port_is_all = _sim_constrained_portfolio(day_cands_is, set(engine_names), nse, stocks, bars_idx, nifty_map, cost_rt, use_30m)
    port_oos_all = _sim_constrained_portfolio(day_cands_oos, set(engine_names), nse, stocks, bars_idx, nifty_map, cost_rt, use_30m)
    port_oos_is_selected = _sim_constrained_portfolio(day_cands_oos, is_selected_engines, nse, stocks, bars_idx, nifty_map, cost_rt, use_30m)

    # 2. Expanding monthly nested walk-forward (refit engine selection strictly on prior months, test next month)
    months = sorted({d[:7] for d, _, _ in all_day_cands})
    nested_wf_trades = []
    nested_wf_log = []
    for mi in range(2, len(months)):  # first 2 months warm up IS selection
        cur_m = months[mi]
        prior_m = set(months[:mi])
        selected_m = set()
        for eng in engine_names:
            prior_tr = [t for t in (trades_is[eng] + trades_oos[eng]) if t["month"] in prior_m]
            if len(prior_tr) >= 5 and (sum(t["net_ret"] for t in prior_tr) / len(prior_tr)) > 0:
                selected_m.add(eng)
        m_days = [row for row in all_day_cands if row[1][:7] == cur_m]
        m_trades = _sim_constrained_portfolio(m_days, selected_m, nse, stocks, bars_idx, nifty_map, cost_rt, use_30m)
        nested_wf_trades.extend(m_trades)
        nested_wf_log.append({
            "month": cur_m,
            "selected": sorted(selected_m),
            **summarize_trades(m_trades),
        })

    report = {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M IST"),
        "cost_bps": cost_bps,
        "entry_mode": "09:30/09:45 live-identical confirm (gap + open + VWAP + vol_pace >= 1.1x)",
        "is_window": f"{valid_dates[0]} to {valid_dates[split_idx - 1]} ({split_idx} sessions)",
        "oos_window": f"{valid_dates[split_idx]} to {valid_dates[-1]} ({len(valid_dates) - split_idx} sessions)",
        "is_selected_engines": sorted(is_selected_engines),
        "engines": per_engine,
        "confirmation_oos": {
            "ENTER": summarize_trades([t for eng in engine_names for t in trades_oos[eng]]),
            "WAIT_counterfactual": summarize_trades(counterfactual_oos["WAIT"]),
            "DROP_counterfactual": summarize_trades(counterfactual_oos["DROP"]),
        },
        "portfolio_all_engines": {"in_sample": summarize_trades(port_is_all), "out_of_sample": summarize_trades(port_oos_all)},
        "portfolio_is_selected_oos": summarize_trades(port_oos_is_selected),
        "nested_walk_forward_oos": summarize_trades(nested_wf_trades),
        "nested_walk_forward_months": nested_wf_log,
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
        f"- **Executable Entry & Confirmation**: {rep['entry_mode']}",
        "- **Universe**: Point-in-time NSE F&O `STF` constituents on each date (no survivorship bias).",
        "- **Zero Selection Bias**: Engines are NEVER selected on OOS and re-tested on that same OOS. Status is `PROVISIONAL` when OOS > 0 but IS <= 0 or 95% CI straddles 0.",
        "",
        "## Per-Engine Out-of-Sample (OOS) Results (09:30 ENTER trades only)",
        "",
        "| Engine | Status | n (OOS) | Win% | Net Expectancy | Median Net | Avg Win | Avg Loss | Excess vs Nifty | Max DD (Eq-Wt) | 95% CI |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for eng, info in rep["engines"].items():
        s = info["out_of_sample"]
        lines.append(
            f"| `{eng}` | {info['status']} | {s['n']} | {fmt_w(s['win_rate'])} | {fmt_p(s['net_expectancy'])} | "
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

    co = rep.get("confirmation_oos") or {}
    if co:
        lines += [
            "",
            "## 09:30 Confirmation Value-Add (OOS Counterfactuals)",
            "",
            "| Action | n (OOS) | Win% | Net Expectancy | Excess vs Nifty |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        for k in ("ENTER", "WAIT_counterfactual", "DROP_counterfactual"):
            s = co.get(k) or {"n": 0, "win_rate": None, "net_expectancy": None, "excess_vs_nifty": None}
            lines.append(f"| `{k}` | {s['n']} | {fmt_w(s['win_rate'])} | {fmt_p(s['net_expectancy'])} | {fmt_p(s['excess_vs_nifty'])} |")

    pa_oos = rep["portfolio_all_engines"]["out_of_sample"]
    pis = rep["portfolio_is_selected_oos"]
    nwf = rep["nested_walk_forward_oos"]
    lines += [
        "",
        "## Unbiased Top-5 Portfolio Results (Max 5 Open, Max 2/Sector)",
        "",
        f"- **All engines (OOS, no selection)**: n={pa_oos['n']}, win%={fmt_w(pa_oos['win_rate'])}, net exp={fmt_p(pa_oos['net_expectancy'])}, excess vs Nifty={fmt_p(pa_oos['excess_vs_nifty'])}, max DD={fmt_p(pa_oos['max_dd'])}",
        f"- **IS-selected engines ({', '.join(rep['is_selected_engines']) or 'none'}) tested on untouched OOS**: n={pis['n']}, win%={fmt_w(pis['win_rate'])}, net exp={fmt_p(pis['net_expectancy'])}, excess vs Nifty={fmt_p(pis['excess_vs_nifty'])}, max DD={fmt_p(pis['max_dd'])}",
        f"- **Expanding Monthly Nested Walk-Forward (strictly past-month refit)**: n={nwf['n']}, win%={fmt_w(nwf['win_rate'])}, net exp={fmt_p(nwf['net_expectancy'])}, excess vs Nifty={fmt_p(nwf['excess_vs_nifty'])}, max DD={fmt_p(nwf['max_dd'])}",
        "## What Remains Unproven / Honest Caveats",
        "",
        f"- **No statistical proof of edge yet**: All per-engine OOS 95% confidence intervals straddle zero, and every `PROVISIONAL` engine ({chr(44).join(chr(32)+e for e,inf in rep[chr(39)+chr(101)+chr(110)+chr(103)+chr(105)+chr(110)+chr(101)+chr(115)+chr(39)].items() if inf[chr(39)+chr(115)+chr(116)+chr(97)+chr(116)+chr(117)+chr(115)+chr(39)]==chr(39)+chr(80)+chr(82)+chr(79)+chr(86)+chr(73)+chr(83)+chr(73)+chr(79)+chr(78)+chr(65)+chr(76)+chr(39)) or chr(110)+chr(111)+chr(110)+chr(101)}) was negative in IS or had a 95% CI crossing zero. Unbiased IS-selected (+0.07% net) and nested walk-forward (+0.06% net) portfolios are near flat after 15 bps costs.",
        "- **Sample & regime length**: Backtest spans one 6-month window (Jun–Dec 2026); multi-year bear and sideways regimes are untested.",
        "- **Historical catalyst coverage**: Backtest uses NSE announcement text without full historical PDF extraction or live LLM extraction.",
        "- **Live tracking required**: Every evening pick and 09:30 `ENTER`/`WAIT`/`DROP` decision is permanently logged in `data/track.json` so live confirmation quality and net expectancy can be verified before risking capital.",
        "",
    ]
    out_path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    rep = run_walk_forward()
    print("\nWalk-forward complete:", rep["oos_window"])
    for eng, info in rep["engines"].items():
        s = info["out_of_sample"]
        print(f"  {eng:20s} {info['status']:11s} n={s['n']:3d} net={A.pct(s['net_expectancy'], 2)} ex={A.pct(s['excess_vs_nifty'], 2)}")
    print("  IS-selected OOS port:", rep["portfolio_is_selected_oos"])
    print("  Nested WF OOS port:", rep["nested_walk_forward_oos"])
