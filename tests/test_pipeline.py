import datetime as dt
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import engines as E
import movers


def _make_bars(end_date: dt.date, n=60, base=100.0):
    bars = []
    d = end_date - dt.timedelta(days=n - 1)
    px = base
    for i in range(n):
        bars.append({
            "d": (d + dt.timedelta(days=i)).isoformat(),
            "o": px, "h": px * 1.01, "l": px * 0.99, "c": px, "pc": px, "v": 1_000_000,
        })
    return bars


class PipelineAcceptanceTests(unittest.TestCase):
    def test_overnight_catalyst_no_intraday_lookahead(self):
        d = dt.date(2026, 12, 10)
        d1 = dt.date(2026, 12, 11)
        bars = _make_bars(d, n=60, base=500.0)
        bench = _make_bars(d, n=60, base=25000.0)
        # Intraday filing on d1 (11:30) MUST NOT be visible in evening scan of d (20:30)
        stocks = {
            "RELIANCE": {
                "sym": "RELIANCE", "name": "Reliance", "bars": bars,
                "filings": [{"qe": "2026-09-30", "when": "2026-10-20T18:00:00", "rev_cr": 10000, "pat_cr": 1000, "paidup": 1000, "fv": 10}],
                "anns": [
                    {"an_dt": "11-Dec-2026 11:30:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 5,000 crore"},
                    {"an_dt": "10-Dec-2026 10:00:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 5,000 crore (already intraday)"},
                ],
            },
            "INFY": {
                "sym": "INFY", "name": "Infosys", "bars": bars,
                "filings": [{"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 10000, "pat_cr": 1000, "paidup": 1000, "fv": 10}],
                "anns": [
                    {"an_dt": "10-Dec-2026 17:45:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 5,000 crore"},
                ],
            },
            "NONFO": {
                "sym": "NONFO", "name": "Non FO Stock", "bars": bars,
                "filings": [],
                "anns": [{"an_dt": "10-Dec-2026 18:00:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 5,000 crore"}],
            },
        }
        fo_today = {
            "RELIANCE": {"dte": 15, "lot": 250, "total_oi": 1000000, "total_chg": 0, "near_oi": 1000000, "near_chg": 0, "expiries": [], "trf_val": 5e9},
            "INFY": {"dte": 15, "lot": 400, "total_oi": 1000000, "total_chg": 0, "near_oi": 1000000, "near_chg": 0, "expiries": [], "trf_val": 5e9},
        }
        res = E.scan_universe(
            stocks, {"RELIANCE": "IT", "INFY": "IT", "NONFO": "IT"}, bench,
            as_of_dt=dt.datetime(2026, 12, 10, 20, 30),
            prev_session_close=dt.datetime(2026, 12, 10, 15, 30),
            fo_bhav_today=fo_today,
        )
        syms = [p["sym"] for p in res["picks"]]
        self.assertIn("INFY", syms)
        self.assertNotIn("RELIANCE", syms)  # neither intraday d1 nor intraday d counts as overnight!
        self.assertNotIn("NONFO", syms)     # non-F&O strictly excluded

    def test_abstain_no_trade_day_and_pre_results_watch_only(self):
        d = dt.date(2026, 12, 10)
        bars = _make_bars(d, n=60, base=200.0)
        bench = _make_bars(d, n=60, base=25000.0)
        stocks = {
            "TCS": {
                "sym": "TCS", "name": "TCS", "bars": bars,
                "filings": [{"qe": "2026-09-30", "when": "2026-10-10T18:00:00", "rev_cr": 5000, "pat_cr": 800, "paidup": 100, "fv": 1}],
                "anns": [],
            }
        }
        fo_today = {"TCS": {"dte": 15, "lot": 150, "total_oi": 100000, "total_chg": 0, "near_oi": 100000, "near_chg": 0, "expiries": [], "trf_val": 5e9}}
        res = E.scan_universe(
            stocks, {"TCS": "IT"}, bench,
            as_of_dt=dt.datetime(2026, 12, 10, 20, 30),
            prev_session_close=dt.datetime(2026, 12, 10, 15, 30),
            fo_bhav_today=fo_today,
            upcoming_bm={"TCS": dt.date(2027, 1, 15)},
        )
        self.assertTrue(res["abstain"])
        self.assertEqual(res["picks"], [])
        self.assertEqual(len(res["watch"]), 1)
        self.assertEqual(res["watch"][0]["direction"], "WATCH")

    def test_stale_data_gate_blocks_enter_in_market_hours(self):
        now_dt = dt.datetime(2026, 12, 11, 9, 30)
        fake_job = Mock()
        fake_job.stocks = {"TCS": {"bars": _make_bars(dt.date(2026, 12, 10), n=40, base=4000.0)}}
        epicks = [{"sym": "TCS", "name": "TCS", "industry": "IT", "direction": "LONG", "engine": "oi_quadrant",
                   "entry": 4000.0, "stop": 3940.0, "target": 4100.0, "horizon": 3}]
        # Quote 45 min stale -> must emit NO ENTER
        stale_quotes = {"TCS": {
            "last": 4030.0, "open": 4010.0, "prev": 4000.0, "vwap": 4015.0,
            "vol": 200000, "time": "11-Dec-2026 08:40:00", "fetched_at": time.time() - 2700,
        }}
        rows, fresh = movers.confirm_picks(fake_job, epicks, stale_quotes, {}, {"TCS": {}}, now_dt, ann_age_sec=60)
        self.assertTrue(fresh["stale"])
        self.assertEqual(rows[0]["action"], "WAIT")
        self.assertIn("STALE", rows[0]["confirm_reason"])

        # Fresh quote confirming above open & VWAP -> ENTER at confirmation price 4030.0
        fresh_quotes = {"TCS": {
            "last": 4030.0, "open": 4010.0, "prev": 4000.0, "vwap": 4015.0,
            "vol": 100000, "time": "11-Dec-2026 09:30:00", "fetched_at": time.time(), "source": "upstox",
        }}
        rows2, fresh2 = movers.confirm_picks(fake_job, epicks, fresh_quotes, {}, {"TCS": {}}, now_dt, ann_age_sec=60)
        self.assertFalse(fresh2["stale"])
        self.assertEqual(rows2[0]["action"], "ENTER")
        self.assertEqual(rows2[0]["entry"], 4030.0)  # confirmation price, not 4000 prev close

    def test_tracker_keeps_full_history_dedupes_and_avoids_same_day_lookahead(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "track.json"
            # Pre-seed an old 45-day trade -> must NOT be truncated!
            old_row = {
                "sym": "OLD", "name": "Old Stock", "direction": "LONG", "engine": "oi_quadrant",
                "entry_date": "2026-10-01", "entry_time": "09:30", "first_seen": "2026-10-01 09:30",
                "entry": 100.0, "stop": 95.0, "target": 110.0, "horizon": 3, "closed": "2026-10-03",
                "exit": 105.0, "net_ret": 0.0485,
            }
            tpath.write_text(json.dumps([old_row]))

            today = dt.date(2026, 12, 11)
            bars = _make_bars(dt.date(2026, 12, 10), n=30, base=100.0)
            # Same-day bar has low=90 (e.g. happened at 09:16 BEFORE 09:30 entry!), close=101
            bars.append({"d": "2026-12-11", "o": 91.0, "h": 102.0, "l": 90.0, "c": 101.0, "pc": 100.0, "v": 500000})

            fake_job = Mock()
            fake_job.today = today
            fake_job.now = dt.datetime(2026, 12, 11, 15, 40)
            fake_job.stocks = {"TCS": {"bars": bars}}
            fake_job.n = Mock()
            fake_job.n.upstox = None  # no intraday candles -> must NOT look at daily bar low=90 on entry_date!
            fake_job.n.live_nifty.return_value = None
            fake_job.n.live_quote.return_value = None

            entry = {
                "sym": "TCS", "name": "TCS", "direction": "LONG", "engine": "oi_quadrant",
                "action": "ENTER", "entry_date": "2026-12-11", "entry_time": "09:30",
                "confirm_time": "2026-12-11 09:30", "entry": 100.0, "stop": 95.0, "target": 108.0, "horizon": 3,
            }
            with patch.object(movers, "TRACK", tpath):
                rows, _ = movers.track(fake_job, [entry, entry])  # duplicate must dedupe
            syms = [r["sym"] for r in rows]
            self.assertIn("OLD", syms)  # >21d kept
            self.assertEqual(syms.count("TCS"), 1)  # deduped
            tcs = next(r for r in rows if r["sym"] == "TCS")
            self.assertIsNone(tcs.get("closed"))  # NOT stopped by pre-entry daily low 90.0!


if __name__ == "__main__":
    unittest.main()
