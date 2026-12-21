"""Main pipeline for NSE F&O two-stage momentum radar (20:30 evening scan, 09:30 confirm, 14:45 BTST)."""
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
CASE_SYMBOLS = ["KALYANKJIL", "POWERINDIA", "SIEMENS", "CGPOWER"]


def now_ist():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)


def slot_for(t: dt.time):
    """Map IST wall-clock time to daily pipeline stage: evening (20:30 / pre-market), confirm (09:30), btst (14:45)."""
    if t < dt.time(9, 15):
        return "evening"
    if t < dt.time(13, 30):
        return "confirm"
    if t < dt.time(16, 0):
        return "btst"
    return "evening"


SLOT_LABEL = {
    "evening": "20:30 Evening Scan",
    "confirm": "09:30 Confirmation",
    "btst": "14:45 BTST Scan",
}


def load_oos_policy():
    """Load OOS engine policy & calibrated metrics from data/backtest_oos.json (never hardcode win rates)."""
    if not OOS_PATH.exists():
        return dict(E.DEFAULT_ENGINE_POLICY), {}
    try:
        rep = json.loads(OOS_PATH.read_text())
        pol = rep.get("policy") or dict(E.DEFAULT_ENGINE_POLICY)
        stats = {}
        for eng, info in (rep.get("engines") or {}).items():
            oos = info.get("out_of_sample") or {}
            stats[eng] = {
                "enabled": info.get("enabled", True),
                "n_oos": oos.get("n", 0),
                "win_rate": oos.get("win_rate"),
                "net_expectancy": oos.get("net_expectancy"),
                "excess_vs_nifty": oos.get("excess_vs_nifty"),
            }
        return pol, stats
    except Exception:
        return dict(E.DEFAULT_ENGINE_POLICY), {}


def _attach_oos_expectations(picks, oos_stats):
    for p in picks:
        st_ = oos_stats.get(p["engine"]) or {}
        if st_.get("n_oos", 0) >= 5:
            p["prob_move"] = st_.get("win_rate")
            if st_.get("net_expectancy") is not None:
                p["expected_move"] = st_["net_expectancy"]
        p["paper_trade"] = os.getenv("PAPER_TRADE", "1") != "0"
    return picks


