import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "radar"))

import analysis as A
from nse import NSE


class CoreFixesTests(unittest.TestCase):
    def test_quarter_alignment_matches_yoy_by_date_not_position(self):
        # Missing Q1 FY26 (2025-06-30) -> qs[4] would wrongly be Q4 FY25 instead of Q2 FY26 (2025-09-30)
        qs = [
            {"qe": "2026-09-30", "rev_cr": 1500, "pat_cr": 200, "pbt_ex_cr": 260, "exceptional_cr": 0, "eps": 10.0},
            {"qe": "2026-06-30", "rev_cr": 1400, "pat_cr": 180, "pbt_ex_cr": 230, "exceptional_cr": 0, "eps": 9.0},
            {"qe": "2026-03-31", "rev_cr": 1300, "pat_cr": 150, "pbt_ex_cr": 200, "exceptional_cr": 0, "eps": 7.5},
            {"qe": "2025-12-31", "rev_cr": 1200, "pat_cr": 120, "pbt_ex_cr": 160, "exceptional_cr": 0, "eps": 6.0},
            {"qe": "2025-09-30", "rev_cr": 1000, "pat_cr": 100, "pbt_ex_cr": 140, "exceptional_cr": 0, "eps": 5.0},
            {"qe": "2025-03-31", "rev_cr": 900, "pat_cr": 80, "pbt_ex_cr": 110, "exceptional_cr": 0, "eps": 4.0},
        ]
        # Remove 2025-12-31 so 2025-09-30 sits at index 3 instead of index 4!
        qs_gapped = [q for q in qs if q["qe"] != "2025-12-31"]
        qf = A.quarter_facts(qs_gapped)
        self.assertAlmostEqual(qf["rev_yoy"], 0.50)
        self.assertAlmostEqual(qf["pat_yoy"], 1.00)
        self.assertAlmostEqual(qf["eps_yoy"], 1.00)
        # PBT-ex margin went from 140/1000 (14%) to 260/1500 (17.33%) => +333 bps
        self.assertAlmostEqual(qf["margin_yoy_bps"], (260 / 1500 - 140 / 1000) * 10000, places=2)

    def test_quarter_facts_flags_exceptional_items(self):
        qs = [
            {"qe": "2026-09-30", "rev_cr": 1000, "pat_cr": 200, "pbt_cr": 250, "pbt_ex_cr": 100, "exceptional_cr": 150},
            {"qe": "2025-09-30", "rev_cr": 950, "pat_cr": 90, "pbt_cr": 110, "pbt_ex_cr": 110, "exceptional_cr": 0},
        ]
        qf = A.quarter_facts(qs)
        self.assertTrue(qf["exceptional_flag"])
        self.assertFalse(qf["strong_qtr"])

    def test_adjusted_sma_and_atr_across_stock_split(self):
        # 2:1 split on day 25: prior prices ~1000, on ex-date pc is 500 while prior close was 1000
        bars = []
        d0 = dt.date(2026, 10, 1)
        for i in range(25):
            bars.append({
                "d": (d0 + dt.timedelta(days=i)).isoformat(),
                "o": 1000.0, "h": 1010.0, "l": 990.0, "c": 1000.0, "pc": 1000.0, "v": 100000,
            })
        for i in range(25, 30):
            bars.append({
                "d": (d0 + dt.timedelta(days=i)).isoformat(),
                "o": 500.0, "h": 505.0, "l": 495.0, "c": 500.0, "pc": 500.0, "v": 200000,
            })
        adj = A.adjust_splits(bars)
        self.assertAlmostEqual(adj[0]["c"], 500.0)
        self.assertAlmostEqual(adj[0]["v"], 200000.0)
        t = A.tech(bars)
        self.assertAlmostEqual(t["sma20"], 500.0)
        self.assertAlmostEqual(t["atr"], 10.0)
        self.assertAlmostEqual(t["r21"], 0.0)

    def test_oi_rollover_and_lot_size_change_excluded(self):
        # Normal day (dte=15, no rollover) -> clean doi returned
        normal = {
            "dte": 15, "lot": 500, "total_oi": 1100000, "total_chg": 100000,
            "near_oi": 1050000, "near_chg": 90000,
            "expiries": [
                {"expiry": "2026-12-29", "oi": 1050000, "chg": 90000},
                {"expiry": "2027-01-25", "oi": 50000, "chg": 10000},
            ],
        }
        res_ok = A.clean_oi_change(normal, prev_rec={"lot": 500})
        self.assertAlmostEqual(res_ok["doi"], 0.10)
        self.assertFalse(res_ok["rollover"])

        # Rollover window (dte <= 4) -> excluded
        roll_dte = dict(normal, dte=3)
        res_roll = A.clean_oi_change(roll_dte, prev_rec={"lot": 500})
        self.assertIsNone(res_roll["doi"])
        self.assertTrue(res_roll["rollover"])

        # Active roll (near drops, next builds >=30% of near drop) even at dte=6 -> excluded
        active_roll = {
            "dte": 6, "lot": 500, "total_oi": 1050000, "total_chg": 50000,
            "near_oi": 500000, "near_chg": -300000,
            "expiries": [
                {"expiry": "2026-12-29", "oi": 500000, "chg": -300000},
                {"expiry": "2027-01-25", "oi": 550000, "chg": 350000},
            ],
        }
        res_ar = A.clean_oi_change(active_roll, prev_rec={"lot": 500})
        self.assertIsNone(res_ar["doi"])
        self.assertTrue(res_ar["rollover"])

        # Lot size changed -> excluded
        res_lot = A.clean_oi_change(normal, prev_rec={"lot": 250})
        self.assertIsNone(res_lot["doi"])
        self.assertEqual(res_lot["excluded"], "lot_size_change")

    def test_filings_uses_consolidated_broadcast_time_not_standalone(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse = NSE(Path(tmp), min_gap=0, proxies=[])
            payload = {
                "data": [
                    {
                        "qe_Date": "30-Sep-2026",
                        "broadcast_Date": "10-Nov-2026 16:00:00",
                        "consolidated": "Non-Consolidated",
                        "xbrl": "https://example.com/standalone.xml",
                        "cmName": "Test Co",
                    },
                    {
                        "qe_Date": "30-Sep-2026",
                        "broadcast_Date": "10-Nov-2026 18:45:00",
                        "consolidated": "Consolidated",
                        "xbrl": "https://example.com/consol.xml",
                        "cmName": "Test Co",
                    },
                ]
            }
            with patch.object(nse, "get_json", return_value=payload):
                fil = nse.filings("TESTCO")
            self.assertEqual(len(fil), 1)
            self.assertTrue(fil[0]["consolidated"])
            self.assertEqual(fil[0]["when"], "2026-11-10T18:45:00")

    def test_press_release_not_swallowed_by_routine_and_materiality_scores(self):
        self.assertFalse(A.is_routine("Press Release"))
        mat = A.materiality(250.0, mcap_cr=10000.0, annual_rev_cr=4000.0)
        self.assertEqual(mat["tier"], "high")  # 2.5% mcap and 6.25% annual rev
        self.assertAlmostEqual(mat["pct_mcap"], 0.025)
        self.assertAlmostEqual(mat["pct_rev"], 0.0625)


    def test_credit_rating_and_proposed_notice_classification(self):
        # Routine CRISIL bond/CD rating upgrade or reaffirmation -> neutral (excluded)
        self.assertEqual(A.classify("Credit Rating", "CRISIL upgraded Certificate of Deposit and Tier II bonds")[0], "neutral")
        self.assertEqual(A.classify("Credit Rating", "ICRA reaffirmed AAA rating on bank facilities of Rs. 20,178 cr")[0], "neutral")
        self.assertTrue(A.is_credit_rating_filing("Credit Rating", "CRISIL assigned AA+ for Rs. 20,178 cr bank facilities"))
        # Proposed / show-cause GST notice -> probability-weighted strength 1 (not strong 2-3)
        sent, strength, _ = A.classify("Regulatory Update", "Received show-cause notice for proposed GST demand of Rs. 3,306 crore, being contested")
        self.assertEqual((sent, strength), ("neg", 1))
        # Equity-relevant credit rating downgrade -> passes as neg
        sent_dn, strength_dn, _ = A.classify("Credit Rating", "CARE downgraded long-term bank facilities; outlook revised to negative")
        self.assertEqual((sent_dn, strength_dn), ("neg", 2))

if __name__ == "__main__":
    unittest.main()
