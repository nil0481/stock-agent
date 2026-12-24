"""v3 Main pipeline for NSE F&O momentum radar (4 separate engines, LIVE signal tracking)."""
import io
import json
import os
import sys
import time
import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

for _pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    _pv = os.environ.get(_pk, "")
    if any(h in _pv.lower() for h in ("127.0.0.1:9", "localhost:9", "[::1]:9")):
        os.environ.pop(_pk, None)

import analysis as A
import engines as E
import llm
import movers
import telegram
from nse import NSE, parse_date

DATA = ROOT / "data"
OUT = DATA / "radar.json"
OOS_PATH = DATA / "backtest_oos.json"


def now_ist():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)


def slot_for(t: dt.time):
    if t < dt.time(8, 30):
        return "evening"
    if t < dt.time(9, 15):
        return "overnight"
    if t < dt.time(10, 30):
        return "confirm"
    if t < dt.time(14, 30):
        return "intraday"
    if t < dt.time(16, 0):
        return "btst"
    return "evening"


SLOT_LABEL = {
    "evening": "20:30 Evening Scan",
    "overnight": "08:45 Overnight Update",
    "confirm": "09:30 Confirmation",
    "intraday": "Manual Intraday Scan",
    "btst": "14:45 BTST Scan",
}


def session_for(now_dt: dt.datetime, holidays=None):
    """Return `(session_date, prev_trading_day)` for a timestamp `now_dt`."""
    hol = set(holidays or ())
    d = now_dt.date()
    t = now_dt.time()

    def _next_td(x):
        x = x + dt.timedelta(days=1)
        while x.weekday() >= 5 or x in hol:
            x += dt.timedelta(days=1)
        return x

    def _prev_td(x):
        x = x - dt.timedelta(days=1)
        while x.weekday() >= 5 or x in hol:
            x -= dt.timedelta(days=1)
        return x

    if t >= dt.time(16, 0) or d.weekday() >= 5 or d in hol:
        sess = _next_td(d)
        prev_d = d if (d.weekday() < 5 and d not in hol) else _prev_td(sess)
    else:
        sess = d
        prev_d = _prev_td(d)
    return sess, prev_d


def scheduled_slots_for_session(sess: dt.date, prev_d: dt.date, run_at=None):
    """Ordered list of `(slot_name, label_time, sched_dt)` for trading session `sess`."""
    raw = run_at if run_at is not None else os.getenv("DAILY_RUN_IST", "08:45,09:30,14:45,20:30")
    times = sorted(tuple(map(int, t.strip().split(":"))) for t in raw.split(",") if t.strip())
    rows = []
    for hh, mm in times:
        tm = dt.time(hh, mm)
        sname = slot_for(tm)
        if sname == "evening" and tm >= dt.time(16, 0):
            sdt = dt.datetime.combine(prev_d, tm)
        else:
            sdt = dt.datetime.combine(sess, tm)
        rows.append((sname, f"{hh:02d}:{mm:02d}", sdt))
    rows.sort(key=lambda x: x[2])
    return rows


def _parse_generated_at(txt):
    s = (txt or "").replace(" IST", "").strip()
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _evening_matches_session(ev, session_iso, prev_close_iso=None, holidays=None):
    """True if `evening_picks.json` belongs to `session_iso`, including pre-v3.2 late runs
    whose `as_of_close` lagged by 1 day so `for_session` was off while `generated_at` was post-16:00."""
    if not ev:
        return False
    if ev.get("for_session") == session_iso:
        return True
    if prev_close_iso and ev.get("as_of_close") == prev_close_iso:
        return True
    gdt = _parse_generated_at(ev.get("generated_at"))
    if gdt is not None:
        gsess, _ = session_for(gdt, holidays=holidays)
        if gsess.isoformat() == session_iso:
            return True
    return False


def load_slot_state(session_iso, holidays=None):
    """Load persisted slot execution state for `session_iso`, migrating from `evening_picks.json` if needed."""
    data = {"session": session_iso, "slots": {}}
    if movers.SLOT_STATE_FILE.exists():
        try:
            obj = json.loads(movers.SLOT_STATE_FILE.read_text())
            if obj.get("session") == session_iso and isinstance(obj.get("slots"), dict):
                data = {"session": session_iso, "slots": dict(obj["slots"])}
        except Exception:
            pass
    if "evening" not in data["slots"] and movers.EVENING_FILE.exists():
        try:
            ev = json.loads(movers.EVENING_FILE.read_text())
            sess_d = dt.date.fromisoformat(session_iso)
            _, prev_d = session_for(dt.datetime.combine(sess_d, dt.time(9, 0)), holidays=holidays)
            if _evening_matches_session(ev, session_iso, prev_close_iso=prev_d.isoformat(), holidays=holidays):
                data["slots"]["evening"] = {
                    "status": "done",
                    "ran_at": ev.get("generated_at") or "",
                    "trigger": "existing evening_picks",
                    "mode": "catchup" if ev.get("catch_up") else "auto",
                }
        except Exception:
            pass
    return data


def record_slot_done(session_iso, slot_name, ran_at, trigger="", mode="auto"):
    """Persist completion of `(session_iso, slot_name)` atomically on disk."""
    if slot_name not in ("evening", "overnight", "confirm", "btst"):
        return
    st_obj = load_slot_state(session_iso)
    st_obj["slots"][slot_name] = {
        "status": "done",
        "ran_at": ran_at,
        "trigger": trigger,
        "mode": mode,
    }
    A.atomic_write(movers.SLOT_STATE_FILE, json.dumps(st_obj, indent=2))


def session_slots_status(now_dt: dt.datetime, holidays=None, run_at=None):
    """Return UI/API summary of `(evening, overnight, confirm, btst)` statuses for current session."""
    if now_dt.tzinfo is not None:
        now_dt = now_dt.replace(tzinfo=None)
    sess, prev_d = session_for(now_dt, holidays=holidays)
    st_obj = load_slot_state(sess.isoformat())
    slots_done = st_obj.get("slots") or {}
    out = []
    for sname, hhmm, sdt in scheduled_slots_for_session(sess, prev_d, run_at=run_at):
        rec = slots_done.get(sname)
        if rec and rec.get("status") == "done":
            st_lbl = "done"
        elif now_dt >= sdt:
            st_lbl = "missed"
        else:
            st_lbl = "pending"
        out.append({
            "slot": sname,
            "time": hhmm,
            "scheduled_at": sdt.strftime("%Y-%m-%d %H:%M"),
            "status": st_lbl,
            "ran_at": (rec or {}).get("ran_at"),
            "mode": (rec or {}).get("mode"),
        })
    return {"session": sess.isoformat(), "slots": out}


