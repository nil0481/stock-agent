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

    def test_signal_from_does_not_emit_pre_results_sell(self):
        self.assertIsNone(A.signal_from(None, {"total": 20, "momentum": 0}, {}))
        self.assertEqual(A.signal_from("A", {"total": 80, "momentum": 10}, {}), "STRONG BUY")

    def test_judge_dossiers_validates_numbers_and_caches(self):
        items = [{"id": "DELHIVERY", "text": "Delhivery 10d +6.5%, PAT +27% QoQ, claimant Rs. 51.88 cr."}]
        bad = Mock()
        bad.json.return_value = {"choices": [{"message": {"content": '[{"id":"DELHIVERY","verdict":"bullish","conviction":"medium","material":true,"line":"Stock up 99%."}]'}, "finish_reason": "stop"}]}
        good = Mock()
        good.json.return_value = {"choices": [{"message": {"content": '[{"id":"DELHIVERY","verdict":"bullish","conviction":"medium","material":true,"line":"Claimant for Rs. 51.88 cr with PAT +27% QoQ and 10d +6.5% trend."}]'}, "finish_reason": "stop"}]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"FREEMODEL_API_KEY": "k1", "OPENAI_API_KEY": "k2"}, clear=True), \
                 patch.object(llm, "_cache", {}), \
                 patch.object(llm, "CACHE_FILE", Path(tmp) / "c.json"), \
                 patch.object(llm.requests, "post", side_effect=[bad, good]):
                res = llm.judge_dossiers(items)
        self.assertEqual(res["DELHIVERY"]["verdict"], "bullish")
        self.assertTrue(res["DELHIVERY"]["material"])

    def test_telegram_text_caps_total_predictions_at_10(self):
        sigs = [
            {
                "signal": "BUY", "name": f"Stock {i}", "sym": f"SYM{i}",
                "cmp": 100.0, "target": 110.0, "stop": 95.0,
                "kind": "open-long", "horizon": 3,
                "event_date": "Tue 01 Dec 2026, 09:30", "event_kind": "Open + OI confirmation",
                "why": "Confirmed breakout",
            }
            for i in range(8)
        ]
        likely = [
            {"sym": f"LIK{i}", "name": f"Likely {i}", "p": 0.24, "lean": "EITHER",
             "why": "futures OI +20%", "for_session": "2026-12-02", "as_of": "2026-12-01"}
            for i in range(8)
        ]
        txt = job.telegram_text({
            "generated_at": "2026-12-01 09:30 IST",
            "slot": "open",
            "signals": sigs,
            "likely": likely,
        })
        self.assertIn("Signals (8/10 max picks)", txt)
        self.assertIn("(2 watch picks, total cap 10", txt)
        self.assertIn("Stock 7", txt)
        self.assertIn("Likely 1", txt)
        self.assertNotIn("Likely 2", txt)

    def test_slot_for_matches_new_schedule(self):
        self.assertEqual(job.slot_for(dt.time(8, 45)), "morning")
        self.assertEqual(job.slot_for(dt.time(9, 30)), "open")
        self.assertEqual(job.slot_for(dt.time(14, 0)), "btst")

    def test_server_skips_missed_slots_and_stale_auto_telegram(self):
        t0 = dt.datetime(2026, 12, 3, 15, 0, tzinfo=server.IST)
        self.assertFalse(server.is_missed_slot(t0, t0 + dt.timedelta(minutes=1)))
        self.assertTrue(server.is_missed_slot(t0, t0 + dt.timedelta(hours=4)))
        self.assertFalse(server.should_send_telegram("auto 14:00 IST", True, t0, t0 + dt.timedelta(hours=2)))
        self.assertTrue(server.should_send_telegram("auto 14:00 IST", True, t0, t0 + dt.timedelta(minutes=5)))
        self.assertTrue(server.should_send_telegram("manual refresh", True, t0, t0 + dt.timedelta(hours=2)))

    def test_add_log_records_timestamped_lines(self):
        server.logs.clear()
        server.add_log("test live log")
        self.assertEqual(len(server.logs), 1)
        self.assertIn("IST] test live log", server.logs[0])


if __name__ == "__main__":
    unittest.main()
