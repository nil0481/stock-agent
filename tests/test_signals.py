import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import analysis as A
import job
import llm
import movers
import server


class SignalAndGuardTests(unittest.TestCase):
    def test_amount_cr_parses_bare_rupees_and_ignores_tiny_refs(self):
        self.assertAlmostEqual(A.amount_cr("received a Rs. 33,83,606 tax demand"), 0.3383606)
        self.assertIsNone(A.amount_cr("face value of Rs. 10 per share"))
        self.assertAlmostEqual(A.amount_cr("order worth Rs. 450 crore"), 450.0)

    def test_is_split_bar_detects_bonus_or_split_only(self):
        self.assertTrue(A.is_split_bar({"o": 911, "c": 950.5, "pc": 1813.9}))
        self.assertFalse(A.is_split_bar({"o": 1342.9, "c": 1274.8, "pc": 1327.6}))

    def test_quarter_facts_computes_pat_qoq_and_strong_qtr(self):
        qs = [
            {"qe": "2026-09-30", "rev_cr": 1200, "pat_cr": 150},
            {"qe": "2026-06-30", "rev_cr": 1100, "pat_cr": 120},
            {"qe": "2026-03-31", "rev_cr": 1050, "pat_cr": 110},
            {"qe": "2025-12-31", "rev_cr": 1000, "pat_cr": 100},
            {"qe": "2025-09-30", "rev_cr": 1000, "pat_cr": 100},
        ]
        qf = A.quarter_facts(qs)
        self.assertAlmostEqual(qf["pat_qoq"], 0.25)
        self.assertTrue(qf["strong_qtr"])

    def test_signal_from_demotes_pre_results_to_watch_only(self):
        self.assertIsNone(A.signal_from(None, {"total": 20, "momentum": 0}, {}))
        self.assertEqual(A.signal_from("A", {"total": 80, "momentum": 10}, {}), "WATCH")
        self.assertEqual(A.signal_from("B", {"total": 68, "momentum": 10}, {}), "WATCH")
        self.assertEqual(A.signal_from("D", {"total": 50, "momentum": 8}, {}), "WATCH")

    def test_extract_catalysts_validates_numbers_and_caches(self):
        items = [{"id": "DELHIVERY", "text": "Delhivery awarded order worth Rs. 51.88 cr over 24 months from NHAI."}]
        bad = Mock()
        bad.json.return_value = {"choices": [{"message": {"content": '[{"id":"DELHIVERY","event_type":"order","direction":"positive","amount_cr":999,"timeline":"24 months","counterparty":"NHAI","guidance":"none","material":true,"summary":"Won Rs. 999 cr order."}]'}, "finish_reason": "stop"}]}
        good = Mock()
        good.json.return_value = {"choices": [{"message": {"content": '[{"id":"DELHIVERY","event_type":"order","direction":"positive","amount_cr":51.88,"timeline":"24 months","counterparty":"NHAI","guidance":"none","material":true,"summary":"Won Rs. 51.88 cr NHAI order over 24 months."}]'}, "finish_reason": "stop"}]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"FREEMODEL_API_KEY": "k1", "OPENAI_API_KEY": "k2"}, clear=True), \
                 patch.object(llm, "_cache", {}), \
                 patch.object(llm, "CACHE_FILE", Path(tmp) / "c.json"), \
                 patch.object(llm.requests, "post", side_effect=[bad, good]):
                res = llm.extract_catalysts(items)
        self.assertEqual(res["DELHIVERY"]["event_type"], "order")
        self.assertAlmostEqual(res["DELHIVERY"]["amount_cr"], 51.88)
        self.assertEqual(res["DELHIVERY"]["counterparty"], "NHAI")
        self.assertTrue(res["DELHIVERY"]["material"])

    def test_telegram_text_renders_top5_format_and_no_trade(self):
        pick = {
            "sym": "TCS",
            "direction": "LONG",
            "engine": "overnight_catalyst",
            "catalyst": "Won Rs. 2,500 cr deal",
            "entry": 4000.0,
            "entry_zone": [3985.0, 4015.0],
            "stop": 3910.0,
            "target": 4160.0,
            "horizon": 3,
            "prob_move": 0.62,
            "expected_move": 0.018,
            "invalidation": "Gap fails below VWAP",
            "action": "ENTER",
            "confirm_reason": "Confirmed LONG above VWAP",
        }
        txt = job.telegram_text({
            "generated_at": "2026-12-21 09:30 IST",
            "slot": "confirm",
            "paper_trade": True,
            "for_session": "2026-12-21",
            "abstain": False,
            "top5": [pick],
            "scorecard": [{"sym": "TCS", "direction": "LONG", "action": "ENTER", "entry": 4000.0, "current": 4050.0, "net_ret": 0.011, "excess_vs_nifty": 0.008}],
            "avoid": [{"sym": "INFY", "reason": "already moved +6.2% today"}],
            "watch": [{"sym": "WIPRO", "results_date": "2026-12-24"}],
        })
        self.assertIn("TCS LONG", txt)
        self.assertIn("overnight_catalyst", txt)
        self.assertIn("3,985.00–4,015.00", txt)
        self.assertIn("Stop: 3,910.00", txt)
        self.assertIn("Target: 4,160.00", txt)
        self.assertIn("3d", txt)
        self.assertIn("P=62% (exp +1.80%)", txt)
        self.assertNotIn("Inv:", txt)
        self.assertIn("Yesterday's Scorecard", txt)
        self.assertIn("Pre-Results WATCH (no BUY)", txt)

        txt_abstain = job.telegram_text({
            "generated_at": "2026-12-21 20:30 IST",
            "slot": "evening",
            "abstain": True,
            "top5": [],
        })
        self.assertIn("NO TRADE", txt_abstain)

    def test_slot_for_matches_two_stage_schedule(self):
        self.assertEqual(job.slot_for(dt.time(8, 45)), "evening")
        self.assertEqual(job.slot_for(dt.time(9, 30)), "confirm")
        self.assertEqual(job.slot_for(dt.time(14, 45)), "btst")
        self.assertEqual(job.slot_for(dt.time(20, 30)), "evening")

    def test_server_skips_missed_slots_and_stale_auto_telegram(self):
        t0 = dt.datetime(2026, 12, 3, 15, 0, tzinfo=server.IST)
        self.assertFalse(server.is_missed_slot(t0, t0 + dt.timedelta(minutes=1)))
        self.assertTrue(server.is_missed_slot(t0, t0 + dt.timedelta(hours=4)))
        self.assertFalse(server.should_send_telegram("auto 14:45 IST", True, t0, t0 + dt.timedelta(hours=2)))
        self.assertTrue(server.should_send_telegram("auto 14:45 IST", True, t0, t0 + dt.timedelta(minutes=5)))
        self.assertTrue(server.should_send_telegram("manual refresh", True, t0, t0 + dt.timedelta(hours=2)))

    def test_add_log_records_timestamped_lines(self):
        server.logs.clear()
        server.add_log("test live log")
        self.assertEqual(len(server.logs), 1)
        self.assertIn("IST] test live log", server.logs[0])

    def test_atr_trade_levels_respect_direction_and_gap_risk(self):
        lv_std = A.trade_levels("LONG", 100.0, 4.0, engine="pullback_breakout", horizon=3)
        lv_cat = A.trade_levels("SHORT", 100.0, 4.0, engine="overnight_catalyst", horizon=3)
        self.assertEqual(lv_std["stop"], 94.0)
        self.assertEqual(lv_std["target"], 108.0)
        self.assertGreaterEqual(lv_std["rr"], 1.25)
        self.assertEqual(lv_cat["stop"], 106.4)
        self.assertEqual(lv_cat["target"], 91.6)
        self.assertEqual(lv_cat["entry_zone"], [99.0, 101.0])


if __name__ == "__main__":
    unittest.main()
