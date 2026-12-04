import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

from nse import NSE
from upstox import Upstox


class UpstoxTests(unittest.TestCase):
    def test_bulk_quotes_and_futures_oi_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            u = Upstox(Path(tmp), token="tok")
            u._inst_cache = {
                "eq": {"ADANIGREEN": "NSE_EQ|INE364U01010"},
                "fut": {"ADANIGREEN": ["NSE_FO|58883", "NSE_FO|54759"]},
            }
            eq_resp = {
                "NSE_EQ:ADANIGREEN": {
                    "instrument_token": "NSE_EQ|INE364U01010",
                    "last_price": 1200.0,
                    "net_change": -25.0,
                    "volume": 100000,
                    "ohlc": {"open": 1220.0, "high": 1225.0, "low": 1195.0, "close": 1200.0},
                    "timestamp": "2026-12-04T12:47:54+05:30",
                }
            }
            fut_resp = {
                "NSE_FO:ADANIGREEN26DECFUT": {
                    "instrument_token": "NSE_FO|58883",
                    "oi": 24000000.0,
                    "timestamp": "2026-12-04T12:47:54+05:30",
                },
                "NSE_FO:ADANIGREEN27JANFUT": {
                    "instrument_token": "NSE_FO|54759",
                    "oi": 600000.0,
                    "timestamp": "2026-12-04T12:47:54+05:30",
                },
            }
            with patch.object(u, "_get", side_effect=[eq_resp, fut_resp]):
                q = u.live_quote("ADANIGREEN")
                f = u.bulk_futures_oi(["ADANIGREEN"])
            self.assertAlmostEqual(q["prev"], 1225.0)
            self.assertAlmostEqual(q["chg"], -25.0 / 1225.0)
            self.assertEqual(q["time"], "04-Dec-2026 12:47:54")
            self.assertEqual(f["ADANIGREEN"]["oi"], 24600000.0)

    def test_history_converts_newest_first_candles_to_oldest_first_with_pc(self):
        with tempfile.TemporaryDirectory() as tmp:
            u = Upstox(Path(tmp), token="tok")
            u._inst_cache = {"eq": {"TECHM": "NSE_EQ|INE669C01036"}, "fut": {}}
            candles = [
                ["2026-12-02T00:00:00+05:30", 912.0, 918.0, 900.0, 906.5, 3600000, 0],
                ["2026-12-01T00:00:00+05:30", 950.5, 952.45, 910.0, 924.45, 6000000, 0],
                ["2026-11-30T00:00:00+05:30", 911.0, 950.5, 897.9, 950.5, 5000000, 0],
            ]
            with patch.object(u, "_get", return_value={"candles": candles}):
                bars = u.history("TECHM", dt.date(2026, 12, 1), dt.date(2026, 12, 2))
            self.assertEqual([b["d"] for b in bars], ["2026-12-01", "2026-12-02"])
            self.assertEqual(bars[0]["pc"], 950.5)
            self.assertEqual(bars[1]["pc"], 924.45)

    def test_nse_delegates_movers_and_live_oi_spurts_to_upstox(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"UPSTOX_ACCESS_TOKEN": "tok"}):
            n = NSE(Path(tmp), min_gap=0, proxies=[])
            self.assertIsNotNone(n.upstox)
            n.upstox._universe = ["ADANIGREEN", "KALYANKJIL"]
            quotes = {
                "ADANIGREEN": {"last": 1200.0, "prev": 1250.0, "chg": -0.04, "time": "04-Dec-2026 12:50:00"},
                "KALYANKJIL": {"last": 700.0, "prev": 660.0, "chg": 0.0606, "time": "04-Dec-2026 12:50:00"},
            }
            futs = {
                "ADANIGREEN": {"oi": 25000000.0, "time": "04-Dec-2026 12:50:00"},
                "KALYANKJIL": {"oi": 19000000.0, "time": "04-Dec-2026 12:50:00"},
            }
            eod = {"ADANIGREEN": [22000000.0, 100000.0], "KALYANKJIL": [18000000.0, 200000.0]}
            with patch.object(n.upstox, "bulk_quotes", return_value=quotes), \
                 patch.object(n.upstox, "bulk_futures_oi", return_value=futs), \
                 patch.object(n, "fo_oi", return_value=eod):
                mv = n.fo_movers()
                sp = n.live_oi_spurts()
                fo = n.live_futures_oi("ADANIGREEN")
            self.assertEqual(mv["gainers"][0]["sym"], "KALYANKJIL")
            self.assertEqual(mv["losers"][0]["sym"], "ADANIGREEN")
            self.assertAlmostEqual(sp["data"]["ADANIGREEN"]["doi"], 3000000.0 / 22000000.0)
            self.assertAlmostEqual(fo["doi"], 3000000.0 / 22000000.0)


if __name__ == "__main__":
    unittest.main()