class Job:
    def __init__(self, progress=None):
        self.n = NSE(DATA / "cache")
        self.progress = progress or (lambda msg: print(msg, flush=True))
        self.now = now_ist()
        self.today = self.now.date()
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
        """Poll all-symbols NSE announcement feed (short TTL in market hours) & index by F&O symbol."""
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
        """Extract PDF text + run LLM structured extractor (never trade verdict!) on fresh non-routine filings."""
        items = []
        for s, x in stocks.items():
            for a in x.get("anns") or []:
                w = parse_date(a.get("an_dt"))
                if not w or w <= prev_close_dt or A.is_routine(a.get("desc")):
                    continue
                if not a.get("pdf_text"):
                    a["pdf_text"] = self.pdf_text(a.get("attchmntFile"))
                txt = f"{x['name']} ({s}) | {a.get('an_dt')} | {a.get('desc')}: {a.get('attchmntText') or ''} | {a.get('pdf_text') or ''}"
                items.append({"id": f"{s}|{a.get('an_dt')}", "text": txt[:2500]})
        if not items or not llm.enabled():
            return {}
        return llm.extract_catalysts(items[:30])

    def run(self):
        t0 = time.time()
        llm.reset_stats()
        self.trading_days()
        in_mkt = dt.time(9, 15) <= self.now.time() <= dt.time(15, 30) and self.now.weekday() < 5
        slot = os.getenv("RADAR_SLOT") or slot_for(self.now.time())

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
        self.progress("Loading Nifty 50 benchmark & polling all-symbols announcements")
        nifty_bars = self.n.nifty_history(hist_start, self.today)
        anns_by_sym, ann_age_sec, ann_source = self._poll_announcements(fo, ann_start, in_mkt)

        syms = sorted(fo)
        if os.getenv("RADAR_ONLY"):
            syms = [s for s in os.environ["RADAR_ONLY"].split(",") if s in fo]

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

        # Load recent F&O & equity bhavcopies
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
        prev_ev = None
        if movers.EVENING_FILE.exists():
            try:
                prev_ev = json.loads(movers.EVENING_FILE.read_text())
            except Exception:
                prev_ev = None

        live_quotes = {}
        live_oi_map = {}
        freshness = {"stale": False, "reasons": []}
        confirm_rows = []
        evening_scan = None
        btst_picks = []

        if slot == "evening":
            self.progress("Running 20:30 Evening F&O Scan (6 engines)")
            last_close_dt = dt.datetime.combine(
                dt.date.fromisoformat(as_of_close) if as_of_close else self.today, dt.time(15, 30)
            )
            # Check bhavcopy freshness for evening scan
            if not fo_bhav_today:
                freshness = {"stale": True, "reasons": [f"F&O bhavcopy missing for {as_of_close}"]}
            llm_exts = self._extract_recent_catalysts(stocks, last_close_dt)
            evening_scan = E.scan_universe(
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
            )
            _attach_oos_expectations(evening_scan["picks"], oos_stats)
            target_session = self.next_trading_day(dt.date.fromisoformat(as_of_close) if as_of_close else self.today)
            ev_payload = {
                "generated_at": self.now.strftime("%Y-%m-%d %H:%M IST"),
                "as_of_close": as_of_close,
                "for_session": target_session.isoformat(),
                "picks": evening_scan["picks"],
                "avoid": evening_scan["avoid"],
                "watch": evening_scan["watch"],
                "abstain": evening_scan["abstain"],
                "freshness": freshness,
            }
            A.atomic_write(movers.EVENING_FILE, json.dumps(ev_payload, indent=2, default=str))

        elif slot == "confirm":
            self.progress("Running 09:30 Confirmation on yesterday's evening Top 5")
            epicks = (prev_ev or {}).get("picks") or []
            if epicks:
                if self.n.upstox:
                    try:
                        live_quotes = self.n.upstox.bulk_quotes([p["sym"] for p in epicks], ttl=60)
                    except Exception:
                        live_quotes = {}
                else:
                    for p in epicks:
                        try:
                            q = self.n.live_quote(p["sym"], ttl=60)
                            if q:
                                live_quotes[p["sym"]] = q
                        except Exception:
                            pass
                try:
                    live_oi_map = self.n.live_oi_spurts(ttl=60) or {}
                except Exception:
                    live_oi_map = {}
                confirm_rows, freshness = movers.confirm_picks(
                    self, epicks, live_quotes, live_oi_map, fo_bhav_today, self.now, ann_age_sec=ann_age_sec
                )
            else:
                self.notes.append("No prior 20:30 evening_picks.json found; running live F&O scan")
                if self.n.upstox:
                    try:
                        live_quotes = self.n.upstox.bulk_quotes(list(stocks.keys()), ttl=60)
                    except Exception:
                        live_quotes = {}
                try:
                    live_oi_map = self.n.live_oi_spurts(ttl=60) or {}
                except Exception:
                    live_oi_map = {}
                freshness = movers.check_freshness(
                    self.now, live_quotes=live_quotes, live_oi=live_oi_map,
                    prev_bhav=fo_bhav_today, ann_age_sec=ann_age_sec, require_live=in_mkt,
                )
                last_close_dt = dt.datetime.combine(
                    dt.date.fromisoformat(as_of_close) if as_of_close else self.prev_trading_day(self.today), dt.time(15, 30)
                )
                llm_exts = self._extract_recent_catalysts(stocks, last_close_dt)
                evening_scan = E.scan_universe(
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
                )
                _attach_oos_expectations(evening_scan["picks"], oos_stats)
                if not freshness["stale"] and evening_scan["picks"]:
                    confirm_rows, freshness = movers.confirm_picks(
                        self, evening_scan["picks"], live_quotes, live_oi_map, fo_bhav_today, self.now, ann_age_sec=ann_age_sec
                    )
                else:
                    confirm_rows = evening_scan["picks"]

        elif slot == "btst":
            self.progress("Running 14:45 BTST Scan")
            if self.n.upstox:
                try:
                    live_quotes = self.n.upstox.bulk_quotes(list(stocks.keys()), ttl=60)
                except Exception:
                    live_quotes = {}
            try:
                live_oi_map = self.n.live_oi_spurts(ttl=60) or {}
            except Exception:
                live_oi_map = {}
            freshness = movers.check_freshness(
                self.now, live_quotes=live_quotes, live_oi=live_oi_map,
                prev_bhav=fo_bhav_today, ann_age_sec=ann_age_sec, require_live=True,
            )
            if not freshness["stale"]:
                last_close_dt = dt.datetime.combine(
                    dt.date.fromisoformat(as_of_close) if as_of_close else self.prev_trading_day(self.today), dt.time(15, 30)
                )
                llm_exts = self._extract_recent_catalysts(stocks, last_close_dt)
                btst_scan = E.scan_universe(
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
                    btst_live_quotes=live_quotes,
                )
                btst_picks = _attach_oos_expectations(btst_scan["picks"], oos_stats)
                for p in btst_picks:
                    p["action"] = "ENTER"
                    p["entry_time"] = self.now.strftime("%H:%M")
                    p["entry_date"] = self.today.isoformat()
                    p["confirm_time"] = self.now.strftime("%Y-%m-%d %H:%M")
                    p["confirm_reason"] = f"14:45 BTST scan-time entry at {A.inr(p['entry'], 2)}"
                evening_scan = btst_scan

        # Track confirmed ENTER entries + update all open positions
        to_track = [c for c in confirm_rows if c.get("action") == "ENTER"] + btst_picks
        self.progress("Updating full-history paper-trade tracker")
        tracker, track_summary = movers.track(self, to_track, live_quotes=live_quotes, nifty_bars=nifty_bars)
        scorecard = movers.daily_scorecard(prev_ev, confirm_rows, tracker)

        live_movers = movers.live_movers_oi(self) if in_mkt else None
        themes = movers.themes(self, self.ind_of) if in_mkt else []

        active_top5 = (
            confirm_rows if slot == "confirm"
            else btst_picks if slot == "btst"
            else (evening_scan or {}).get("picks", [])
        )
        avoid_list = (evening_scan or prev_ev or {}).get("avoid", [])
        watch_list = (evening_scan or prev_ev or {}).get("watch", [])
        abstain = (len(active_top5) == 0) or freshness["stale"]

        result = {
            "generated_at": self.now.strftime("%Y-%m-%d %H:%M IST"),
            "slot": slot,
            "paper_trade": os.getenv("PAPER_TRADE", "1") != "0",
            "cost_bps": float(os.getenv("FUTURES_COST_BPS", "15")),
            "as_of_close": as_of_close,
            "for_session": (prev_ev or {}).get("for_session") if slot == "confirm" else self.next_trading_day(self.today).isoformat(),
            "universe": len(fo),
            "loaded": len(stocks),
            "freshness": {
                **freshness,
                "ann_age_sec": round(ann_age_sec, 1),
                "ann_source": ann_source,
                "price_source": "upstox" if self.n.upstox else "nse",
                "oi_bhav_date": as_of_close if fo_bhav_today else None,
            },
            "abstain": abstain,
            "top5": active_top5,
            "confirmations": confirm_rows,
            "avoid": avoid_list,
            "watch": watch_list,
            "scorecard": scorecard,
            "tracker": tracker,
            "track_summary": track_summary,
            "oos_summary": oos_stats,
            "live_movers": live_movers,
            "themes": themes,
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


def format_pick_line(p):
    """Readable multi-line Telegram block with all required fields:
    SYM LONG/SHORT | engine | catalyst | entry zone | stop | target | horizon | P(move) + expected move | invalidation
    """
    ez = p.get("entry_zone") or [p.get("entry"), p.get("entry")]
    ez_txt = f"{A.inr(ez[0], 2)}–{A.inr(ez[1], 2)}"
    pm = f"{p['prob_move'] * 100:.0f}%" if p.get("prob_move") is not None else "uncal"
    em = A.pct(p.get("expected_move"), 2) if p.get("expected_move") is not None else "n/a"
    dir_emoji = "🟢" if p.get("direction") == "LONG" else "🔴"
    act_map = {"ENTER": "✅ ENTER", "WAIT": "⏳ WAIT", "DROP": "❌ DROP"}
    act = f" · {act_map.get(p['action'], esc(p['action']))}" if p.get("action") else ""
    lines = [
        f"{dir_emoji} <b>{esc(p['sym'])} {esc(p['direction'])}</b> · <code>{esc(p['engine'])}</code>{act}",
        f"📰 {esc(p['catalyst'])}",
        f"📍 Entry: {ez_txt}  |  🛑 Stop: {A.inr(p.get('stop'), 2)}  |  🎯 Target: {A.inr(p.get('target'), 2)}",
        f"⏱️ {p.get('horizon', 3)}d  |  📈 P={pm} (exp {em})",
        f"⚠️ Inv: {esc(p.get('invalidation', ''))}",
    ]
    if p.get("confirm_reason"):
        lines.append(f"↳ {esc(p['confirm_reason'])}")
    return "\n".join(lines)


def telegram_text(r):
    url = os.getenv("DASHBOARD_URL", "http://localhost:8379")
    slot = r.get("slot") or "evening"
    mode = "PAPER" if r.get("paper_trade", False) else "LIVE"
    L = [f"📡 <b>NSE F&amp;O Momentum ({mode})</b>\n🕒 {SLOT_LABEL.get(slot, slot)} · {r['generated_at']}"]
    fr = r.get("freshness") or {}
    if fr.get("stale"):
        L.append(f"\n⚠️ <b>STALE DATA</b>: {esc('; '.join(fr.get('reasons') or ['stale']))}\nNo ENTER signals emitted.")

    top5 = (r.get("top5") or [])[:5]
    if r.get("abstain") or not top5:
        L.append("\n🛑 <b>NO TRADE</b>\nNo F&amp;O setup cleared threshold / freshness gate.")
    else:
        L.append(f"\n🎯 <b>Top {len(top5)} Picks</b> (for {esc(r.get('for_session') or 'next session')})")
        for p in top5:
            L.append("\n" + format_pick_line(p))

    sc = r.get("scorecard") or []
    if sc:
        L.append("\n🧾 <b>Yesterday's Scorecard</b> (net of 0.15% cost vs Nifty)")
        for row in sc[:5]:
            pnl = A.pct(row.get("net_ret"), 2) if row.get("net_ret") is not None else "n/a"
            ex = A.pct(row.get("excess_vs_nifty"), 2) if row.get("excess_vs_nifty") is not None else "n/a"
            de = "🟢" if row.get("direction") == "LONG" else "🔴"
            ae = {"ENTER": "✅", "WAIT": "⏳", "DROP": "❌"}.get(row.get("action"), "•")
            L.append(
                f"{de} <b>{esc(row['sym'])}</b> {ae} {esc(row['action'])} · "
                f"{A.inr(row.get('entry'), 2)} → {A.inr(row.get('current'), 2)}\n"
                f"   Net: {pnl}  |  vs Nifty: {ex}"
            )

    ts = r.get("track_summary")
    if ts:
        L.append(
            f"\n📊 <b>Tracker</b>\n"
            f"• {ts['n']} closed ({ts['win_rate'] * 100:.0f}% win) · {ts['open']} open\n"
            f"• Avg net: {A.pct(ts['avg_net'], 2)}  |  vs Nifty: {A.pct(ts.get('excess_vs_nifty'), 2)}"
        )

    av = r.get("avoid") or []
    if av:
        L.append("\n⛔ <b>Avoid / Already Moved</b>")
        for a in av[:5]:
            L.append(f"• <b>{esc(a['sym'])}</b> — {esc(a['reason'])}")

    wt = r.get("watch") or []
    if wt:
        L.append("\n👀 <b>Pre-Results WATCH (no BUY)</b>")
        for w in wt[:6]:
            L.append(f"• <b>{esc(w['sym'])}</b> ({esc(w['results_date'])})")

    L.append(f"\n🔗 {url}")
    return "\n".join(L)


def main(send=False, progress=None):
    r = Job(progress).run()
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
