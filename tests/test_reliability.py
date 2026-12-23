import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import engines as E
import job
import movers
import nse
import server


class ReliabilityAndFallbackTests(unittest.TestCase):
    def test_missed_slot_late_run_detection_within_2_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            rpath = Path(tmp) / "radar.json"
            ss_path = Path(tmp) / "slot_state.json"
            ev_path = Path(tmp) / "evening_picks.json"
            run_at = "08:45,09:30,14:45,20:30"

            with patch.object(movers, "SLOT_STATE_FILE", ss_path), \
                 patch.object(movers, "EVENING_FILE", ev_path):
                # Server starts at 21:40 (70m after 20:30) and radar.json does not exist -> catches up 20:30
                now1 = dt.datetime(2026, 12, 22, 21, 40, tzinfo=server.IST)
                m1 = server.find_late_missed_slot(now1, run_at=run_at, radar_path=rpath)
                self.assertEqual(m1, dt.datetime(2026, 12, 22, 20, 30, tzinfo=server.IST))

                # Server starts > 2 hours late (22:45) -> does not catch up
                now2 = dt.datetime(2026, 12, 22, 22, 45, tzinfo=server.IST)
                self.assertIsNone(server.find_late_missed_slot(now2, run_at=run_at, radar_path=rpath))

                # If radar.json already ran at 20:31 >= 20:30 -> does not duplicate
                rpath.write_text(json.dumps({"generated_at": "2026-12-22 20:31 IST"}))
                self.assertIsNone(server.find_late_missed_slot(now1, run_at=run_at, radar_path=rpath))

            # Header formats late run cleanly
            txt = job.telegram_text({
                "generated_at": "2026-12-22 21:40 IST",
                "slot": "evening",
                "late_run": True,
                "paper_trade": False,
                "by_group": {"pre_results": [], "brokerage": [], "catalyst": [], "daily_momentum": []},
            })
            self.assertIn("late run 21:40 (20:30 Evening)", txt.splitlines()[0])

    def test_evening_no_trade_saves_evening_picks_and_sends_telegram_and_manual_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev_path = tdir / "evening_picks.json"
            out_path = tdir / "radar.json"
            trk_path = tdir / "track.json"
            ts_path = tdir / "track_meta.json"

            fnse = Mock()
            fnse.upstox = None
            fnse.requests_made = 0
            fnse._403_streak = 0
            fnse.fo_symbols.return_value = {"TCS": "TCS"}
            fnse.industries.return_value = {"TCS": {"industry": "IT", "name": "TCS"}}
            fnse.board_meetings.return_value = []
            fnse.nifty_history.return_value = [{"d": "2026-12-21", "o": 25000, "h": 25100, "l": 24900, "c": 25050, "pc": 25000, "v": 1}]
            fnse.announcements_all.return_value = ([], 0.0, "fake")
            fnse.brokerage_news.return_value = {"ok": False, "items": []}
            fnse.history.return_value = [{"d": "2026-12-21", "o": 4000, "h": 4020, "l": 3980, "c": 4000, "pc": 3990, "v": 1_000_000}]
            fnse.filings.return_value = []
            fnse.fo_bhav.return_value = {"TCS": {"lot": 175, "dte": 10, "total_oi": 1e6, "total_chg": 0, "trf_val": 5e9}}
            fnse.eq_bhav.return_value = {"TCS": {"turnover_cr": 100.0, "deliv_pct": 55.0}}
            fnse.get_json.return_value = {"CM": []}
            fnse.fetch_live_quotes.return_value = ({"TCS": {"last": 4005, "open": 4000, "prev": 4000, "vwap": 4002, "fetched_at": 9999999999.0, "time": "22-Dec-2026 12:30:00", "source": "nse"}}, [])
            fnse.live_oi_spurts.return_value = {}
            fnse.fo_movers.return_value = {"time": ""}
            fnse.live_nifty.return_value = None

            no_trade_scan = {
                "by_group": {"pre_results": [], "brokerage": [], "catalyst": [], "daily_momentum": []},
                "picks": [], "catalyst_watch": [], "catalyst_diag": {"announcements_seen": 12},
                "top_movers_board": [], "avoid": [], "disagreements": [], "abstain": True,
            }
            sent_msgs = []
            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 21, 20, 30)), \
                 patch("engines.scan_universe", return_value=no_trade_scan), \
                 patch("telegram.send", side_effect=lambda m: (sent_msgs.append(m), ["200"])[1]), \
                 patch.dict(os.environ, {"RADAR_SLOT": "evening", "RADAR_ONLY": ""}, clear=False):
                j = job.Job()
                j.n = fnse
                with patch.object(job, "Job", return_value=j):
                    res = job.main(send=True)

            self.assertTrue(ev_path.exists())
            ev_saved = json.loads(ev_path.read_text())
            self.assertEqual(ev_saved["picks"], [])
            self.assertTrue(ev_saved["abstain"])
            self.assertIn("Catalyst", ev_saved["no_trade_reasons"])
            self.assertEqual(len(sent_msgs), 1)
            self.assertIn("No trade", sent_msgs[0])

            # Confirm 08:45 distinguishes "evening ran NO TRADE" vs "evening scan missed"
            res_ov = {
                "generated_at": "2026-12-22 08:45 IST", "slot": "overnight",
                "no_picks_to_update": True, "evening_scan_missed": False,
                "global_overnight": {"summary_line": ""},
            }
            self.assertIn("20:30 ran: NO TRADE", job.telegram_text(res_ov))
            res_missed = dict(res_ov, evening_scan_missed=True)
            self.assertIn("EVENING SCAN MISSED", job.telegram_text(res_missed))

            # Manual intraday / BTST must NEVER overwrite evening_picks.json
            ev_before = ev_path.read_text()
            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 22, 12, 30)), \
                 patch("engines.scan_universe", return_value=no_trade_scan), \
                 patch("movers.time.time", return_value=9999999999.0), \
                 patch.dict(os.environ, {"RADAR_SLOT": "intraday", "RADAR_ONLY": ""}, clear=False):
                j2 = job.Job()
                j2.n = fnse
                j2.run()
            self.assertEqual(ev_path.read_text(), ev_before)

    def test_quote_fallback_upstox_to_nse_and_specific_stale_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            n = nse.NSE(Path(tmp) / "cache")
            mock_up = Mock()
            mock_up.enabled.return_value = True
            mock_up._universe = ["RELIANCE"]
            err = RuntimeError("unauthorized")
            err.response = Mock(status_code=401)
            mock_up.bulk_quotes.side_effect = err
            n.upstox = mock_up

            # 1) Upstox fails 401 -> NSE fallback succeeds cleanly
            nse_q = {"last": 1220.0, "open": 1230.0, "prev": 1235.0, "vwap": 1225.0, "vol": 1000, "time": "22-Dec-2026 09:30:00", "fetched_at": 9999999999.0, "source": "nse"}
            with patch("nse._live_quote_nse", return_value=nse_q):
                qs, errs = n.fetch_live_quotes(["RELIANCE"], ttl=60)
            self.assertIn("RELIANCE", qs)
            self.assertEqual(qs["RELIANCE"]["source"], "nse")
            self.assertEqual(errs, [])

            # 2) Both Upstox 401 AND NSE 403 fail -> specific reason reported in freshness & Telegram
            err403 = RuntimeError("HTTP 403 blocked")
            err403.response = Mock(status_code=403)
            with patch("nse._live_quote_nse", side_effect=err403):
                qs2, errs2 = n.fetch_live_quotes(["RELIANCE"], ttl=60)
            self.assertEqual(qs2, {})
            self.assertTrue(any("Upstox HTTP 401" in e for e in errs2))
            self.assertTrue(any("NSE HTTP 403" in e for e in errs2))

            fr = movers.check_freshness(dt.datetime(2026, 12, 22, 9, 30), live_quotes=qs2, require_live=True, quote_errors=errs2)
            self.assertTrue(fr["stale"])
            self.assertIn("Upstox HTTP 401 (token expired)", fr["reasons"][0])
            self.assertIn("NSE HTTP 403", fr["reasons"][0])

    def test_yahoo_global_quote_uses_prior_bar_not_float_rounded_same_close(self):
        # Reproduce Yahoo regularMarketPrice=7349.16 vs close[-1]=7349.160156 vs close[-2]=7301.33
        now_ts = int(dt.datetime(2026, 12, 22, 3, 15, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))).timestamp())
        prev_ts = int(dt.datetime(2026, 12, 19, 3, 15, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))).timestamp())
        payload = {
            "chart": {"result": [{
                "meta": {"regularMarketPrice": 7349.16, "regularMarketTime": now_ts},
                "timestamp": [prev_ts, now_ts],
                "indicators": {"quote": [{"close": [7301.330078125, 7349.16015625]}]},
            }]}
        }
        mock_resp = Mock()
        mock_resp.json.return_value = payload
        mock_resp.raise_for_status.return_value = None
        with patch("nse.requests.get", return_value=mock_resp):
            row = nse._fetch_yahoo_quote("^GSPC", "S&P")
        self.assertTrue(row["ok"])
        self.assertAlmostEqual(row["chg"], 7349.16 / 7301.330078125 - 1.0, places=4)
        self.assertEqual(row["as_of"], "22 Dec")

    def test_job_crash_sends_telegram_error_alert(self):
        sent = []
        with patch("job.Job") as mock_job, \
             patch("telegram.send", side_effect=lambda m: (sent.append(m), ["200"])[1]):
            mock_job.return_value.run.side_effect = RuntimeError("NSE fetch timeout")
            with self.assertRaises(RuntimeError):
                job.main(send=True, slot_override="evening")
        self.assertEqual(len(sent), 1)
        self.assertIn("Radar FAILED", sent[0])
        self.assertIn("NSE fetch timeout", sent[0])


if __name__ == "__main__":
    unittest.main()
