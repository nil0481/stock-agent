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

    def test_btst_eval_handles_2day_oi_breakdown_below_50dma(self):
        fake_job = Mock()
        x = {"name": "City Union Bank Ltd.", "filings": []}
        t = {"close": 213.0, "atr": 10.0, "sma50": 226.4, "r21": -0.05}
        # Below 50-DMA with 1-day OI only -> skipped
        self.assertIsNone(movers._btst_eval(fake_job, x, "CUB", -0.055, -0.08, 226.4, 213.0, t, 0.08, True, "now", prev_doi=0.02))
        # Below 50-DMA with 2-day consecutive OI surge (>+10% prev, >+5% today) -> STRONG SELL btst-sell-2d (2d)
        sig = movers._btst_eval(fake_job, x, "CUB", -0.055, -0.08, 226.4, 213.0, t, 0.08, True, "now", prev_doi=0.18)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["signal"], "STRONG SELL")
        self.assertEqual(sig["kind"], "btst-sell-2d")
        self.assertEqual(sig["horizon"], 2)

    def test_live_news_signals_catches_brokerage_downgrade(self):
        today = dt.date(2026, 12, 4)
        bars = [{"d": (today - dt.timedelta(days=40 - i)).isoformat(), "o": 230.0, "h": 235.0, "l": 225.0, "c": 230.0, "pc": 230.0, "v": 1000000} for i in range(40)]
        j = job.Job(progress=lambda _: None)
        j.now = dt.datetime(2026, 12, 4, 13, 0)
        j.today = today
        j.holidays = set()
        j.stocks = {"CUB": {"sym": "CUB", "name": "City Union Bank Ltd.", "bars": bars, "filings": [], "anns": [], "events": []}}
        j.n = Mock()
        j.n.fo_movers.return_value = {"time": "04-Dec-2026 13:00:00", "gainers": [], "losers": [{"sym": "CUB", "chg": -0.025, "ltp": 220.0}]}
        j.n.live_oi_spurts.return_value = {"data": {"CUB": {"doi": 0.06}}}
        j.n.news_10d.return_value = ["Fri 04 Dec 09:35: Investec downgrades City Union Bank to Hold, cuts target to Rs 245"]
        j.n.live_quote.return_value = {"last": 220.0, "chg": -0.025, "open": 224.8, "prev": 225.4, "time": "04-Dec-2026 13:00:00"}
        with patch.object(llm, "extract_catalysts", return_value={"CUB": {"event_type": "rating", "direction": "negative", "amount_cr": None, "timeline": None, "counterparty": "Investec", "guidance": "none", "material": True, "summary": "Investec downgraded to Hold on gold-loan slowdown."}}):
            sigs = j.live_news_signals(set())
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0]["sym"], "CUB")
        self.assertEqual(sigs[0]["signal"], "SELL")
        self.assertEqual(sigs[0]["kind"], "news-short")
        self.assertEqual(sigs[0]["horizon"], 1)

    def test_live_news_signals_skips_extended_chase_and_uses_realistic_atr_levels(self):
        today = dt.date(2026, 12, 4)
        # Extended +20% 21d stock up +4.6% today -> must NOT chase BUY
        bars = []
        px = 134.0
        for i in range(40):
            pc = px
            px = px * (1.009 if i >= 18 else 1.0)
            bars.append({"d": (today - dt.timedelta(days=40 - i)).isoformat(), "o": px, "h": px + 2, "l": px - 2, "c": px, "pc": pc, "v": 1000000})
        j = job.Job(progress=lambda _: None)
        j.now = dt.datetime(2026, 12, 4, 13, 30)
        j.today = today
        j.holidays = set()
        j.stocks = {"BANKINDIA": {"sym": "BANKINDIA", "name": "Bank of India", "bars": bars, "filings": [], "anns": [], "events": []}}
        j.n = Mock()
        j.n.fo_movers.return_value = {"time": "04-Dec-2026 13:30:00", "gainers": [{"sym": "BANKINDIA", "chg": 0.046, "ltp": 168.4}], "losers": []}
        j.n.live_oi_spurts.return_value = {"data": {"BANKINDIA": {"doi": 0.05}}}
        with patch.object(llm, "extract_catalysts", return_value={}):
            sigs = j.live_news_signals(set())
        self.assertEqual(sigs, [])
        self.assertTrue(any("skipped BUY chase" in msg for msg in j.filtered_events))
        # Verify gap-risk-aware ATR levels (>= 2:1 R:R for catalysts)
        lv_std = A.levels("BUY", {"close": 100.0, "atr": 4.0}, engine="pullback_breakout", horizon=3)
        lv_cat = A.levels("BUY", {"close": 100.0, "atr": 4.0}, engine="overnight_catalyst", horizon=3)
        self.assertGreaterEqual(lv_std["rr"], 1.5)
        self.assertEqual(lv_std["stop"], 94.0)
        self.assertEqual(lv_std["target"], 110.0)
        self.assertEqual(lv_cat["stop"], 92.8)
        self.assertEqual(lv_cat["target"], 112.8)


if __name__ == "__main__":
    unittest.main()
