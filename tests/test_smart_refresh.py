import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import analysis as A
import engines as E
import job
import movers
import server


def _bars(end_d: dt.date, n=60, base=500.0):
    d0 = end_d - dt.timedelta(days=n - 1)
    return [
        {"d": (d0 + dt.timedelta(days=i)).isoformat(), "o": base, "h": base * 1.01, "l": base * 0.99, "c": base, "pc": base, "v": 1_000_000}
        for i in range(n)
    ]


def _mock_nse(anns=None, global_ctx=None):
    fn = Mock()
    fn.upstox = None
    fn.requests_made = 0
    fn._403_streak = 0
    fn.fo_symbols.return_value = {"INFY": "Infosys Ltd", "TCS": "TCS Ltd"}
    fn.industries.return_value = {
        "INFY": {"industry": "IT", "name": "Infosys Ltd"},
        "TCS": {"industry": "IT", "name": "TCS Ltd"},
    }
    fn.board_meetings.return_value = []
    fn.nifty_history.return_value = _bars(dt.date(2026, 12, 22), n=60, base=25000.0)
    fn.announcements_all.return_value = (anns or [], 10.0, "mock_all")
    fn.brokerage_news.return_value = {"ok": False, "items": []}
    fn.history.return_value = _bars(dt.date(2026, 12, 22), n=60, base=500.0)
    fn.filings.return_value = [
        {"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10}
    ]
    fn.xbrl_numbers.side_effect = lambda u: {}
    fn.fo_bhav.return_value = {
        "INFY": {"lot": 400, "dte": 10, "total_oi": 1e6, "total_chg": 20000, "near_oi": 1e6, "near_chg": 20000, "expiries": [], "trf_val": 5e9},
        "TCS": {"lot": 175, "dte": 10, "total_oi": 1e6, "total_chg": 10000, "near_oi": 1e6, "near_chg": 10000, "expiries": [], "trf_val": 5e9},
    }
    fn.eq_bhav.return_value = {
        "INFY": {"turnover_cr": 200.0, "deliv_pct": 60.0},
        "TCS": {"turnover_cr": 200.0, "deliv_pct": 55.0},
    }
    fn.get_json.return_value = {"CM": []}
    fn.fetch_live_quotes.return_value = (
        {
            "INFY": {"last": 505.0, "open": 501.0, "prev": 500.0, "vwap": 502.0, "vol": 400000, "fetched_at": 9999999999.0, "time": "23-Dec-2026 11:00:00", "source": "nse"},
            "TCS": {"last": 502.0, "open": 500.0, "prev": 500.0, "vwap": 501.0, "vol": 300000, "fetched_at": 9999999999.0, "time": "23-Dec-2026 11:00:00", "source": "nse"},
        },
        [],
    )
    fn.live_oi_spurts.return_value = {"time": "23-Dec-2026 11:00:00", "data": {"INFY": {"doi": 0.04}}}
    fn.fo_movers.return_value = {"time": ""}
    fn.live_nifty.return_value = None
    fn.live_quote.return_value = None
    fn.global_overnight.return_value = global_ctx or {
        "sp500": {"chg": 0.004, "display": "S&P +0.4% (23 Dec)", "ok": True},
        "nasdaq": {"chg": 0.006, "display": "Nasdaq +0.6% (23 Dec)", "ok": True},
        "crude": {"chg": -0.012, "display": "Brent $85.00 (-1.2%)", "ok": True},
        "usdinr": {"chg": 0.001, "display": "USDINR 85.10 (+0.1%)", "ok": True},
        "gift_nifty": {"chg": None, "display": "GIFT Nifty n/a", "ok": False},
        "summary_line": "S&P +0.4% (23 Dec) | Nasdaq +0.6% (23 Dec) | Brent $85.00 (-1.2%) | USDINR 85.10 (+0.1%) | GIFT Nifty n/a",
        "ok_any": True,
    }
    return fn


class SmartRefreshAndSanityTests(unittest.TestCase):
    def test_refresh_0845_catchup_runs_evening_then_overnight_and_dedupes_double_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev_path = tdir / "evening_picks.json"
            ss_path = tdir / "slot_state.json"
            out_path = tdir / "radar.json"
            trk_path = tdir / "track.json"
            ts_path = tdir / "track_meta.json"
            oos_path = tdir / "oos.json"
            oos_path.write_text(json.dumps({
                "policy": {
                    "overnight_catalyst": {"enabled": True, "status": "PROVISIONAL", "score_threshold": 60.0},
                    "brokerage_action": {"enabled": True, "status": "UNVALIDATED", "score_threshold": 55.0},
                    "pre_results_anticipation": {"enabled": False, "bias_only": True, "status": "WATCH-BIAS", "score_threshold": 30.0},
                    "results_pead": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
                    "oi_quadrant": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
                    "sector_laggard": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
                    "pullback_breakout": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
                    "daily_momentum": {"enabled": False, "status": "DISABLED", "score_threshold": 60.0},
                },
                "engines": {"overnight_catalyst": {"enabled": True, "status": "PROVISIONAL", "out_of_sample": {"n": 71, "win_rate": 0.62, "net_expectancy": 0.0045}}},
            }))

            anns = [{"symbol": "INFY", "an_dt": "22-Dec-2026 18:15:00", "desc": "Order Win", "attchmntText": "Letter of award worth Rs. 500 crore"}]
            fnse = _mock_nse(anns=anns)
            sent_tg = []

            now_0845 = dt.datetime(2026, 12, 23, 8, 45)
            now_0845_ist = dt.datetime(2026, 12, 23, 8, 45, tzinfo=server.IST)

            RealJob = job.Job

            def mk_job(*a, **kw):
                j = RealJob(*a, **kw)
                j.n = fnse
                return j

            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "SLOT_STATE_FILE", ss_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "OOS_PATH", oos_path), \
                 patch.object(job, "now_ist", return_value=now_0845), \
                 patch("job.Job", side_effect=mk_job), \
                 patch("llm.enabled", return_value=False), \
                 patch("telegram.send", side_effect=lambda m: (sent_tg.append(m), ["200"])[1]), \
                 patch.dict(os.environ, {"DAILY_RUN_IST": "08:45,09:30,14:45,20:30", "RADAR_SLOT": "", "RADAR_ONLY": ""}, clear=False):
                # 1) Refresh at 08:45 with empty evening state -> runs evening THEN overnight in order
                res_list = server.execute_smart_refresh_sync(now=now_0845_ist, telegram=True, run_at="08:45,09:30,14:45,20:30")
                self.assertEqual([r["slot"] for r in res_list], ["evening", "overnight"])
                self.assertEqual(len(sent_tg), 2)
                self.assertIn("manual catch-up 08:45 (20:30 Evening)", sent_tg[0])
                self.assertIn("INFY LONG", sent_tg[0])
                self.assertIn("manual catch-up 08:45 (08:45 Overnight)", sent_tg[1])
                self.assertIn("KEEP INFY LONG", sent_tg[1])

                # evening_picks.json saved & NOT backdated to 22 Dec
                ev_saved = json.loads(ev_path.read_text())
                self.assertEqual(ev_saved["for_session"], "2026-12-23")
                self.assertEqual(ev_saved["generated_at"], "2026-12-23 08:45 IST")
                self.assertTrue(ev_saved["catch_up"])
                self.assertEqual(ev_saved["picks"][0]["overnight_status"], "KEEP")

                # 2) Double refresh immediately at 08:46 -> MUST NOT re-run evening or overnight or send duplicate Telegrams
                now_0846_ist = dt.datetime(2026, 12, 23, 8, 46, tzinfo=server.IST)
                res2 = server.execute_smart_refresh_sync(now=now_0846_ist, telegram=True, run_at="08:45,09:30,14:45,20:30")
                self.assertEqual(res2, [])
                self.assertEqual(len(sent_tg), 2)

                # 3) At 11:00 after confirm is marked done -> Refresh runs intraday only, leaving evening_picks untouched
                job.record_slot_done("2026-12-23", "confirm", "09:30 IST", trigger="auto 09:30 IST", mode="auto")
                ev_before = ev_path.read_text()
                now_1100 = dt.datetime(2026, 12, 23, 11, 0)
                now_1100_ist = dt.datetime(2026, 12, 23, 11, 0, tzinfo=server.IST)
                with patch.object(job, "now_ist", return_value=now_1100), patch("movers.time.time", return_value=9999999999.0):
                    res3 = server.execute_smart_refresh_sync(now=now_1100_ist, telegram=True, run_at="08:45,09:30,14:45,20:30")
                self.assertEqual([r["slot"] for r in res3], ["intraday"])
                self.assertEqual(ev_path.read_text(), ev_before)

    def test_pre_0845_refresh_and_wake_from_sleep_within_2h(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ss_path = tdir / "slot_state.json"
            ev_path = tdir / "evening_picks.json"
            with patch.object(movers, "SLOT_STATE_FILE", ss_path), \
                 patch.object(movers, "EVENING_FILE", ev_path):
                # At 08:30, 20:30 previous evening is due, 08:45 overnight is still pending
                now_0830 = dt.datetime(2026, 12, 23, 8, 30, tzinfo=server.IST)
                due = server.find_due_slots(now_0830, run_at="08:45,09:30,14:45,20:30")
                self.assertEqual([s for s, _, _ in due], ["evening"])
                st = job.session_slots_status(now_0830, run_at="08:45,09:30,14:45,20:30")
                by_s = {x["slot"]: x["status"] for x in st["slots"]}
                self.assertEqual(by_s["evening"], "missed")
                self.assertEqual(by_s["overnight"], "pending")

                # Wake from sleep at 21:45 (75m after 20:30, within 2h) -> catches up 20:30 evening
                now_wake = dt.datetime(2026, 12, 22, 21, 45, tzinfo=server.IST)
                wake_due = server.find_due_slots(now_wake, run_at="08:45,09:30,14:45,20:30", max_age_sec=server.MAX_LATE_CATCHUP_SEC)
                self.assertEqual([(s, hh) for s, hh, _ in wake_due], [("evening", "20:30")])

                # Wake >2h late (23:00 -> 150m after 20:30) -> outside 2h window -> not auto-caught-up
                now_very_late = dt.datetime(2026, 12, 22, 23, 0, tzinfo=server.IST)
                self.assertEqual(
                    server.find_due_slots(now_very_late, run_at="08:45,09:30,14:45,20:30", max_age_sec=server.MAX_LATE_CATCHUP_SEC),
                    [],
                )

    def test_catalyst_amount_sanity_and_strict_proposed_handling(self):
        # 1) KARURVYSYA-style implausible amount (>20% mcap / >100% rev) without multi-year timeline -> unverified
        bad = A.check_amount_sanity(239712.0, mcap_cr=30000.0, annual_rev_cr=12000.0, amount_kind="other", timeline=None, is_proposed=True)
        self.assertTrue(bad["unverified"])
        self.assertIsNone(bad["amt"])
        self.assertIn("amt unverified", bad["reason"])

        # Multi-year order book with explicit timeline AND not proposed IS permitted even >20% mcap
        multi = A.check_amount_sanity(8000.0, mcap_cr=25000.0, annual_rev_cr=12000.0, amount_kind="order_book", timeline="36 months", is_proposed=False)
        self.assertFalse(multi["unverified"])
        self.assertEqual(multi["amt"], 8000.0)

        # Full scan_universe check: KARURVYSYA must NOT enter picks/WATCH-ENTER, lands in avoid as amt unverified;
        # BPCL-style proposed Rs 3306cr notice must NOT become ENTER.
        d = dt.date(2026, 12, 22)
        bars = _bars(d, n=60, base=500.0)
        bench = _bars(d, n=60, base=25000.0)
        fil = [{"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10}]
        stocks = {
            "KARURVYSYA": {
                "sym": "KARURVYSYA", "name": "Karur Vysya Bank", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "22-Dec-2026 18:00:00", "desc": "Press Release", "attchmntText": "Bagging order worth Rs. 2,39,712 crore proposed"}],
            },
            "BPCL": {
                "sym": "BPCL", "name": "BPCL", "bars": bars, "filings": fil,
                "anns": [{"an_dt": "22-Dec-2026 18:10:00", "desc": "Regulatory Action", "attchmntText": "Received show-cause notice for proposed GST penalty of Rs. 900 crore, being contested"}],
            },
        }
        fo = {s: {"dte": 15, "lot": 500, "total_oi": 1e6, "total_chg": 0, "near_oi": 1e6, "near_chg": 0, "expiries": [], "trf_val": 5e9} for s in stocks}
        pol = {
            "overnight_catalyst": {"enabled": True, "score_threshold": 65.0},
            "brokerage_action": {"enabled": False}, "pre_results_anticipation": {"enabled": False},
            "results_pead": {"enabled": False}, "oi_quadrant": {"enabled": False},
            "sector_laggard": {"enabled": False}, "pullback_breakout": {"enabled": False}, "daily_momentum": {"enabled": False},
        }
        res = E.scan_universe(
            stocks, {"KARURVYSYA": "Banks", "BPCL": "Oil"}, bench,
            dt.datetime(2026, 12, 22, 20, 30), dt.datetime(2026, 12, 22, 15, 30),
            fo_bhav_today=fo, policy=pol,
        )
        self.assertEqual(res["picks"], [])
        self.assertEqual(res["by_group"]["catalyst"], [])
        av_map = {a["sym"]: a["reason"] for a in res["avoid"]}
        self.assertIn("amt unverified", av_map["KARURVYSYA"])
        # BPCL proposed penalty goes at most to catalyst_watch, never ENTER
        self.assertEqual([w["sym"] for w in res["catalyst_watch"]], ["BPCL"])

    def test_telegram_count_matches_listed_and_names_omitted_symbol(self):
        picks = [
            {
                "sym": s, "direction": "LONG", "engine": "overnight_catalyst", "engine_status": "PROVISIONAL",
                "score": 70 - i, "catalyst": f"Order Rs. 150 cr #{i}", "entry": 1000.0,
                "entry_zone": [995.0, 1005.0], "stop": 970.0, "target": 1060.0, "horizon": 3,
                "lot_size": 500, "approx_margin": 110000, "risk_per_lot": 15000, "exceeds_budget": True,
            }
            for i, s in enumerate(["SYM1", "SYM2", "SYM3", "SYM4", "SYM5", "KARURVYSYA"])
        ]
        txt = job.telegram_text({
            "generated_at": "2026-12-23 20:30 IST",
            "slot": "evening",
            "paper_trade": False,
            "by_group": {"pre_results": [], "brokerage": [], "catalyst": picks[:5], "daily_momentum": picks[5:]},
        })
        self.assertIn("🟡 <b>ENTER-WATCH (6, showing 5)</b>", txt)
        self.assertIn("omitted (1): KARURVYSYA", txt)
        for s in ["SYM1", "SYM2", "SYM3", "SYM4", "SYM5", "KARURVYSYA"]:
            self.assertIn(s, txt)

    def test_pre_v32_late_run_evening_picks_found_by_next_morning_overnight_and_confirm(self):
        """Regression test for 23 Dec 21:24 late-run bug:
        Pre-v3.2 evening scan saved `generated_at='2026-12-23 21:24 IST'`, `as_of_close='2026-12-22'`,
        `for_session='2026-12-23'` with picks. Next morning 24 Dec 08:45 overnight & 09:30 confirm must
        recognize those evening picks (not emit EVENING SCAN MISSED) and confirm them normally.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev_path = tdir / "evening_picks.json"
            ss_path = tdir / "slot_state.json"
            out_path = tdir / "radar.json"
            trk_path = tdir / "track.json"
            ts_path = tdir / "track_meta.json"
            oos_path = tdir / "oos.json"
            oos_path.write_text(json.dumps({
                "policy": {"brokerage_action": {"enabled": True, "status": "UNVALIDATED", "score_threshold": 55.0}},
                "engines": {},
            }))

            # Simulate exact pre-v3.2 late-run evening_picks.json (lagged as_of_close -> lagged for_session)
            ev_payload = {
                "generated_at": "2026-12-23 21:24 IST",
                "as_of_close": "2026-12-22",
                "for_session": "2026-12-23",
                "by_group": {
                    "pre_results": [],
                    "brokerage": [
                        {
                            "sym": "INFY", "name": "Infosys Ltd", "industry": "IT",
                            "direction": "LONG", "engine": "brokerage_action", "group": "brokerage",
                            "score": 78.0, "catalyst": "Nomura upgrade", "entry": 500.0,
                            "entry_zone": [498.0, 502.0], "stop": 490.0, "target": 520.0,
                            "horizon": 3, "lot_size": 400,
                        },
                        {
                            "sym": "TCS", "name": "TCS Ltd", "industry": "IT",
                            "direction": "SHORT", "engine": "brokerage_action", "group": "brokerage",
                            "score": 68.0, "catalyst": "Citi downgrade", "entry": 500.0,
                            "entry_zone": [498.0, 502.0], "stop": 510.0, "target": 480.0,
                            "horizon": 3, "lot_size": 175,
                        },
                    ],
                    "catalyst": [],
                    "daily_momentum": [],
                },
                "picks": [
                    {
                        "sym": "INFY", "name": "Infosys Ltd", "industry": "IT",
                        "direction": "LONG", "engine": "brokerage_action", "group": "brokerage",
                        "score": 78.0, "catalyst": "Nomura upgrade", "entry": 500.0,
                        "entry_zone": [498.0, 502.0], "stop": 490.0, "target": 520.0,
                        "horizon": 3, "lot_size": 400,
                    },
                ],
                "avoid": [],
            }
            ev_path.write_text(json.dumps(ev_payload))

            fnse = _mock_nse()
            fnse.fetch_live_quotes.return_value = (
                {
                    "INFY": {"last": 505.0, "open": 501.0, "prev": 500.0, "vwap": 502.0, "vol": 400000, "fetched_at": 9999999999.0, "time": "24-Dec-2026 09:30:00", "source": "nse"},
                },
                [],
            )
            fnse.live_oi_spurts.return_value = {"time": "24-Dec-2026 09:30:00", "data": {"INFY": {"doi": 0.04}}}
            now_0845 = dt.datetime(2026, 12, 24, 8, 45)
            now_0930 = dt.datetime(2026, 12, 24, 9, 30)

            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "SLOT_STATE_FILE", ss_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "OOS_PATH", oos_path), \
                 patch("llm.enabled", return_value=False), \
                 patch.dict(os.environ, {"RADAR_SLOT": "", "RADAR_ONLY": ""}, clear=False):
                # 1) Slot state migration recognizes 2026-12-23 21:24 IST as 2026-12-24 evening slot
                st0 = job.load_slot_state("2026-12-24")
                self.assertEqual(st0["slots"]["evening"]["status"], "done")

                # 2) 08:45 Overnight on 24 Dec finds both picks & renders KEEP/WATCH (no EVENING SCAN MISSED)
                with patch.object(job, "now_ist", return_value=now_0845):
                    j_ov = job.Job(slot_override="overnight")
                    j_ov.n = fnse
                    res_ov = j_ov.run()
                self.assertFalse(res_ov["evening_scan_missed"])
                self.assertEqual(len(res_ov["overnight_decisions"]), 2)
                msg_ov = job.telegram_text(res_ov)
                self.assertNotIn("EVENING SCAN MISSED", msg_ov)
                self.assertIn("KEEP INFY LONG", msg_ov)

                # 3) 09:30 Confirm on 24 Dec finds INFY (KEEP) and confirms it, while TCS stays WAIT
                with patch.object(job, "now_ist", return_value=now_0930), \
                     patch("movers.time.time", return_value=9999999999.0):
                    j_cf = job.Job(slot_override="confirm")
                    j_cf.n = fnse
                    res_cf = j_cf.run()
                self.assertFalse(res_cf["evening_scan_missed"])
                self.assertFalse(res_cf["no_picks_to_confirm"])
                by_s = {r["sym"]: r for r in res_cf["confirmations"]}
                self.assertEqual(by_s["INFY"]["action"], "ENTER")


if __name__ == "__main__":
    unittest.main()
