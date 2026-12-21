import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import job


class TelegramReadabilitySnapshotTests(unittest.TestCase):
    def test_evening_snapshot_compact_under_25_lines_with_enter_and_enter_watch(self):
        p_enter = {
            "sym": "CROMPTON",
            "direction": "LONG",
            "engine": "overnight_catalyst",
            "engine_status": "PROVISIONAL",
            "engine_oos_n": 71,
            "engine_oos_win": 0.62,
            "engine_oos_net": 0.0045,
            "score": 65,
            "catalyst": "Order Rs. 125 cr (0.9% mcap)",
            "entry": 225.0,
            "entry_zone": [223.5, 228.0],
            "stop": 211.6,
            "target": 244.3,
            "horizon": 3,
            "lot_size": 2150,
            "approx_margin": 95000,
            "risk_per_lot": 9200,
            "exceeds_budget": False,
            "invalidation": "Close below stop 211.6",
        }
        p_watch_budget = {
            "sym": "OIL",
            "direction": "SHORT",
            "engine": "brokerage_action",
            "engine_status": "UNVALIDATED",
            "score": 67,
            "catalyst": "Citi downgrade target cut 15% with weak downstream margin",
            "entry": 424.0,
            "entry_zone": [421.6, 426.1],
            "stop": 437.2,
            "target": 406.1,
            "horizon": 3,
            "lot_size": 1400,
            "approx_margin": 131000,
            "risk_per_lot": 18700,
            "exceeds_budget": True,
            "invalidation": "Close above stop 437.2",
        }
        txt = job.telegram_text({
            "generated_at": "2026-12-21 20:30 IST",
            "slot": "evening",
            "paper_trade": False,
            "by_group": {
                "pre_results": [],
                "brokerage": [p_watch_budget],
                "catalyst": [p_enter],
                "daily_momentum": [],
            },
            "catalyst_watch": [
                {"sym": "BPCL", "direction": "SHORT", "score": 52, "catalyst": "show-cause Rs. 3,306 cr GST notice"},
                {"sym": "ABB", "direction": "LONG", "score": 50, "catalyst": "Order Rs. 271 cr"},
                {"sym": "INFY", "direction": "LONG", "score": 49, "catalyst": "Deal win extension"},
                {"sym": "WIPRO", "direction": "LONG", "score": 48, "catalyst": "Platform launch"},
            ],
            "wait_drop": [
                {"sym": "BSE", "direction": "LONG", "engine": "oi_quadrant", "action": "WAIT", "confirm_reason": "vol pace 0.7x < 1.1x"},
                {"sym": "LTF", "direction": "LONG", "engine": "results_pead", "action": "DROP", "confirm_reason": "gapped against stop"},
            ],
            "avoid": [
                {"sym": "SOLARINDS", "reason": "already moved +6.2% today"},
                {"sym": "CGPOWER", "reason": "below min liquidity"},
            ],
            "track_summary": {"tracking_start_date": "2026-12-21", "n": 0, "open": 6, "win_rate": None, "avg_net": None},
        })

        lines = txt.splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertTrue(lines[0].startswith("📡 <b>F&amp;O Radar (LIVE)</b> · 20:30 Evening · 21 Dec"))
        self.assertIn("✅ <b>ENTER (1)</b>", txt)
        self.assertIn("🟡 <b>ENTER-WATCH (1)</b>", txt)
        self.assertNotIn("No ENTER today", txt)
        self.assertIn("Margin ₹95.0k · SL risk ₹9.2k", txt)
        self.assertIn("Margin ₹1.31L · SL risk ₹18.7k ⚠️ over budget", txt)
        self.assertIn("UNVALIDATED", txt)
        self.assertNotIn("n=71", txt)
        self.assertIn("👀 <b>WATCH</b>: BPCL SHORT", txt)
        self.assertIn("+1 more", txt)
        self.assertIn("⏳ <b>WAIT/DROP</b>: BSE, LTF (2)", txt)
        self.assertNotIn("vol pace 0.7x", txt)
        self.assertNotIn("gapped against stop", txt)
        self.assertIn("🚫 <b>No trade</b>: Pre-Results, Daily Momentum", txt)
        self.assertNotIn("SOLARINDS", txt)
        self.assertNotIn("CGPOWER", txt)
        self.assertNotIn("Invalidation", txt)
        self.assertIn("📊 <b>Tracker</b>: ENTER 6 open · 0 closed · win — · net —", txt)

    def test_confirm_zero_plain_enter_shows_watch_only_warning_and_short_tags(self):
        p_ew = {
            "sym": "ABB",
            "direction": "LONG",
            "engine": "overnight_catalyst",
            "engine_status": "PROVISIONAL",
            "score": 68,
            "catalyst": "Won Rs. 450 cr grid order",
            "entry": 7100.0,
            "entry_zone": [7080.0, 7120.0],
            "stop": 6980.0,
            "target": 7340.0,
            "horizon": 3,
            "lot_size": 125,
            "approx_margin": 195000,
            "risk_per_lot": 15000,
            "exceeds_budget": True,
            "action": "ENTER-WATCH",
            "vol_pace": 3.6,
            "live_oi_doi": 0.07,
            "confirm_reason": "Long prose confirmation message that must stay in dashboard",
        }
        txt = job.telegram_text({
            "generated_at": "2026-12-21 09:30 IST",
            "slot": "confirm",
            "paper_trade": False,
            "by_group": {"pre_results": [], "brokerage": [], "catalyst": [p_ew], "daily_momentum": []},
            "wait_drop": [
                {"sym": "TCS", "action": "WAIT", "confirm_reason": "Already extended +4.5%"},
            ],
            "scorecard": [
                {"sym": "RELIANCE", "net_ret": 0.012, "excess_vs_nifty": 0.008},
                {"sym": "SBIN", "net_ret": -0.004, "excess_vs_nifty": -0.006},
                {"sym": "INFY", "net_ret": 0.009, "excess_vs_nifty": 0.005},
                {"sym": "HDFCBANK", "net_ret": 0.002, "excess_vs_nifty": 0.001},
            ],
            "track_summary": {"n": 4, "open": 2, "win_rate": 0.75, "avg_net": 0.011},
        })
        lines = txt.splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertIn("09:30 Confirm · 21 Dec", lines[0])
        self.assertIn("⚠️ <b>No ENTER today — watch only</b>", txt)
        self.assertIn("🟡 <b>ENTER-WATCH (1)</b>", txt)
        self.assertIn("vol 3.6x · OI +7%", txt)
        self.assertNotIn("Long prose confirmation", txt)
        self.assertNotIn("Already extended", txt)
        self.assertIn("🧾 <b>RELIANCE</b> +1.2% net · vs Nifty +0.8%", txt)
        self.assertNotIn("HDFCBANK", txt)  # scorecard capped at 3 rows
        self.assertIn("📊 <b>Tracker</b>: ENTER 2 open · 4 closed · win 75% · net +1.1%", txt)

    def test_overnight_snapshot_max_15_lines(self):
        txt = job.telegram_text({
            "generated_at": "2026-12-22 08:45 IST",
            "slot": "overnight",
            "paper_trade": False,
            "global_overnight": {
                "sp500": {"display": "S&P +0.4%", "chg": 0.004, "ok": True},
                "nasdaq": {"display": "Nasdaq +0.6%", "chg": 0.006, "ok": True},
                "crude": {"display": "Brent $85.00 (-1.2%)", "chg": -0.012, "ok": True},
                "usdinr": {"display": "USDINR 85.10 (+0.1%)", "chg": 0.001, "ok": True},
                "gift_nifty": {"display": "GIFT Nifty n/a", "chg": None, "ok": False},
            },
            "overnight_decisions": [
                {"sym": "CROMPTON", "direction": "LONG", "engine": "overnight_catalyst", "overnight_status": "KEEP", "overnight_reason": "No adverse overnight filing"},
                {"sym": "OIL", "direction": "SHORT", "engine": "brokerage_action", "overnight_status": "CANCEL", "overnight_reason": "Adverse announcement: Rs 1200 cr discovery"},
            ],
            "new_catalyst_watch": [
                {"sym": "BPCL", "direction": "LONG", "catalyst": "Order Rs. 1,500 cr EPC win (1.2% mcap)"},
                {"sym": "HAL", "direction": "LONG", "catalyst": "Order Rs. 2,000 cr"},
            ],
        })
        lines = txt.splitlines()
        self.assertLessEqual(len(lines), 15)
        self.assertIn("08:45 Overnight · 22 Dec", lines[0])
        self.assertIn("🌍 Global: S&amp;P +0.4% · Nasdaq +0.6% · Crude -1.2%", txt)
        self.assertIn("✅ KEEP CROMPTON LONG", txt)
        self.assertIn("❌ CANCEL OIL SHORT — Adverse announcement", txt)
        self.assertIn("👀 New Overnight WATCH: BPCL LONG", txt)
        self.assertIn("+1 more", txt)
        self.assertNotIn("Entry", txt)
        self.assertNotIn("Invalidation", txt)

    def test_manual_intraday_snapshot_uses_compact_format(self):
        txt = job.telegram_text({
            "generated_at": "2026-12-21 12:32 IST",
            "slot": "intraday",
            "slot_label": "Manual Intraday Scan 12:32",
            "paper_trade": False,
            "by_group": {"pre_results": [], "brokerage": [], "catalyst": [], "daily_momentum": []},
            "track_summary": {"n": 0, "open": 1},
        })
        lines = txt.splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertIn("Intraday 12:32 · 21 Dec", lines[0])
        self.assertIn("🚫 <b>No trade</b>: Pre-Results, Brokerage, Catalyst, Daily Momentum", txt)
        self.assertNotIn("Global:", txt)


if __name__ == "__main__":
    unittest.main()