def load_oos_policy():
    """Fail-closed OOS policy loader: if data/backtest_oos.json is missing/corrupt, backtested engines stay DISABLED/WATCH-BIAS."""
    if not OOS_PATH.exists():
        return dict(E.DEFAULT_ENGINE_POLICY), {}
    try:
        rep = json.loads(OOS_PATH.read_text())
        pol = rep.get("policy")
        if not isinstance(pol, dict) or not pol:
            return dict(E.DEFAULT_ENGINE_POLICY), {}
        safe_pol = {}
        for eng, default_cfg in E.DEFAULT_ENGINE_POLICY.items():
            cfg = pol.get(eng) or {}
            if eng == "brokerage_action":
                safe_pol[eng] = {"enabled": True, "status": "UNVALIDATED", "score_threshold": 55.0}
            elif eng == "pre_results_anticipation":
                safe_pol[eng] = {
                    "enabled": bool(cfg.get("enabled", False)),
                    "bias_only": bool(cfg.get("bias_only", True)),
                    "status": cfg.get("status") or "WATCH-BIAS",
                    "score_threshold": float(cfg.get("score_threshold", 30.0)),
                }
            else:
                st_val = cfg.get("status") or ("PROVISIONAL" if cfg.get("enabled") else "DISABLED")
                safe_pol[eng] = {
                    "enabled": bool(cfg.get("enabled", False)),
                    "status": st_val,
                    "score_threshold": float(cfg.get("score_threshold", default_cfg["score_threshold"])),
                }
        stats = {}
        for eng, info in (rep.get("engines") or {}).items():
            oos = info.get("out_of_sample") or {}
            is_ = info.get("in_sample") or {}
            stats[eng] = {
                "enabled": info.get("enabled", False),
                "status": info.get("status") or ("PROVISIONAL" if info.get("enabled") else "DISABLED"),
                "n_oos": oos.get("n", 0),
                "win_rate": oos.get("win_rate"),
                "net_expectancy": oos.get("net_expectancy"),
                "excess_vs_nifty": oos.get("excess_vs_nifty"),
                "max_gap_loss": oos.get("max_gap_loss"),
                "ci_95": oos.get("ci_95"),
                "n_is": is_.get("n", 0),
                "is_net_expectancy": is_.get("net_expectancy"),
            }
        return safe_pol, stats
    except Exception:
        return dict(E.DEFAULT_ENGINE_POLICY), {}


def _attach_engine_meta(picks, oos_stats, fo_bhav_today=None):
    paper = os.getenv("PAPER_TRADE", "0") == "1"
    for p in picks:
        st_ = oos_stats.get(p["engine"]) or {}
        p["engine_status"] = st_.get("status") or ("UNVALIDATED" if p["engine"] == "brokerage_action" else "WATCH-BIAS" if p.get("bias_only") else "DISABLED")
        p["engine_oos_n"] = st_.get("n_oos") or 0
        p["engine_oos_win"] = st_.get("win_rate")
        p["engine_oos_net"] = st_.get("net_expectancy")
        p["engine_oos_ci95"] = st_.get("ci_95")
        p["paper_trade"] = paper
        lot_size = p.get("lot_size") or ((fo_bhav_today or {}).get(p["sym"]) or {}).get("lot") or 0
        p["lot_size"] = lot_size
        if p.get("entry") and p.get("stop"):
            p.update(movers.compute_sizing(lot_size, p["entry"], p["stop"], half_risk=bool(p.get("half_risk_budget"))))
            if not p.get("action") and p.get("exceeds_budget"):
                p["over_budget_flag"] = True
    return picks


