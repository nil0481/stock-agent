import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import job
import movers
from nse import NSE


class _FakeNSE:
    upstox = None
    requests_made = 0
    _403_streak = 0

    def __init__(self, anns=None, global_ctx=None, fail_global=False):
        self._anns = anns or []
        self._global_ctx = global_ctx
        self._fail_global = fail_global
        self.cache = {}

    def fo_symbols(self):
        return {"RELIANCE": "Reliance Industries", "TCS": "Tata Consultancy Services", "BPCL": "BPCL"}

    def industries(self):
        return {
            "RELIANCE": {"industry": "Oil Gas & Consumable Fuels", "name": "Reliance Industries"},
            "TCS": {"industry": "Information Technology", "name": "Tata Consultancy Services"},
            "BPCL": {"industry": "Oil Gas & Consumable Fuels", "name": "BPCL"},
        }

    def board_meetings(self):
        return []

    def nifty_history(self, start, end):
        return [{"d": "2026-12-18", "o": 25000, "h": 25100, "l": 24900, "c": 25050, "pc": 25000, "v": 1}]

    def announcements_all(self, frm, to, ttl=1800, allow_stale=True):
        return self._anns, 10.0, "fake_all_feed"

    def history(self, sym, start):
        return [{"d": "2026-12-18", "o": 1000, "h": 1010, "l": 990, "c": 1000, "pc": 995, "v": 1_000_000}]

    def filings(self, sym, ttl=86400):
        return [
            {"qe": "2026-09-30", "when": "2026-11-10T18:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10},
            {"qe": "2026-06-30", "when": "2026-08-10T18:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10},
            {"qe": "2026-03-31", "when": "2026-05-10T18:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10},
            {"qe": "2025-12-31", "when": "2026-02-10T18:00:00", "rev_cr": 1000.0, "pat_cr": 100.0, "paidup": 1e9, "fv": 10},
        ]

    def xbrl_numbers(self, url):
        return {}

    def fo_bhav(self, d_iso):
        return {
            "RELIANCE": {"lot": 250, "dte": 10, "total_oi": 1e6, "total_chg": 50000, "near_oi": 1e6, "near_chg": 50000, "expiries": [], "trf_val": 5e9},
            "TCS": {"lot": 175, "dte": 10, "total_oi": 1e6, "total_chg": 50000, "near_oi": 1e6, "near_chg": 50000, "expiries": [], "trf_val": 5e9},
            "BPCL": {"lot": 1800, "dte": 10, "total_oi": 1e6, "total_chg": 50000, "near_oi": 1e6, "near_chg": 50000, "expiries": [], "trf_val": 5e9},
        }

    def eq_bhav(self, d_iso):
        return {}

    def live_nifty(self):
        return None

    def live_quote(self, sym, ttl=60):
        return None

    def get_json(self, url, ttl):
        return {"CM": []}

    def global_overnight(self, ttl=600):
        if self._fail_global:
            raise RuntimeError("network down")
        return self._global_ctx or {
            "sp500": {"chg": 0.002, "display": "S&P +0.2%"},
            "nasdaq": {"chg": 0.001, "display": "Nasdaq +0.1%"},
            "crude": {"chg": 0.003, "display": "Brent $85.00 (+0.3%)"},
            "usdinr": {"chg": 0.0, "display": "USDINR 85.00 (+0.0%)"},
            "gift_nifty": {"chg": None, "display": "GIFT Nifty n/a"},
            "summary_line": "S&P +0.2% | Nasdaq +0.1% | Brent $85.00 (+0.3%) | USDINR 85.00 (+0.0%) | GIFT Nifty n/a",
            "ok_any": True,
        }


class OvernightSlotTests(unittest.TestCase):
    def test_slot_for_boundaries(self):
        self.assertEqual(job.slot_for(dt.time(8, 29)), "evening")
        self.assertEqual(job.slot_for(dt.time(8, 30)), "overnight")
        self.assertEqual(job.slot_for(dt.time(8, 45)), "overnight")
        self.assertEqual(job.slot_for(dt.time(9, 14)), "overnight")
        self.assertEqual(job.slot_for(dt.time(9, 15)), "confirm")

    def test_overnight_no_evening_picks_outputs_no_picks_to_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev_path = tdir / "evening_picks.json"
            out_path = tdir / "radar.json"
            trk_path = tdir / "track.json"
            ts_path = tdir / "track_meta.json"
            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 21, 8, 45)), \
                 patch("engines.scan_universe", side_effect=AssertionError("must not run evening scan")), \
                 patch.dict(os.environ, {"RADAR_SLOT": "overnight", "RADAR_ONLY": ""}, clear=False):
                j = job.Job()
                j.n = _FakeNSE()
                res = j.run()

            self.assertEqual(res["slot"], "overnight")
            self.assertEqual(res["slot_label"], "08:45 Overnight Update")
            self.assertTrue(res["no_picks_to_update"])
            self.assertFalse(ev_path.exists())
            msg = job.telegram_text(res)
            self.assertIn("NO PICKS TO UPDATE", msg)
            self.assertNotIn("Invalidation", msg)

    def test_adverse_announcement_cancels_pick_and_confirm_drops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev_path = tdir / "evening_picks.json"
            out_path = tdir / "radar.json"
            trk_path = tdir / "track.json"
            ts_path = tdir / "track_meta.json"
            ev_payload = {
                "generated_at": "2026-12-20 20:30 IST",
                "as_of_close": "2026-12-18",
                "for_session": "2026-12-21",
                "by_group": {
                    "catalyst": [
                        {
                            "sym": "RELIANCE", "name": "Reliance Industries", "industry": "Oil Gas & Consumable Fuels",
                            "direction": "LONG", "engine": "overnight_catalyst", "group": "catalyst",
                            "score": 78.0, "catalyst": "Order win", "entry": 1000.0, "entry_zone": [995.0, 1005.0],
                            "stop": 970.0, "target": 1060.0, "horizon": 3, "lot_size": 250,
                        },
                        {
                            "sym": "TCS", "name": "TCS", "industry": "Information Technology",
                            "direction": "LONG", "engine": "oi_quadrant", "group": "daily_momentum",
                            "score": 70.0, "catalyst": "Long buildup", "entry": 2000.0, "entry_zone": [1990.0, 2010.0],
                            "stop": 1970.0, "target": 2060.0, "horizon": 3, "lot_size": 175,
                        },
                    ],
                    "pre_results": [], "brokerage": [], "daily_momentum": [],
                },
                "picks": [
                    {
                        "sym": "RELIANCE", "name": "Reliance Industries", "industry": "Oil Gas & Consumable Fuels",
                        "direction": "LONG", "engine": "overnight_catalyst", "group": "catalyst",
                        "score": 78.0, "catalyst": "Order win", "entry": 1000.0, "entry_zone": [995.0, 1005.0],
                        "stop": 970.0, "target": 1060.0, "horizon": 3, "lot_size": 250,
                    },
                    {
                        "sym": "TCS", "name": "TCS", "industry": "Information Technology",
                        "direction": "LONG", "engine": "oi_quadrant", "group": "daily_momentum",
                        "score": 70.0, "catalyst": "Long buildup", "entry": 2000.0, "entry_zone": [1990.0, 2010.0],
                        "stop": 1970.0, "target": 2060.0, "horizon": 3, "lot_size": 175,
                    },
                ],
                "avoid": [],
            }
            ev_path.write_text(json.dumps(ev_payload))

            anns = [
                {
                    "symbol": "RELIANCE",
                    "an_dt": "21-Dec-2026 07:45:00",
                    "desc": "Penalty / regulatory action",
                    "attchmntText": "SEBI imposes penalty and investigation fraud order Rs 500 crore",
                },
                {
                    "symbol": "BPCL",
                    "an_dt": "21-Dec-2026 08:10:00",
                    "desc": "Contract / Order",
                    "attchmntText": "Company bags major export order worth Rs 2500 crore",
                },
            ]
            # Seed one closed ENTER row so we confirm overnight logging doesn't alter main ENTER cumulative stats
            trk_path.write_text(json.dumps([
                {
                    "sym": "INFY", "direction": "LONG", "engine": "results_pead", "slot_group": "evening_confirm",
                    "action": "ENTER", "entry_date": "2026-12-18", "entry_time": "09:30",
                    "first_seen": "2026-12-18 09:30", "entry": 1500.0, "stop": 1460.0, "target": 1580.0,
                    "horizon": 3, "closed": "2026-12-20", "exit": 1545.0, "net_ret": 0.0285,
                    "excess_vs_nifty": 0.02, "exit_reason": "horizon",
                }
            ]))
            ts_path.write_text(json.dumps({"start_date": "2026-12-18"}))

            with patch.object(movers, "EVENING_FILE", ev_path), \
                 patch.object(movers, "TRACK", trk_path), \
                 patch.object(movers, "TRACK_META", ts_path), \
                 patch.object(job, "OUT", out_path), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 21, 8, 45)), \
                 patch("llm.enabled", return_value=False), \
                 patch.dict(os.environ, {"RADAR_SLOT": "overnight", "RADAR_ONLY": ""}, clear=False):
                j = job.Job()
                j.n = _FakeNSE(anns=anns)
                res = j.run()

            by_sym = {d["sym"]: d for d in res["overnight_decisions"]}
            self.assertEqual(by_sym["RELIANCE"]["overnight_status"], "CANCEL")
            self.assertIn("Adverse overnight filing", by_sym["RELIANCE"]["overnight_reason"])
            self.assertEqual(by_sym["TCS"]["overnight_status"], "KEEP")

            # New overnight catalyst on BPCL goes ONLY to new_catalyst_watch, never evening picks
            self.assertEqual([w["sym"] for w in res["new_catalyst_watch"]], ["BPCL"])
            updated_ev = json.loads(ev_path.read_text())
            self.assertEqual([p["sym"] for p in updated_ev["picks"]], ["RELIANCE", "TCS"])
            self.assertEqual(updated_ev["picks"][0]["overnight_status"], "CANCEL")

            # Cumulative ENTER tracker stats remain untouched (still n=1, open=0)
            self.assertEqual(res["track_summary"]["n"], 1)
            self.assertEqual(res["track_summary"]["open"], 0)
            trk_rows = json.loads(trk_path.read_text())
            self.assertTrue(any(r["sym"] == "RELIANCE" and r["slot_group"] == "overnight" and r["action"] == "CANCEL" for r in trk_rows))

            msg = job.telegram_text(res)
            self.assertIn("08:45 Overnight Update", msg)
            self.assertIn("CANCEL", msg)
            self.assertIn("New Overnight Catalyst WATCH", msg)
            self.assertIn("BPCL", msg)
            self.assertNotIn("Invalidation", msg)

            # Now simulate 09:30 confirmation: CANCEL pick becomes DROP with overnight reason; KEEP pick confirms
            now_0930 = dt.datetime(2026, 12, 21, 9, 30)
            live_q = {
                "TCS": {"last": 2010.0, "open": 2005.0, "prev": 2000.0, "vwap": 2006.0, "vol": 200_000, "fetched_at": 9999999999.0, "time": "21-Dec-2026 09:30:00", "source": "upstox"},
            }
            fake_job = type("J", (), {"stocks": {"RELIANCE": {"bars": _FakeNSE().history("RELIANCE", None)}, "TCS": {"bars": [{"d": "2026-12-18", "o": 1990, "h": 2010, "l": 1980, "c": 2000, "v": 1_000_000}]}}})()
            with patch("movers.time.time", return_value=9999999999.0):
                crows, _ = movers.confirm_picks(
                    fake_job, updated_ev["picks"], live_q, {"data": {"TCS": {"doi": 0.04}}, "time": "21-Dec-2026 09:30:00"},
                    _FakeNSE().fo_bhav("2026-12-18"), now_0930, ann_age_sec=10.0,
                )
            c_map = {r["sym"]: r for r in crows}
            self.assertEqual(c_map["RELIANCE"]["action"], "DROP")
            self.assertIn("Overnight CANCEL", c_map["RELIANCE"]["confirm_reason"])
            self.assertEqual(c_map["TCS"]["action"], "ENTER")

    def test_global_source_failure_shows_na_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            n = NSE(tdir / "cache")
            with patch("nse.requests.get", side_effect=OSError("DNS failed")):
                g = n.global_overnight(ttl=0)
            self.assertFalse(g["ok_any"])
            self.assertIn("S&P n/a", g["summary_line"])
            self.assertIn("GIFT Nifty n/a", g["summary_line"])

            # Also ensure Job.run(overnight) handles global_overnight raising cleanly
            with patch.object(movers, "EVENING_FILE", tdir / "evening_picks.json"), \
                 patch.object(movers, "TRACK", tdir / "track.json"), \
                 patch.object(movers, "TRACK_META", tdir / "track_meta.json"), \
                 patch.object(job, "OUT", tdir / "radar.json"), \
                 patch.object(job, "now_ist", return_value=dt.datetime(2026, 12, 21, 8, 45)), \
                 patch.dict(os.environ, {"RADAR_SLOT": "overnight"}, clear=False):
                j = job.Job()
                j.n = _FakeNSE(fail_global=True)
                res = j.run()
            msg = job.telegram_text(res)
            self.assertIn("S&amp;P n/a", msg)


if __name__ == "__main__":
    unittest.main()
