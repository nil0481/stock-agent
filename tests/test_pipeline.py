import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import analysis as A
import engines as E
import job
import movers


def _make_bars(end_date: dt.date, n=60, base=100.0):
    bars = []
    d = end_date - dt.timedelta(days=n - 1)
    for i in range(n):
        bars.append({
            "d": (d + dt.timedelta(days=i)).isoformat(),
            "o": base, "h": base * 1.01, "l": base * 0.99, "c": base, "pc": base, "v": 1_000_000,
        })
    return bars


_ALL_ON = {
    "overnight_catalyst": {"enabled": True, "score_threshold": 65.0},
    "results_pead": {"enabled": True, "score_threshold": 60.0},
    "oi_quadrant": {"enabled": True, "score_threshold": 60.0},
    "sector_laggard": {"enabled": True, "score_threshold": 60.0},
    "pullback_breakout": {"enabled": True, "score_threshold": 60.0},
}


class PipelineAcceptanceTests(unittest.TestCase):
    def test_missing_or_corrupt_oos_file_disables_all_engines(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(job, "OOS_PATH", Path(tmp) / "missing.json"):
                pol, stats = job.load_oos_policy()
            self.assertTrue(all(not cfg["enabled"] for k, cfg in pol.items() if k != "brokerage_action"))
            self.assertEqual(stats, {})

            bad = Path(tmp) / "bad.json"
            bad.write_text("{corrupt")
            with patch.object(job, "OOS_PATH", bad):
                pol2, _ = job.load_oos_policy()
            self.assertTrue(all(not cfg["enabled"] for k, cfg in pol2.items() if k != "brokerage_action"))

            # scan_universe with default policy=None fails closed (0 picks)
            d = dt.date(2026, 12, 10)
            bars = _make_bars(d, n=60, base=500.0)
            bench = _make_bars(d, n=60, base=25000.0)
            stocks = {"INFY": {"sym": "INFY", "name": "Infosys", "bars": bars, "filings": [], "anns": [
                {"an_dt": "10-Dec-2026 18:00:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 5,000 crore"}
            ]}}
            res = E.scan_universe(stocks, {"INFY": "IT"}, bench, dt.datetime(2026, 12, 10, 20, 30), dt.datetime(2026, 12, 10, 15, 30))
            self.assertEqual(res["picks"], [])

    def test_overnight_catalyst_no_intraday_lookahead_and_materiality_gates(self):
        d = dt.date(2026, 12, 10)
        bars = _make_bars(d, n=60, base=500.0)
        bench = _make_bars(d, n=60, base=25000.0)
        # mcap = (1000/10)*500 / 1e7? Wait: paidup=1e9, fv=10 -> shares=1e8 -> mcap_cr = 1e8*500/1e7 = 5000 cr
        fil = [{"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 1000, "pat_cr": 100, "paidup": 1e9, "fv": 10}]
        stocks = {
            "RELIANCE": {  # intraday d1 / intraday d -> rejected
                "sym": "RELIANCE", "name": "Reliance", "bars": bars, "filings": fil,
                "anns": [
                    {"an_dt": "11-Dec-2026 11:30:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 1,000 crore"},
                    {"an_dt": "10-Dec-2026 10:00:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 1,000 crore"},
                ],
            },
            "INFY": {  # valid overnight high-materiality order (Rs. 1,000 cr = 20% of 5000cr mcap)
                "sym": "INFY", "name": "Infosys", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 17:45:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 1,000 crore"}],
            },
            "CROMPTON": {  # amount=None -> rejected
                "sym": "CROMPTON", "name": "Crompton", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 18:00:00", "desc": "General Update", "attchmntText": "Strategic partnership and allocation for solar pumps"}],
            },
            "BANKINDIA": {  # routine CRISIL bond/CD rating upgrade -> excluded
                "sym": "BANKINDIA", "name": "Bank of India", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 18:10:00", "desc": "Credit Rating", "attchmntText": "CRISIL upgraded Certificate of Deposit and Tier II bonds of Rs. 5,000 crore"}],
            },
            "ABB": {  # Rs. 10 cr vs 5000 cr mcap (0.2% mcap, 0.25% rev) -> low materiality rejected
                "sym": "ABB", "name": "ABB India", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 18:15:00", "desc": "Order Win", "attchmntText": "Bagging order worth Rs. 10 crore"}],
            },
            "NONFO": {  # non-F&O -> excluded
                "sym": "NONFO", "name": "Non FO", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 18:00:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 1,000 crore"}],
            },
        }
        fo_today = {
            s: {"dte": 15, "lot": 250, "total_oi": 1e6, "total_chg": 0, "near_oi": 1e6, "near_chg": 0, "expiries": [], "trf_val": 5e9}
            for s in ("RELIANCE", "INFY", "CROMPTON", "BANKINDIA", "ABB")
        }
        res = E.scan_universe(
            stocks, {s: "IT" for s in stocks}, bench,
            as_of_dt=dt.datetime(2026, 12, 10, 20, 30),
            prev_session_close=dt.datetime(2026, 12, 10, 15, 30),
            fo_bhav_today=fo_today,
            policy=_ALL_ON,
        )
        syms = [p["sym"] for p in res["picks"]]
        self.assertEqual(syms, ["INFY"])

    def test_short_invalidation_text_says_above_stop(self):
        d = dt.date(2026, 12, 10)
        bars = _make_bars(d, n=60, base=500.0)
        bench = _make_bars(d, n=60, base=25000.0)
        fil = [{"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 1000, "pat_cr": 100, "paidup": 1e9, "fv": 10}]
        stocks = {
            "SBIN": {
                "sym": "SBIN", "name": "SBI", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "10-Dec-2026 18:00:00", "desc": "Regulatory Action", "attchmntText": "SEBI order and penalty imposed of Rs. 500 crore"}],
            }
        }
        fo_today = {"SBIN": {"dte": 15, "lot": 750, "total_oi": 1e6, "total_chg": 0, "near_oi": 1e6, "near_chg": 0, "expiries": [], "trf_val": 5e9}}
        res = E.scan_universe(
            stocks, {"SBIN": "Banks"}, bench,
            as_of_dt=dt.datetime(2026, 12, 10, 20, 30),
            prev_session_close=dt.datetime(2026, 12, 10, 15, 30),
            fo_bhav_today=fo_today,
            policy=_ALL_ON,
        )
        self.assertEqual(len(res["picks"]), 1)
        self.assertEqual(res["picks"][0]["direction"], "SHORT")
        self.assertIn("close > stop", res["picks"][0]["invalidation"])
        self.assertNotIn("close < stop", res["picks"][0]["invalidation"])

    def test_confirm_requires_vol_pace_or_oi_and_blocks_stale(self):
        now_dt = dt.datetime(2026, 12, 11, 9, 30)
        fake_job = Mock()
        fake_job.stocks = {"TCS": {"bars": _make_bars(dt.date(2026, 12, 10), n=40, base=4000.0)}}
        epicks = [{"sym": "TCS", "name": "TCS", "industry": "IT", "direction": "LONG", "engine": "results_pead",
                   "entry": 4000.0, "stop": 3940.0, "target": 4080.0, "horizon": 3, "lot_size": 175}]

        # 1) Stale >30m -> WAIT (no ENTER)
        stale_quotes = {"TCS": {"last": 4030.0, "open": 4010.0, "prev": 4000.0, "vwap": 4015.0,
                                "vol": 200000, "time": "11-Dec-2026 08:40:00", "fetched_at": time.time() - 2700}}
        rows, fresh = movers.confirm_picks(fake_job, epicks, stale_quotes, {}, {"TCS": {"lot": 175}}, now_dt, ann_age_sec=60)
        self.assertTrue(fresh["stale"])
        self.assertEqual(rows[0]["action"], "WAIT")

        # 2) Weak vol pace 0.8x and weak OI +1% -> WAIT (must NOT emit ENTER like ABB did)
        # 15 min elapsed => expected_vol_frac = 15/375 = 0.04; avg20 = 1,000,000 => 0.8x = 32,000 vol
        weak_quotes = {"TCS": {"last": 4030.0, "open": 4010.0, "prev": 4000.0, "vwap": 4015.0,
                               "vol": 32000, "time": "11-Dec-2026 09:30:00", "fetched_at": time.time(), "source": "upstox"}}
        rows_w, _ = movers.confirm_picks(fake_job, epicks, weak_quotes, {"data": {"TCS": {"doi": 0.01}}}, {"TCS": {"lot": 175}}, now_dt, ann_age_sec=60)
        self.assertEqual(rows_w[0]["action"], "WAIT")

        # 3) Strong vol pace (>=1.1x => 50,000 vol = 1.25x) -> ENTER with sizing
        strong_quotes = {"TCS": {"last": 4030.0, "open": 4010.0, "prev": 4000.0, "vwap": 4015.0,
                                 "vol": 50000, "time": "11-Dec-2026 09:30:00", "fetched_at": time.time(), "source": "upstox"}}
        with patch.dict(os.environ, {"RISK_PER_TRADE_RS": "50000"}):
            rows_ok, fresh_ok = movers.confirm_picks(fake_job, epicks, strong_quotes, {}, {"TCS": {"lot": 175}}, now_dt, ann_age_sec=60)
        self.assertFalse(fresh_ok["stale"])
        self.assertEqual(rows_ok[0]["action"], "ENTER")
        self.assertEqual(rows_ok[0]["entry"], 4030.0)
        self.assertEqual(rows_ok[0]["lot_size"], 175)
        self.assertGreater(rows_ok[0]["risk_per_lot"], 0)

    def test_confirm_with_no_evening_picks_emits_no_picks_to_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "track.json"
            evpath = Path(tmp) / "evening_picks.json"
            outpath = Path(tmp) / "radar.json"
            with patch.object(movers, "TRACK", tpath), \
                 patch.object(movers, "EVENING_FILE", evpath), \
                 patch.object(job, "OUT", outpath), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 21, 9, 30)), \
                 patch.dict(os.environ, {"RADAR_SLOT": "confirm", "RADAR_ONLY": "TCS"}), \
                 patch.object(job, "Job") as MockJob:
                # Use real Job instance with mocked network
                pass
            j = job.Job(progress=lambda _: None)
            j.now = dt.datetime(2026, 12, 21, 9, 30)
            j.today = dt.date(2026, 12, 21)
            j.n = Mock()
            j.n.upstox = None
            j.n.requests_made = 0
            j.n.fo_symbols.return_value = {"TCS": "TCS"}
            j.n.industries.return_value = {"TCS": {"industry": "IT", "name": "TCS"}}
            j.n.board_meetings.return_value = []
            j.n.nifty_history.return_value = _make_bars(dt.date(2026, 12, 18), n=30, base=25000.0)
            j.n.announcements_all.return_value = ([], 0.0, "nse_all_feed")
            j.n.history.return_value = _make_bars(dt.date(2026, 12, 18), n=60, base=4000.0)
            j.n.filings.return_value = []
            j.n.announcements.return_value = []
            j.n.fo_bhav.return_value = {"TCS": {"lot": 175}}
            j.n.eq_bhav.return_value = {}
            j.n.fo_movers.side_effect = RuntimeError("off")
            j.n.live_nifty.return_value = None
            j.n.live_quote.return_value = None
            j.trading_days = lambda: setattr(j, "holidays", set())

            with patch.object(movers, "TRACK", tpath), \
                 patch.object(movers, "EVENING_FILE", evpath), \
                 patch.object(job, "OUT", outpath), \
                 patch.dict(os.environ, {"RADAR_SLOT": "confirm", "RADAR_ONLY": "TCS"}):
                res = j.run()
            self.assertTrue(res["no_picks_to_confirm"])
            self.assertEqual(res["top5"], [])
            txt = job.telegram_text(res)
            self.assertIn("NO PICKS TO CONFIRM", txt)
            self.assertIn("(LIVE)", txt)

    def test_tracker_scores_enter_wait_drop_separately_and_dedupes_slot_reruns(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "track.json"
            bars = _make_bars(dt.date(2026, 12, 10), n=30, base=100.0)
            bars.append({"d": "2026-12-11", "o": 100.0, "h": 106.0, "l": 99.0, "c": 105.0, "pc": 100.0, "v": 500000})
            bars.append({"d": "2026-12-14", "o": 105.0, "h": 110.0, "l": 104.0, "c": 109.0, "pc": 105.0, "v": 500000})
            nifty = _make_bars(dt.date(2026, 12, 10), n=30, base=25000.0)
            nifty.append({"d": "2026-12-11", "o": 25000.0, "h": 25100.0, "l": 24950.0, "c": 25050.0, "pc": 25000.0, "v": 0})
            nifty.append({"d": "2026-12-14", "o": 25050.0, "h": 25150.0, "l": 25000.0, "c": 25100.0, "pc": 25050.0, "v": 0})

            fake_job = Mock()
            fake_job.today = dt.date(2026, 12, 14)
            fake_job.now = dt.datetime(2026, 12, 14, 15, 40)
            fake_job.stocks = {"TCS": {"bars": bars}, "INFY": {"bars": bars}}
            fake_job.n = Mock()
            fake_job.n.upstox = None
            fake_job.n.live_nifty.return_value = None
            fake_job.n.live_quote.return_value = None

            p_enter = {"sym": "TCS", "name": "TCS", "direction": "LONG", "engine": "results_pead",
                       "action": "ENTER", "entry_date": "2026-12-11", "entry_time": "09:30",
                       "entry": 100.0, "stop": 95.0, "target": 108.0, "horizon": 3}
            p_wait = {"sym": "INFY", "name": "INFY", "direction": "LONG", "engine": "oi_quadrant",
                      "action": "WAIT", "entry_date": "2026-12-11", "entry_time": "09:30",
                      "entry": 100.0, "stop": 95.0, "target": 108.0, "horizon": 3}

            with patch.object(movers, "TRACK", tpath):
                rows1, sum1 = movers.track(fake_job, [p_enter, p_wait], nifty_bars=nifty, tracking_start_date="2026-12-01")
                # Re-running the same slot must NOT duplicate or reset existing rows
                rows2, sum2 = movers.track(fake_job, [p_enter, p_wait], nifty_bars=nifty, tracking_start_date="2026-12-01")
            self.assertEqual(len(rows2), 2)
            self.assertEqual(sum2["by_action"]["ENTER"]["n"], 1)
            self.assertEqual(sum2["by_action"]["WAIT"]["n"], 1)
            self.assertEqual(rows2[0]["exit_reason"], "target")


if __name__ == "__main__":
    unittest.main()