class Job:
    def __init__(self, progress=None, slot_override=None, late_run=False, catch_up=False, mark_slot_done=True, trigger_label=""):
        self.n = NSE(DATA / "cache")
        self.progress = progress or (lambda msg: print(msg, flush=True))
        self.now = now_ist()
        self.today = self.now.date()
        self.slot_override = slot_override
        self.late_run = bool(late_run)
        self.catch_up = bool(catch_up)
        self.mark_slot_done = bool(mark_slot_done)
        self.trigger_label = trigger_label
        self.notes = []
        self.stocks = {}
        self.ind_of = {}

    def pdf_text(self, url, max_pages=3):
        if not url or not url.lower().endswith(".pdf"):
            return ""
        key = "pdf:" + url
        v = self.n._cache_get(key, None)
        if v is not None:
            return v
        try:
            from pypdf import PdfReader
            b = self.n._fetch(url, as_json=False, timeout=60)
            if len(b) > 6_000_000:
                v = ""
            else:
                rd = PdfReader(io.BytesIO(b))
                v = " ".join((p.extract_text() or "") for p in rd.pages[:max_pages])
                v = " ".join(v.split())
                i = v.lower().find("sub")
                v = v[i:] if 0 <= i < 1500 else v
                v = v[:5000]
        except Exception:
            v = ""
        self.n._cache_put(key, v)
        return v

    def trading_days(self):
        try:
            data = self.n.get_json("https://www.nseindia.com/api/holiday-master?type=trading", 7 * 86400)
            hol = {parse_date(x.get("tradingDate")).date() for x in data.get("CM", []) if parse_date(x.get("tradingDate"))}
        except Exception:
            hol = set()
        self.holidays = hol

    def next_trading_day(self, d: dt.date):
        d = d + dt.timedelta(days=1)
        while d.weekday() >= 5 or d in self.holidays:
            d += dt.timedelta(days=1)
        return d

    def prev_trading_day(self, d: dt.date):
        d = d - dt.timedelta(days=1)
        while d.weekday() >= 5 or d in self.holidays:
            d -= dt.timedelta(days=1)
        return d

    def quarters_with_numbers(self, filings, k=6):
        out = []
        for q in filings[:k]:
            try:
                q = dict(q, **self.n.xbrl_numbers(q["xbrl"]))
            except Exception:
                q = dict(q)
            out.append(q)
        return out

    def _poll_announcements(self, fo, ann_start, in_mkt):
        ttl = 180 if in_mkt else 1800
        by_sym = {s: [] for s in fo}
        ann_age = 0.0
        ann_source = "nse_all_feed"
        try:
            rows, ann_age, ann_source = self.n.announcements_all(
                self.today - dt.timedelta(days=3), self.today, ttl=ttl, allow_stale=not in_mkt
            )
            for a in rows:
                sym = a.get("symbol")
                if sym in by_sym:
                    by_sym[sym].append(a)
        except Exception as e:
            ann_age = 99999.0 if in_mkt else 0.0
            self.notes.append(f"All-symbols announcements poll failed ({e.__class__.__name__})")
        return by_sym, ann_age, ann_source

    def _extract_recent_catalysts(self, stocks, prev_close_dt):
        items = []
        for s, x in stocks.items():
            for a in x.get("anns") or []:
                w = parse_date(a.get("an_dt"))
                if not w or w <= prev_close_dt or A.is_routine(a.get("desc")):
                    continue
                if not a.get("pdf_text"):
                    a["pdf_text"] = self.pdf_text(a.get("attchmntFile"), max_pages=3)
                txt = f"{x['name']} ({s}) | {a.get('an_dt')} | {a.get('desc')}: {a.get('attchmntText') or ''} | {a.get('pdf_text') or ''}"
                items.append({"id": f"{s}|{a.get('an_dt')}", "text": txt[:2500]})
        if not items or not llm.enabled():
            return {}
        return llm.extract_catalysts(items[:40])

    def run(self):
        t0 = time.time()
        llm.reset_stats()
        self.trading_days()
        in_mkt = dt.time(9, 15) <= self.now.time() <= dt.time(15, 30) and self.now.weekday() < 5
        slot = self.slot_override or os.getenv("RADAR_SLOT") or slot_for(self.now.time())
        late_run = self.late_run or os.getenv("RADAR_LATE_RUN") == "1"
        catch_up = self.catch_up or os.getenv("RADAR_CATCH_UP") == "1"

        self.progress("Loading F&O universe & industries")
        fo = self.n.fo_symbols()
        ind = self.n.industries()
        self.ind_of = {s: ind.get(s, {}).get("industry", "Other") for s in fo}

        upcoming_bm = {}
        recent_bm_syms = set()
        for m in self.n.board_meetings():
            sym, d = m.get("symbol"), parse_date(m.get("date"))
            if sym not in fo or not d:
                continue
            text = ((m.get("purpose") or "") + " " + (m.get("desc") or "")).lower()
            if "financial result" in text or "results" in text:
                dd = d.date()
                if self.today <= dd <= self.today + dt.timedelta(days=7):
                    upcoming_bm[sym] = dd
                if self.today - dt.timedelta(days=4) <= dd <= self.today + dt.timedelta(days=1):
                    recent_bm_syms.add(sym)

        hist_start = self.today - dt.timedelta(days=380)
        ann_start = self.today - dt.timedelta(days=15)
        self.progress("Loading Nifty 50, announcements & brokerage RSS")
        nifty_bars = self.n.nifty_history(hist_start, self.today)
        anns_by_sym, ann_age_sec, ann_source = self._poll_announcements(fo, ann_start, in_mkt)

        prev_ev = None
        if movers.EVENING_FILE.exists():
            try:
                prev_ev = json.loads(movers.EVENING_FILE.read_text())
            except Exception:
                prev_ev = None

        ov_since_dt = None
        if slot == "overnight":
            ov_since_dt = (
                dt.datetime.combine(self.prev_trading_day(self.today), dt.time(20, 30))
                if self.now.time() < dt.time(20, 30)
                else dt.datetime.combine(self.today, dt.time(20, 30))
            )
            gen_txt = ((prev_ev or {}).get("generated_at") or "").replace(" IST", "").strip()
            if gen_txt:
                try:
                    gdt = dt.datetime.strptime(gen_txt, "%Y-%m-%d %H:%M")
                    if self.now - dt.timedelta(days=5) <= gdt <= self.now:
                        ov_since_dt = min(ov_since_dt, gdt)
                except ValueError:
                    pass
            try:
                brok_feed = {"ok": False, "items": []}
                brok_status = "skipped"
            except Exception:
                brok_feed = {"ok": False, "items": []}
                brok_status = "skipped"
        else:
            try:
                brok_feed = self.n.brokerage_news(ttl=600 if in_mkt else 1800)
            except Exception:
                brok_feed = {"ok": False, "items": []}
            brok_status = "ok" if brok_feed.get("ok") else "data-source-pending"

        syms = sorted(fo)
        if os.getenv("RADAR_ONLY"):
            syms = [s for s in os.environ["RADAR_ONLY"].split(",") if s in fo]
        if slot == "overnight":
            ev_syms = set()
            if prev_ev:
                for p in (prev_ev.get("picks") or []):
                    ev_syms.add(p["sym"])
                for grp_rows in (prev_ev.get("by_group") or {}).values():
                    for p in grp_rows:
                        ev_syms.add(p["sym"])
            ann_syms = {
                s for s, alist in anns_by_sym.items()
                if any(
                    (w := parse_date(a.get("an_dt"))) is not None
                    and ov_since_dt < w <= self.now
                    and not A.is_routine(a.get("desc"))
                    for a in alist
                )
            }
            need_syms = ev_syms | ann_syms
            syms = [s for s in syms if s in need_syms]

        stocks = {}
        for i, s in enumerate(syms):
            if i % 15 == 0:
                self.progress(f"Fetching F&O data {i}/{len(syms)} ({s})")
            try:
                bars = self.n.history(s, hist_start)
            except RuntimeError as e:
                self.notes.append(f"{s}: price history failed ({e.__class__.__name__})")
                if not self.n.upstox and self.n._403_streak >= 3:
                    break
                continue
            try:
                fil_ttl = 1800 if s in recent_bm_syms else 7 * 86400
                fil = self.n.filings(s, ttl=fil_ttl)
            except RuntimeError:
                fil = []
            q = self.quarters_with_numbers(fil, 6)
            anns = list(anns_by_sym.get(s) or [])
            if not anns and os.getenv("RADAR_ONLY"):
                try:
                    anns = self.n.announcements(ann_start, self.today, symbol=s, ttl=300 if in_mkt else 1800)
                except RuntimeError:
                    anns = []
            name = (ind.get(s, {}).get("name") or (fil[0]["name"] if fil else None) or fo[s]).strip()
            stocks[s] = {"sym": s, "name": name, "filings": q, "bars": bars, "anns": anns}

        self.stocks = stocks
        as_of_close = max((b["d"] for st_ in stocks.values() for b in st_["bars"][-1:]), default=None)
        prev_close_d = max((b["d"] for st_ in stocks.values() for b in st_["bars"][-2:-1]), default=None)

        fo_bhav_today = self.n.fo_bhav(as_of_close) if as_of_close else None
        fo_bhav_prev = self.n.fo_bhav(prev_close_d) if prev_close_d else None
        eq_bhav_today = self.n.eq_bhav(as_of_close) if as_of_close else None

        deliv_hist_map = {}
        if as_of_close and nifty_bars:
            rec_dates = [b["d"] for b in nifty_bars[-25:]]
            eq_cache = {d_i: self.n.eq_bhav(d_i) for d_i in rec_dates[-10:]}
            for s in stocks:
                deliv_hist_map[s] = [
                    eq_cache[d_i][s]["deliv_pct"]
                    for d_i in sorted(eq_cache)
                    if eq_cache[d_i] and s in eq_cache[d_i] and eq_cache[d_i][s].get("deliv_pct") is not None
                ]

        policy, oos_stats = load_oos_policy()

        live_quotes = {}
        quote_errors = []
        live_oi_map = {}
        freshness = {"stale": False, "reasons": []}
        confirm_rows = []
        overnight_rows = []
        new_catalyst_watch = []
        global_ctx = None
        scan_res = None
        intraday_rows = []
        no_picks_to_confirm = False
        no_picks_to_update = False

        expected_prev_close = self.prev_trading_day(self.today).isoformat()
        ev_valid_for_today = _evening_matches_session(
            prev_ev, self.today.isoformat(), prev_close_iso=expected_prev_close, holidays=self.holidays
        )
        evening_scan_missed = bool(slot in ("overnight", "confirm") and not ev_valid_for_today)

        if slot == "evening":
            self.progress("Running 20:30 Evening Scan across 4 engines")
            tracking_start = movers.get_tracking_start_date(self.today.isoformat(), persist_if_missing=True)
            last_close_dt = dt.datetime.combine(
                dt.date.fromisoformat(as_of_close) if as_of_close else self.today, dt.time(15, 30)
            )
            if not fo_bhav_today:
                freshness = {"stale": True, "reasons": [f"F&O bhavcopy missing for {as_of_close}"]}
            llm_exts = self._extract_recent_catalysts(stocks, last_close_dt)
            scan_res = E.scan_universe(
                stocks, self.ind_of, nifty_bars,
                as_of_dt=self.now,
                prev_session_close=last_close_dt,
                fo_bhav_today=fo_bhav_today,
                fo_bhav_prev=fo_bhav_prev,
                eq_bhav_today=eq_bhav_today,
                deliv_hist_map=deliv_hist_map,
                upcoming_bm=upcoming_bm,
                policy=policy,
                llm_extractions=llm_exts,
                brokerage_feed=brok_feed,
            )
            for grp_rows in scan_res["by_group"].values():
                _attach_engine_meta(grp_rows, oos_stats, fo_bhav_today)
            _attach_engine_meta(scan_res["picks"], oos_stats, fo_bhav_today)
            self.notes.extend(scan_res.get("disagreements") or [])
            target_session, _ = session_for(self.now, self.holidays)
            cdiag = scan_res.get("catalyst_diag") or {}
            no_trade_reasons = {}
            for gk, gname in (("pre_results", "Pre-Results"), ("brokerage", "Brokerage"), ("catalyst", "Catalyst"), ("daily_momentum", "Daily Momentum")):
                if scan_res["by_group"].get(gk):
                    continue
                if gk == "brokerage" and brok_status == "data-source-pending":
                    no_trade_reasons[gname] = "brokerage RSS unavailable"
                elif gk == "catalyst":
                    no_trade_reasons[gname] = f"{cdiag.get('announcements_seen', 0)} filings seen, 0 passed materiality"
                else:
                    no_trade_reasons[gname] = "0 candidates passed filter/OOS policy"
            ev_payload = {
                "generated_at": self.now.strftime("%Y-%m-%d %H:%M IST"),
                "as_of_close": as_of_close,
                "for_session": target_session.isoformat(),
                "catch_up": catch_up,
                "by_group": scan_res["by_group"],
                "picks": scan_res["picks"],
                "no_trade_reasons": no_trade_reasons,
                "catalyst_watch": scan_res["catalyst_watch"],
                "catalyst_diag": scan_res["catalyst_diag"],
                "top_movers_board": scan_res["top_movers_board"],
                "avoid": scan_res["avoid"],
                "abstain": scan_res["abstain"],
                "freshness": freshness,
            }
            A.atomic_write(movers.EVENING_FILE, json.dumps(ev_payload, indent=2, default=str))

        elif slot == "overnight":
            self.progress("Running 08:45 Overnight Update")
            tracking_start = movers.get_tracking_start_date(self.today.isoformat(), persist_if_missing=False)
            try:
                global_ctx = self.n.global_overnight(ttl=600)
            except Exception:
                global_ctx = {"summary_line": "S&P n/a | Nasdaq n/a | Brent n/a | USDINR n/a | GIFT Nifty n/a", "ok_any": False}

            epicks = []
            if prev_ev:
                if prev_ev.get("by_group"):
                    seen_ev = set()
                    for grp_rows in prev_ev["by_group"].values():
                        for p in grp_rows:
                            k = (p["sym"], p.get("engine"), p.get("direction"))
                            if k not in seen_ev:
                                seen_ev.add(k)
                                epicks.append(p)
                else:
                    epicks = list(prev_ev.get("picks") or [])

            recent_anns_by_sym = {}
            for s, alist in anns_by_sym.items():
                rec = []
                for a in alist:
                    w = parse_date(a.get("an_dt"))
                    if w and ov_since_dt < w <= self.now:
                        rec.append(a)
                if rec:
                    recent_anns_by_sym[s] = rec

            # Compute mcap/rev map & extract overnight PDFs/LLM details for picked + recent non-routine symbols
            mcap_rev_map = {}
            for s, x in stocks.items():
                bars = x.get("bars") or []
                fils = [q for q in (x.get("filings") or []) if dt.datetime.fromisoformat(q["when"]) <= self.now]
                qf = A.quarter_facts(fils[:6]) if fils else None
                if bars and qf and qf.get("shares"):
                    mcap_cr = qf["shares"] * bars[-1]["c"] / 1e7
                    mcap_rev_map[s] = (mcap_cr, qf.get("annual_rev_cr"))

            ov_stocks = {
                s: {**(stocks.get(s) or {"sym": s, "name": fo.get(s, s), "bars": [], "filings": []}), "anns": recent_anns_by_sym[s]}
                for s in recent_anns_by_sym
            }
            llm_exts = self._extract_recent_catalysts(ov_stocks, ov_since_dt) if ov_stocks else {}

            # New overnight material announcements on NON-picked F&O stocks -> WATCH list only
            picked_syms = {p["sym"] for p in epicks}
            for s, rec in recent_anns_by_sym.items():
                if s in picked_syms:
                    continue
                mcap_cr, ann_rev_cr = mcap_rev_map.get(s, (None, None))
                for a in rec:
                    desc = (a.get("desc") or "").strip()
                    if A.is_routine(desc):
                        continue
                    raw_txt = (a.get("attchmntText") or "") + " " + (a.get("pdf_text") or "")
                    if A.is_credit_rating_filing(desc, raw_txt) and not any(
                        k in (desc + " " + raw_txt).lower()
                        for k in ("downgrad", "outlook revised to negative", "rating watch negative", "default")
                    ):
                        continue
                    ext = llm_exts.get(f"{s}|{a.get('an_dt')}") or {}
                    sent, strength, kw = A.classify(desc, a.get("attchmntText"), a.get("pdf_text", ""))
                    if sent == "neutral" and ext.get("guidance") not in ("raised", "cut"):
                        continue
                    if ext.get("guidance") == "cut":
                        sent = "neg"
                    elif ext.get("guidance") == "raised" and sent == "neutral":
                        sent = "pos"
                    raw_amt = None if (ext.get("amount_kind") == "rated_debt" or A.is_credit_rating_filing(desc, raw_txt)) else (
                        ext.get("amount_cr") if ext.get("amount_cr") is not None else A.amount_cr(raw_txt)
                    )
                    is_prop = bool(ext.get("is_proposed")) or (ext.get("amount_kind") == "penalty_proposed") or A.is_proposed_notice(desc, raw_txt)
                    sanity = A.check_amount_sanity(
                        raw_amt, mcap_cr, ann_rev_cr,
                        amount_kind=ext.get("amount_kind"), timeline=ext.get("timeline"), is_proposed=is_prop,
                    )
                    if sanity["unverified"]:
                        continue
                    amt = sanity["amt"]
                    eff_amt = (amt * 0.25) if (amt and is_prop) else amt
                    mat = A.materiality(eff_amt, mcap_cr, ann_rev_cr)
                    if mat["tier"] not in ("medium", "high") and ext.get("guidance") not in ("raised", "cut") and kw not in A.GOVERNANCE and strength < 2:
                        continue
                    bits = []
                    if amt:
                        bits.append(f"Rs.{A.inr(amt, 0)}cr")
                    if mat.get("pct_mcap") is not None:
                        bits.append(f"{A.pct(mat['pct_mcap'], 1)} mcap")
                    if mat.get("pct_rev") is not None:
                        bits.append(f"{A.pct(mat['pct_rev'], 1)} rev")
                    new_catalyst_watch.append({
                        "sym": s,
                        "direction": "LONG" if sent == "pos" else "SHORT",
                        "desc": desc,
                        "catalyst": f"{desc[:65]}" + (f" ({', '.join(bits)})" if bits else ""),
                        "amount_cr": amt,
                        "pct_mcap": mat.get("pct_mcap"),
                        "pct_rev": mat.get("pct_rev"),
                        "tier": mat.get("tier"),
                        "filed_at": a.get("an_dt"),
                    })

            if not epicks:
                no_picks_to_update = True
            else:
                overnight_rows = movers.evaluate_overnight_picks(
                    epicks, recent_anns_by_sym, global_ctx, self.now,
                    mcap_rev_map=mcap_rev_map, llm_extractions=llm_exts, upcoming_bm=upcoming_bm,
                )
                _attach_engine_meta(overnight_rows, oos_stats, fo_bhav_today)
                by_k = {(r["sym"], r.get("engine"), r.get("direction")): r for r in overnight_rows}
                for container in [prev_ev.get("picks") or []] + list((prev_ev.get("by_group") or {}).values()):
                    for item in container:
                        upd = by_k.get((item["sym"], item.get("engine"), item.get("direction")))
                        if upd:
                            item["overnight_status"] = upd["overnight_status"]
                            item["overnight_reason"] = upd["overnight_reason"]
                            item["overnight_ann_flags"] = upd.get("overnight_ann_flags") or []
                            item["overnight_updated_at"] = upd["overnight_updated_at"]
                prev_ev["overnight_update"] = {
                    "updated_at": self.now.strftime("%Y-%m-%d %H:%M IST"),
                    "global": global_ctx,
                    "new_catalyst_watch": new_catalyst_watch,
                }
                A.atomic_write(movers.EVENING_FILE, json.dumps(prev_ev, indent=2, default=str))

        elif slot == "confirm":
            self.progress("Running 09:30 Confirmation on prior 20:30 evening picks")
            tracking_start = movers.get_tracking_start_date(self.today.isoformat(), persist_if_missing=False)
            epicks = []
            if prev_ev:
                if prev_ev.get("by_group"):
                    for grp_rows in prev_ev["by_group"].values():
                        epicks.extend(grp_rows)
                else:
                    epicks = list(prev_ev.get("picks") or [])
            if epicks:
                live_quotes, quote_errors = self.n.fetch_live_quotes([p["sym"] for p in epicks], ttl=60)
                if quote_errors:
                    self.notes.extend(quote_errors)
                try:
                    live_oi_map = self.n.live_oi_spurts(ttl=60) or {}
                except Exception:
                    live_oi_map = {}
                confirm_rows, freshness = movers.confirm_picks(
                    self, epicks, live_quotes, live_oi_map, fo_bhav_today, self.now,
                    ann_age_sec=ann_age_sec, quote_errors=quote_errors,
                )
                _attach_engine_meta(confirm_rows, oos_stats, fo_bhav_today)
            else:
                no_picks_to_confirm = True
                freshness = movers.check_freshness(
                    self.now, live_quotes=None, prev_bhav=fo_bhav_today, ann_age_sec=ann_age_sec, require_live=False
                )

        elif slot in ("intraday", "btst"):
            tracking_start = movers.get_tracking_start_date(self.today.isoformat(), persist_if_missing=False)
            lbl = "14:45 BTST Scan" if slot == "btst" else f"Manual Intraday Scan {self.now:%H:%M}"
            self.progress(f"Running {lbl}")
            live_quotes, quote_errors = self.n.fetch_live_quotes(list(stocks.keys()), ttl=60)
            if quote_errors:
                self.notes.extend(quote_errors)
            try:
                live_oi_map = self.n.live_oi_spurts(ttl=60) or {}
            except Exception:
                live_oi_map = {}
            freshness = movers.check_freshness(
                self.now, live_quotes=live_quotes, live_oi=live_oi_map,
                prev_bhav=fo_bhav_today, ann_age_sec=ann_age_sec, require_live=in_mkt,
                quote_errors=quote_errors,
            )
            if not freshness["stale"]:
                last_close_dt = dt.datetime.combine(
                    dt.date.fromisoformat(as_of_close) if as_of_close else self.prev_trading_day(self.today), dt.time(15, 30)
                )
                llm_exts = self._extract_recent_catalysts(stocks, last_close_dt)
                scan_res = E.scan_universe(
                    stocks, self.ind_of, nifty_bars,
                    as_of_dt=self.now,
                    prev_session_close=last_close_dt,
                    fo_bhav_today=fo_bhav_today,
                    fo_bhav_prev=fo_bhav_prev,
                    eq_bhav_today=eq_bhav_today,
                    deliv_hist_map=deliv_hist_map,
                    upcoming_bm=upcoming_bm,
                    policy=policy,
                    llm_extractions=llm_exts,
                    btst_live_quotes=live_quotes if in_mkt else None,
                    brokerage_feed=brok_feed,
                )
                self.notes.extend(scan_res.get("disagreements") or [])
                pool = [p for grp_rows in scan_res["by_group"].values() for p in grp_rows]
                _attach_engine_meta(pool, oos_stats, fo_bhav_today)
                if pool and in_mkt:
                    intraday_rows, freshness = movers.confirm_picks(
                        self, pool, live_quotes, live_oi_map, fo_bhav_today, self.now, ann_age_sec=ann_age_sec
                    )
                    _attach_engine_meta(intraday_rows, oos_stats, fo_bhav_today)
                else:
                    intraday_rows = pool
                    for p in intraday_rows:
                        p["action"] = "WATCH-BIAS" if p.get("bias_only") else ("ENTER-WATCH" if p.get("exceeds_budget") else "ENTER")
                        p["entry_time"] = self.now.strftime("%H:%M")
                        p["entry_date"] = self.today.isoformat()
                        p["confirm_time"] = self.now.strftime("%Y-%m-%d %H:%M")
                        p["confirm_reason"] = f"{lbl} at {A.inr(p['entry'], 2)}"
        else:
            tracking_start = movers.get_tracking_start_date(self.today.isoformat(), persist_if_missing=False)

        to_track = (
            confirm_rows if slot == "confirm"
            else overnight_rows if slot == "overnight"
            else intraday_rows
        )
        self.progress("Updating permanent live tracker (by engine & slot)")
        tracker, track_summary = movers.track(
            self, to_track, live_quotes=live_quotes, nifty_bars=nifty_bars,
            slot_name=slot, tracking_start_date=tracking_start,
        )
        scorecard = movers.daily_scorecard(prev_ev, confirm_rows, tracker)

        # Group active picks into the 4 sections cleanly
        by_group = {"pre_results": [], "brokerage": [], "catalyst": [], "daily_momentum": []}
        wait_drop = []
        active_src = (
            confirm_rows if slot == "confirm"
            else overnight_rows if slot == "overnight"
            else intraday_rows if slot in ("intraday", "btst")
            else ([p for grp in (scan_res or {}).get("by_group", {}).values() for p in grp])
        )
        for p in active_src:
            act = p.get("action")
            if slot == "overnight" and act in ("DOWNGRADE-TO-WATCH", "CANCEL"):
                wait_drop.append(p)
            elif slot in ("confirm", "intraday", "btst") and act in ("WAIT", "DROP"):
                wait_drop.append(p)
            else:
                grp = p.get("group") or E.ENGINE_GROUP.get(p.get("engine"), "daily_momentum")
                by_group.setdefault(grp, []).append(p)

        enter_picks = [p for grp in by_group.values() for p in grp]
        avoid_list = (scan_res or prev_ev or {}).get("avoid", [])
        cat_watch = (scan_res or prev_ev or {}).get("catalyst_watch", [])
        cat_diag = (scan_res or prev_ev or {}).get("catalyst_diag", {})
        top_movers_board = (scan_res or prev_ev or {}).get("top_movers_board", [])
        abstain = (len(enter_picks) == 0) or freshness["stale"]

        for_session = (
            (prev_ev or {}).get("for_session") if slot in ("confirm", "overnight")
            else f"intraday {self.today.isoformat()}" if slot in ("intraday", "btst")
            else target_session.isoformat()
        )
        slot_label = f"Manual Intraday Scan {self.now:%H:%M}" if slot == "intraday" else SLOT_LABEL.get(slot, slot)
        if catch_up:
            slot_label = f"manual catch-up {self.now:%H:%M} · {slot_label}"
        elif late_run:
            slot_label = f"late run {self.now:%H:%M} · {slot_label}"
        q_sources = sorted({q.get("source") for q in (live_quotes or {}).values() if q and q.get("source")})
        price_src = ",".join(q_sources) if q_sources else ("upstox" if self.n.upstox else "nse")

        if self.mark_slot_done and slot in ("evening", "overnight", "confirm", "btst"):
            sess_dt, _ = session_for(self.now, self.holidays)
            mode_tag = "catchup" if catch_up else ("late" if late_run else "auto")
            record_slot_done(
                sess_dt.isoformat(), slot,
                ran_at=self.now.strftime("%H:%M IST"),
                trigger=self.trigger_label or slot_label,
                mode=mode_tag,
            )

        slot_stat = session_slots_status(self.now, holidays=self.holidays)

        result = {
            "generated_at": self.now.strftime("%Y-%m-%d %H:%M IST"),
            "slot": slot,
            "slot_label": slot_label,
            "late_run": late_run,
            "catch_up": catch_up,
            "evening_scan_missed": evening_scan_missed,
            "session_slots": slot_stat,
            "paper_trade": os.getenv("PAPER_TRADE", "0") == "1",
            "cost_bps": float(os.getenv("FUTURES_COST_BPS", "15")),
            "risk_budget_rs": movers.risk_budget_rs(),
            "tracking_start_date": tracking_start,
            "brokerage_source_status": brok_status,
            "as_of_close": as_of_close,
            "for_session": for_session,
            "universe": len(fo),
            "loaded": len(stocks),
            "freshness": {
                **freshness,
                "ann_age_sec": round(ann_age_sec, 1),
                "ann_source": ann_source,
                "price_source": price_src,
                "quote_errors": quote_errors,
                "oi_bhav_date": as_of_close if fo_bhav_today else None,
            },
            "no_picks_to_confirm": no_picks_to_confirm,
            "no_picks_to_update": no_picks_to_update,
            "no_trade_reasons": (prev_ev or {}).get("no_trade_reasons") or ({} if not scan_res else None),
            "global_overnight": global_ctx,
            "overnight_decisions": overnight_rows,
            "new_catalyst_watch": new_catalyst_watch,
            "abstain": abstain,
            "by_group": by_group,
            "top5": enter_picks[:5],
            "wait_drop": wait_drop,
            "catalyst_watch": cat_watch,
            "catalyst_diag": cat_diag,
            "top_movers_board": top_movers_board,
            "confirmations": confirm_rows,
            "avoid": avoid_list,
            "scorecard": scorecard,
            "tracker": tracker,
            "track_summary": track_summary,
            "oos_summary": oos_stats,
            "live_movers": movers.live_movers_oi(self) if in_mkt else None,
            "themes": movers.themes(self, self.ind_of) if in_mkt else [],
            "notes": self.notes,
            "llm": llm.enabled(),
            "llm_usage": dict(llm.STATS),
            "runtime_sec": round(time.time() - t0),
            "requests": self.n.requests_made + (self.n.upstox.requests_made if self.n.upstox else 0),
        }
        A.atomic_write(OUT, json.dumps(result, default=str, indent=1))
        self.progress(f"Done in {result['runtime_sec']}s ({result['requests']} requests)")
        return result


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_ENG_SHORT = {
    "overnight_catalyst": "Catalyst",
    "brokerage_action": "Brokerage",
    "pre_results_anticipation": "Pre-Results",
    "results_pead": "PEAD",
    "oi_quadrant": "OI Quadrant",
    "sector_laggard": "Sector Laggard",
    "pullback_breakout": "Pullback",
}

_GROUP_SHORT = [
    ("pre_results", "Pre-Results"),
    ("brokerage", "Brokerage"),
    ("catalyst", "Catalyst"),
    ("daily_momentum", "Daily Momentum"),
]


def _trunc(txt, max_len=60):
    s = " ".join((txt or "").split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip(" ,;:-·") + "…"


def _fmt_rs_compact(v):
    if v is None:
        return "—"
    v = float(v)
    av = abs(v)
    sign = "-" if v < 0 else ""
    if av >= 100000:
        return f"{sign}₹{av / 100000:.2f}L"
    if av >= 1000:
        return f"{sign}₹{av / 1000:.1f}k"
    return f"{sign}₹{av:.0f}"


def _compact_catalyst(txt, max_len=60):
    import re
    s = " ".join((txt or "").split())
    s = re.sub(r"\bRs\.?\s*", "₹", s)
    s = re.sub(r"(₹[\d,]+(?:\.\d+)?)\s+cr\b", r"\1cr", s, flags=re.I)
    return _trunc(s, max_len)


def _header_slot_and_date(r):
    slot = r.get("slot") or "evening"
    gen = (r.get("generated_at") or "").replace(" IST", "").strip()
    date_part, time_part = "", ""
    if gen:
        try:
            gdt = dt.datetime.strptime(gen, "%Y-%m-%d %H:%M")
            date_part = gdt.strftime("%d %b").lstrip("0")
            time_part = gdt.strftime("%H:%M")
        except ValueError:
            date_part = gen
    slot_map = {
        "evening": "20:30 Evening",
        "overnight": "08:45 Overnight",
        "confirm": "09:30 Confirm",
        "btst": "14:45 BTST",
        "intraday": f"Intraday {time_part}".strip() if time_part else "Intraday",
    }
    hdr_slot = slot_map.get(slot, r.get("slot_label") or slot)
    if r.get("catch_up") and time_part:
        hdr_slot = f"manual catch-up {time_part} ({hdr_slot})"
    elif r.get("late_run") and time_part:
        hdr_slot = f"late run {time_part} ({hdr_slot})"
    return f"{hdr_slot} · {date_part}".strip(" ·")


def _pick_tier(p):
    act = p.get("action")
    if act == "WATCH-BIAS" or (not act and p.get("bias_only")):
        return "WATCH"
    if act == "ENTER-WATCH" or (not act and (p.get("exceeds_budget") or p.get("over_budget_flag"))):
        return "ENTER-WATCH"
    if act in ("WAIT", "DROP"):
        return act
    return "ENTER"


def format_pick_line(p):
    """Compact 3-line mobile Telegram block (NO invalidation line, NO win%/n/CI)."""
    ez = p.get("entry_zone") or [p.get("entry"), p.get("entry")]
    dir_emoji = "🟢" if p.get("direction") == "LONG" else "🔴"
    eng_lbl = _ENG_SHORT.get(p.get("engine"), p.get("engine") or "Radar")
    st_ = "UNVALIDATED" if p.get("engine") == "brokerage_action" else (p.get("engine_status") or "")
    st_tag = f" · {esc(st_)}" if st_ in ("PROVISIONAL", "UNVALIDATED") else ""

    line1 = f"{dir_emoji} <b>{esc(p['sym'])} {esc(p['direction'])}</b> · {esc(eng_lbl)} · sc{p.get('score', 0):.0f}{st_tag}"

    tags = []
    if p.get("vol_pace") is not None:
        tags.append(f"vol {p['vol_pace']:.1f}x")
    if p.get("live_oi_doi") is not None:
        tags.append(f"OI {p['live_oi_doi'] * 100:+.0f}%")
    tag_s = " · ".join(tags)
    raw_cat = p.get("catalyst") or p.get("why") or ""
    if tag_s:
        drv = _compact_catalyst(raw_cat, max(20, 60 - len(tag_s) - 3))
        drv_full = f"{drv} · {tag_s}" if drv else tag_s
    else:
        drv_full = _compact_catalyst(raw_cat, 60)

    ez_txt = f"{A.inr(ez[0], 1)}-{A.inr(ez[1], 1)}"
    line2 = (
        f"{esc(drv_full)} · Entry {ez_txt} · SL {A.inr(p.get('stop'), 1)} · "
        f"Tgt {A.inr(p.get('target'), 1)} · {p.get('horizon', 3)}d"
    )

    lines = [line1, line2]
    if p.get("lot_size"):
        over = " ⚠️ over budget" if (p.get("exceeds_budget") or p.get("over_budget_flag")) else ""
        line3 = (
            f"Lot {p['lot_size']} · Margin {_fmt_rs_compact(p.get('approx_margin'))} · "
            f"SL risk {_fmt_rs_compact(p.get('risk_per_lot'))}{over}"
        )
        lines.append(line3)
    return "\n".join(lines)


def _compact_global_line(g):
    if not isinstance(g, dict):
        return "S&P n/a · Nasdaq n/a · Crude n/a · USDINR n/a"
    defaults = [("sp500", "S&P"), ("nasdaq", "Nasdaq"), ("crude", "Crude"), ("usdinr", "USDINR"), ("gift_nifty", "GIFT Nifty")]
    parts = []
    for k, lbl in defaults:
        row = g.get(k) or {}
        if k == "gift_nifty" and not row.get("ok"):
            continue
        if k == "crude":
            chg = row.get("chg")
            parts.append(f"Crude {chg * 100:+.1f}%" if chg is not None else "Crude n/a")
        else:
            disp = row.get("display") or f"{row.get('label') or lbl} n/a"
            parts.append(disp)
    return " · ".join(parts) if parts else "S&P n/a · Nasdaq n/a · Crude n/a · USDINR n/a"


def telegram_text(r):
    url = os.getenv("DASHBOARD_URL", "http://localhost:8379")
    slot = r.get("slot") or "evening"
    mode = "PAPER" if r.get("paper_trade", False) else "LIVE"
    L = [f"📡 <b>F&amp;O Radar ({mode})</b> · {esc(_header_slot_and_date(r))}"]

    fr = r.get("freshness") or {}
    if fr.get("stale"):
        L.append(f"⚠️ STALE: {esc('; '.join(fr.get('reasons') or ['stale']))} (no ENTER)")

    if slot == "overnight":
        L.append(f"🌍 Global: {esc(_compact_global_line(r.get('global_overnight')))}")
        ov_rows = r.get("overnight_decisions") or []
        if ov_rows:
            st_lbl = {"KEEP": "✅ KEEP", "DOWNGRADE-TO-WATCH": "⚠️ WATCH", "CANCEL": "❌ CANCEL"}
            for p in ov_rows:
                st_txt = st_lbl.get(p.get("overnight_status"), esc(p.get("overnight_status")))
                base = f"{st_txt} {esc(p['sym'])} {esc(p['direction'])}"
                if p.get("overnight_status") == "KEEP":
                    flags = p.get("overnight_ann_flags") or []
                    if flags:
                        base += f" — {esc(_trunc(flags[0], 45))}"
                else:
                    base += f" — {esc(_trunc(p.get('overnight_reason', ''), 48))}"
                L.append(base)
        elif r.get("evening_scan_missed"):
            L.append("⚠️ EVENING SCAN MISSED — NO PICKS TO UPDATE")
        else:
            L.append("ℹ️ NO PICKS TO UPDATE (20:30 ran: NO TRADE)")
        ncw = r.get("new_catalyst_watch") or []
        if ncw:
            w0 = ncw[0]
            more = f" · +{len(ncw) - 1} more" if len(ncw) > 1 else ""
            w_txt = _trunc(f"{w0['sym']} {w0['direction']} ({_compact_catalyst(w0.get('catalyst', ''), 36)})", 60)
            L.append(f"👀 New Overnight WATCH: {esc(w_txt)}{more}")
        L.append(f'🔗 <a href="{esc(url)}">Dashboard</a>')
        return "\n".join(L)

    if slot == "confirm" and r.get("no_picks_to_confirm"):
        if r.get("evening_scan_missed"):
            L.append("⚠️ EVENING SCAN MISSED — NO PICKS TO CONFIRM")
        else:
            L.append("ℹ️ NO PICKS TO CONFIRM (20:30 ran: NO TRADE)")
    else:
        bg = r.get("by_group") or {}
        plain_enter, enter_watch, watch_bias = [], [], []
        active_groups = set()
        for grp_key, _ in _GROUP_SHORT:
            for p in (bg.get(grp_key) or [])[:5]:
                tier = _pick_tier(p)
                if tier == "ENTER":
                    plain_enter.append(p)
                    active_groups.add(grp_key)
                elif tier == "ENTER-WATCH":
                    enter_watch.append(p)
                    active_groups.add(grp_key)
                elif tier == "WATCH":
                    watch_bias.append(p)

        if plain_enter:
            shown_e = plain_enter[:5]
            omitted_e = [p["sym"] for p in plain_enter[5:]]
            hdr_e = f"{len(plain_enter)}, showing {len(shown_e)}" if omitted_e else f"{len(plain_enter)}"
            L.append(f"✅ <b>ENTER ({hdr_e})</b>")
            for p in shown_e:
                L.append(format_pick_line(p))
            if omitted_e:
                L.append(f"  … omitted ({len(omitted_e)}): {', '.join(esc(s) for s in omitted_e)}")
        if enter_watch:
            if not plain_enter:
                L.append("⚠️ <b>No ENTER today — watch only</b>")
            shown_w = enter_watch[:5]
            omitted_w = [p["sym"] for p in enter_watch[5:]]
            hdr_w = f"{len(enter_watch)}, showing {len(shown_w)}" if omitted_w else f"{len(enter_watch)}"
            L.append(f"🟡 <b>ENTER-WATCH ({hdr_w})</b>")
            for p in shown_w:
                L.append(format_pick_line(p))
            if omitted_w:
                L.append(f"  … omitted ({len(omitted_w)}): {', '.join(esc(s) for s in omitted_w)}")

        # WATCH list: WATCH-BIAS + catalyst_watch, max 3 items (<=60 chars each), then +N more
        watch_items = []
        for p in watch_bias:
            watch_items.append(_trunc(f"{p['sym']} {p['direction']} ({_compact_catalyst(p.get('catalyst', ''), 40)})", 60))
        for w in (r.get("catalyst_watch") or []):
            watch_items.append(_trunc(f"{w['sym']} {w['direction']} ({_compact_catalyst(w.get('catalyst', ''), 40)})", 60))
        if watch_items:
            rem = max(0, len(watch_items) - 3)
            shown = watch_items[:3]
            if len(shown) == 1 and rem == 0:
                L.append(f"👀 <b>WATCH</b>: {esc(shown[0])}")
            else:
                more = f" · +{rem} more" if rem else ""
                L.append(f"👀 <b>WATCH</b>: {esc(shown[0])}")
                for idx, it in enumerate(shown[1:], start=1):
                    suf = more if idx == len(shown) - 1 else ""
                    L.append(f"  · {esc(it)}{suf}")

        # WAIT/DROP: one line, symbols only + count (no reasons)
        wd = r.get("wait_drop") or []
        if wd:
            syms_u = list(dict.fromkeys(p["sym"] for p in wd))
            L.append(f"⏳ <b>WAIT/DROP</b>: {', '.join(esc(s) for s in syms_u)} ({len(wd)})")

        # Empty sections collapsed into one line
        empty_names = [lbl for k, lbl in _GROUP_SHORT if k not in active_groups]
        if empty_names:
            L.append(f"🚫 <b>No trade</b>: {', '.join(empty_names)}")

    sc = r.get("scorecard") or []
    for row in sc[:3]:
        pnl = A.pct(row.get("net_ret"), 1) if row.get("net_ret") is not None else "n/a"
        ex = A.pct(row.get("excess_vs_nifty"), 1) if row.get("excess_vs_nifty") is not None else "n/a"
        L.append(f"🧾 <b>{esc(row['sym'])}</b> {pnl} net · vs Nifty {ex}")

    ts = r.get("track_summary")
    if ts:
        n = ts.get("n", 0)
        opn = ts.get("open", 0)
        win_s = f"{ts['win_rate'] * 100:.0f}%" if (n > 0 and ts.get("win_rate") is not None) else "—"
        net_s = A.pct(ts["avg_net"], 1) if (n > 0 and ts.get("avg_net") is not None) else "—"
        L.append(f"📊 <b>Tracker</b>: ENTER {opn} open · {n} closed · win {win_s} · net {net_s}")

    L.append(f'🔗 <a href="{esc(url)}">Dashboard</a>')
    return "\n".join(L)


def send_error_alert(trigger, exc):
    """Send Telegram crash alert instead of failing silently."""
    url = os.getenv("DASHBOARD_URL", "http://localhost:8379")
    msg = (
        f"🚨 <b>F&amp;O Radar FAILED</b> · {esc(trigger)}\n"
        f"{esc(exc.__class__.__name__)}: {esc(str(exc)[:220])}\n"
        f'🔗 <a href="{esc(url)}">Dashboard</a>'
    )
    try:
        return telegram.send(msg)
    except Exception as te:
        return [f"alert-error: {te.__class__.__name__}"]


def main(send=False, progress=None, slot_override=None, late_run=False, catch_up=False, mark_slot_done=True, trigger_label=""):
    try:
        r = Job(
            progress,
            slot_override=slot_override,
            late_run=late_run,
            catch_up=catch_up,
            mark_slot_done=mark_slot_done,
            trigger_label=trigger_label,
        ).run()
    except Exception as e:
        if send:
            send_error_alert(slot_override or slot_for(now_ist().time()), e)
        raise
    if send:
        try:
            st_ = telegram.send(telegram_text(r))
        except Exception as e:
            st_ = [f"error: {e.__class__.__name__}"]
        r["telegram"] = st_
        print("telegram:", st_, flush=True)
    return r


if __name__ == "__main__":
    main(send="--telegram" in sys.argv)
