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

import engines as E
import job
import movers


def _bars(end_d: dt.date, n=65, base=500.0, chg_last=0.0):
    bars = []
    d = end_d - dt.timedelta(days=n - 1)
    for i in range(n):
        c = base * (1.0 + chg_last) if i == n - 1 else base
        pc = base
        bars.append({
            "d": (d + dt.timedelta(days=i)).isoformat(),
            "o": pc, "h": max(c, pc) * 1.01, "l": min(c, pc) * 0.99, "c": c, "pc": pc, "v": 1_000_000,
        })
    return bars


class V3AcceptanceTests(unittest.TestCase):
    def test_pre_results_anticipation_no_lookahead_and_excludes_unreported_peers(self):
        as_of_dt = dt.datetime(2026, 10, 20, 20, 30)
        bars = _bars(dt.date(2026, 10, 20), n=65, base=500.0)
        bench = _bars(dt.date(2026, 10, 20), n=65, base=25000.0)

        # Target TCS reports 2026-10-24; prior quarters show strong PAT acceleration + prior gap
        tcs_fils = [
            {"qe": "2026-09-30", "when": "2026-10-24T18:00:00", "rev_cr": 900, "pat_cr": 50, "paidup": 1e9, "fv": 10},   # FUTURE -> MUST EXCLUDE
            {"qe": "2026-06-30", "when": "2026-07-15T18:00:00", "rev_cr": 1200, "pat_cr": 180, "paidup": 1e9, "fv": 10},
            {"qe": "2026-03-31", "when": "2026-04-15T18:00:00", "rev_cr": 1100, "pat_cr": 140, "paidup": 1e9, "fv": 10},
            {"qe": "2025-12-31", "when": "2026-01-15T18:00:00", "rev_cr": 1050, "pat_cr": 120, "paidup": 1e9, "fv": 10},
            {"qe": "2025-09-30", "when": "2025-10-15T18:00:00", "rev_cr": 1000, "pat_cr": 110, "paidup": 1e9, "fv": 10},
            {"qe": "2025-06-30", "when": "2025-07-15T18:00:00", "rev_cr": 1000, "pat_cr": 110, "paidup": 1e9, "fv": 10},
            {"qe": "2025-03-31", "when": "2025-04-15T18:00:00", "rev_cr": 1000, "pat_cr": 100, "paidup": 1e9, "fv": 10},
        ]
        # Peers: INFY reported BEFORE 2026-10-20 (+30% PAT); WIPRO/HCL reported AFTER 2026-10-20 (-50% PAT -> MUST EXCLUDE)
        # Need >=3 reported peers in IT? Add 3 reported peers (+30% PAT) and 3 unreported peers (-50% PAT)
        def mk_peer(when_iso, pat_now, pat_prev):
            return [
                {"qe": "2026-09-30", "when": when_iso, "rev_cr": 1200, "pat_cr": pat_now, "paidup": 1e9, "fv": 10},
                {"qe": "2025-09-30", "when": "2025-10-15T18:00:00", "rev_cr": 1000, "pat_cr": pat_prev, "paidup": 1e9, "fv": 10},
            ]

        stocks = {
            "TCS": {"sym": "TCS", "name": "TCS", "bars": bars, "filings": tcs_fils, "anns": []},
            "INFY": {"sym": "INFY", "name": "Infosys", "bars": bars, "filings": mk_peer("2026-10-18T18:00:00", 130, 100), "anns": []},
            "TECHM": {"sym": "TECHM", "name": "TechM", "bars": bars, "filings": mk_peer("2026-10-19T18:00:00", 135, 100), "anns": []},
            "COFORGE": {"sym": "COFORGE", "name": "Coforge", "bars": bars, "filings": mk_peer("2026-10-19T19:00:00", 140, 100), "anns": []},
            "WIPRO": {"sym": "WIPRO", "name": "Wipro", "bars": bars, "filings": mk_peer("2026-10-25T18:00:00", 40, 100), "anns": []},
            "HCLTECH": {"sym": "HCLTECH", "name": "HCL", "bars": bars, "filings": mk_peer("2026-10-26T18:00:00", 40, 100), "anns": []},
            "LTIM": {"sym": "LTIM", "name": "LTIM", "bars": bars, "filings": mk_peer("2026-10-27T18:00:00", 40, 100), "anns": []},
        }
        ind_of = {s: "IT" for s in stocks}
        fo_today = {s: {"dte": 15, "lot": 175, "total_oi": 1e6, "total_chg": 80000, "near_oi": 1e6, "near_chg": 80000, "expiries": [], "trf_val": 5e9} for s in stocks}
        pol = dict(E.DEFAULT_ENGINE_POLICY)
        pol["pre_results_anticipation"] = {"enabled": False, "bias_only": True, "score_threshold": 30.0}

        res = E.scan_universe(
            stocks, ind_of, bench, as_of_dt=as_of_dt,
            prev_session_close=dt.datetime(2026, 10, 20, 15, 30),
            fo_bhav_today=fo_today, upcoming_bm={"TCS": dt.date(2026, 10, 24)}, policy=pol,
        )
        pre = res["by_group"]["pre_results"]
        self.assertEqual(len(pre), 1)
        self.assertEqual(pre[0]["direction"], "LONG")  # NOT dragged down by future WIPRO/HCL/LTIM -60% PAT!
        self.assertAlmostEqual(pre[0]["features"]["peer_pat_med"], 0.35)
        self.assertTrue(pre[0]["half_risk_budget"])
        self.assertIn(pre[0]["gap_flag"], ("EXIT-BEFORE-RESULTS", "HOLD-THROUGH-RESULTS"))

    def test_brokerage_parser_and_engine_filters(self):
        p_up = E.parse_brokerage_headline(
            "Jefferies upgrades TCS to Buy, raises target price to Rs 4,600 - Moneycontrol",
            "2026-12-21T08:30:00", "TCS", "Tata Consultancy Services Ltd", cmp=4000.0
        )
        self.assertEqual(p_up["direction"], "LONG")
        self.assertEqual(p_up["tier"], 1)
        self.assertAlmostEqual(p_up["upside_pct"], 0.15)

        p_dn = E.parse_brokerage_headline(
            "Investec downgrades City Union Bank to Sell, cuts target to Rs 180",
            "2026-12-21T08:45:00", "CUB", "City Union Bank Ltd", cmp=220.0
        )
        self.assertEqual(p_dn["direction"], "SHORT")

        # Small upside (<10%) or already moved >=3% must NOT emit signal
        bars_tcs = _bars(dt.date(2026, 12, 20), n=40, base=4000.0, chg_last=0.01)
        bars_infy = _bars(dt.date(2026, 12, 20), n=40, base=1500.0, chg_last=0.035)  # already +3.5%
        stocks = {
            "TCS": {"sym": "TCS", "name": "Tata Consultancy Services", "bars": bars_tcs},
            "INFY": {"sym": "INFY", "name": "Infosys", "bars": bars_infy},
        }
        tech = {"TCS": {"close": 4040.0, "atr": 60.0, "r1": 0.01}, "INFY": {"close": 1552.5, "atr": 25.0, "r1": 0.035}}
        feed = {"ok": True, "items": [
            {"title": "Jefferies upgrades TCS to Buy, target price Rs 4,600", "published_dt": "2026-12-21T08:30:00"},
            {"title": "CLSA upgrades Infosys to Buy, target price Rs 1,900", "published_dt": "2026-12-21T08:30:00"},
        ]}
        out = E.evaluate_brokerage_actions(stocks, tech, {"TCS": "IT", "INFY": "IT"}, feed, dt.datetime(2026, 12, 21, 9, 0), {"TCS": {"lot": 175}})
        self.assertEqual([x["sym"] for x in out], ["TCS"])

    def test_catalyst_coverage_diagnostics_and_watch_output(self):
        d = dt.date(2026, 12, 10)
        bars = _bars(d, n=60, base=500.0)
        bench = _bars(d, n=60, base=25000.0)
        fil = [{"qe": "2026-09-30", "when": "2026-10-18T17:00:00", "rev_cr": 1000, "pat_cr": 100, "paidup": 1e9, "fv": 10}]
        stocks = {
            "TCS": {"sym": "TCS", "name": "TCS", "bars": bars, "filings": fil, "anns": [
                {"an_dt": "10-Dec-2026 17:00:00", "desc": "Investor Meet", "attchmntText": "Schedule"},
                {"an_dt": "10-Dec-2026 17:10:00", "desc": "Credit Rating", "attchmntText": "CRISIL reaffirmed AAA"},
                {"an_dt": "10-Dec-2026 17:20:00", "desc": "Order Win", "attchmntText": "Bagging order from govt"},  # amount missing
                {"an_dt": "10-Dec-2026 17:30:00", "desc": "Order Win", "attchmntText": "Bagging order worth Rs. 30 crore"},  # medium tier, score ~65 -> check threshold 80 -> WATCH!
            ]}
        }
        fo_today = {"TCS": {"dte": 15, "lot": 175, "total_oi": 1e6, "total_chg": 0, "near_oi": 1e6, "near_chg": 0, "expiries": [], "trf_val": 5e9}}
        pol = dict(E.DEFAULT_ENGINE_POLICY)
        pol["overnight_catalyst"] = {"enabled": True, "score_threshold": 80.0}
        res = E.scan_universe(stocks, {"TCS": "IT"}, bench, dt.datetime(2026, 12, 10, 20, 30), dt.datetime(2026, 12, 10, 15, 30), fo_bhav_today=fo_today, policy=pol)
        diag = res["catalyst_diag"]
        self.assertEqual(diag["announcements_seen"], 4)
        self.assertEqual(diag["routine_filtered"], 1)
        self.assertEqual(diag["rating_filtered"], 1)
        self.assertEqual(diag["amount_missing"], 1)
        self.assertEqual(diag["passed_materiality"], 1)
        self.assertEqual(diag["watch_candidates"], 1)
        self.assertEqual(len(res["catalyst_watch"]), 1)

    def test_over_budget_enter_watch_and_4pct_already_moved_downgrade(self):
        now_dt = dt.datetime(2026, 12, 21, 9, 30)
        fake_job = Mock()
        fake_job.stocks = {"SOLARINDS": {"bars": _bars(dt.date(2026, 12, 18), n=40, base=10000.0)}}
        # 1) High-price stock: lot 100, price 10100, stop ~9900 -> 1-lot SL ~20,000 > 10,000 budget => ENTER-WATCH!
        pk_big = [{"sym": "SOLARINDS", "name": "Solar", "industry": "Chemicals", "direction": "LONG", "engine": "results_pead",
                   "entry": 10000.0, "stop": 9800.0, "target": 10300.0, "horizon": 3, "lot_size": 100}]
        q_ok = {"SOLARINDS": {"last": 10100.0, "open": 10050.0, "prev": 10000.0, "vwap": 10070.0,
                              "vol": 60000, "time": "21-Dec-2026 09:30:00", "fetched_at": time.time(), "source": "upstox"}}
        with patch.dict(os.environ, {"RISK_PER_TRADE_RS": "10000"}):
            rows, _ = movers.confirm_picks(fake_job, pk_big, q_ok, {}, {"SOLARINDS": {"lot": 100}}, now_dt, ann_age_sec=60)
        self.assertEqual(rows[0]["action"], "ENTER-WATCH")
        self.assertTrue(rows[0]["exceeds_budget"])

        # 2) Already moved >= +4% today (4.2%) without fresh <60m catalyst => downgraded to WAIT!
        q_4pct = {"SOLARINDS": {"last": 10420.0, "open": 10100.0, "prev": 10000.0, "vwap": 10200.0,
                                "vol": 80000, "time": "21-Dec-2026 09:30:00", "fetched_at": time.time(), "source": "upstox"}}
        rows2, _ = movers.confirm_picks(fake_job, pk_big, q_4pct, {}, {"SOLARINDS": {"lot": 100}}, now_dt, ann_age_sec=60)
        self.assertEqual(rows2[0]["action"], "WAIT")
        self.assertIn("already moved", rows2[0]["confirm_reason"])

        # 3) Fresh catalyst <60m exempt from 4% downgrade
        pk_fresh_cat = [dict(pk_big[0], engine="overnight_catalyst", features={"filed_at": "2026-12-21T09:05:00"})]
        with patch.dict(os.environ, {"RISK_PER_TRADE_RS": "100000"}):
            rows3, _ = movers.confirm_picks(fake_job, pk_fresh_cat, q_4pct, {}, {"SOLARINDS": {"lot": 100}}, now_dt, ann_age_sec=60)
        self.assertEqual(rows3[0]["action"], "ENTER")

    def test_tracker_baseline_per_engine_slot_and_manual_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "track.json"
            old = {"sym": "OLD", "direction": "LONG", "engine": "results_pead", "slot_group": "evening_confirm",
                   "action": "ENTER", "entry_date": "2026-12-10", "first_seen": "2026-12-10 09:30",
                   "entry": 100.0, "closed": "2026-12-12", "exit": 110.0, "net_ret": 0.0985}
            tpath.write_text(json.dumps([old]))

            bars = _bars(dt.date(2026, 12, 20), n=30, base=100.0)
            bars.append({"d": "2026-12-21", "o": 100.0, "h": 106.0, "l": 99.0, "c": 105.0, "pc": 100.0, "v": 500000})
            bars.append({"d": "2026-12-22", "o": 105.0, "h": 110.0, "l": 104.0, "c": 109.0, "pc": 105.0, "v": 500000})

            fj = Mock()
            fj.today = dt.date(2026, 12, 22)
            fj.now = dt.datetime(2026, 12, 22, 15, 40)
            fj.stocks = {"TCS": {"bars": bars}}
            fj.n = Mock()
            fj.n.upstox = None
            fj.n.live_nifty.return_value = None
            fj.n.live_quote.return_value = None

            p1 = {"sym": "TCS", "direction": "LONG", "engine": "results_pead", "action": "ENTER",
                  "entry_date": "2026-12-21", "entry_time": "11:30", "entry": 100.0, "stop": 95.0, "target": 108.0, "horizon": 3}
            p2 = dict(p1, action="WAIT")
            with patch.object(movers, "TRACK", tpath):
                rows1, s1 = movers.track(fj, [p1], slot_name="intraday", tracking_start_date="2026-12-21")
                # Manual refresh same day updates/dedupes without creating duplicate
                rows2, s2 = movers.track(fj, [p2], slot_name="intraday", tracking_start_date="2026-12-21")

            self.assertEqual(len(rows2), 2)  # OLD + 1 TCS (not 3!)
            self.assertEqual(s2["all_history_logged"], 2)
            self.assertEqual(s2["total_logged"], 1)  # OLD excluded from cumulative baseline >= 2026-12-21!
            self.assertIn("results_pead", s2["by_engine"])
            self.assertIn("intraday", s2["by_slot"])

    def test_telegram_sections_render_all_4_engines(self):
        txt = job.telegram_text({
            "generated_at": "2026-12-21 20:30 IST",
            "slot": "evening",
            "slot_label": "20:30 Evening Scan",
            "paper_trade": False,
            "brokerage_source_status": "ok",
            "by_group": {
                "pre_results": [{"sym": "TCS", "direction": "LONG", "score": 45, "engine": "pre_results_anticipation",
                                 "engine_status": "WATCH-BIAS", "engine_oos_n": 10, "action": "WATCH-BIAS",
                                 "catalyst": "Results 24 Dec [EXIT-BEFORE-RESULTS] | peers PAT +20%",
                                 "entry": 4000.0, "entry_zone": [3985.0, 4015.0], "stop": 3920.0, "target": 4120.0,
                                 "horizon": 4, "lot_size": 175, "approx_margin": 154000, "risk_per_lot": 14000,
                                 "risk_budget": 5000, "exceeds_budget": True, "invalidation": "Close < stop"}],
                "brokerage": [],
                "catalyst": [],
                "daily_momentum": [],
            },
            "track_summary": {"tracking_start_date": "2026-12-21", "n": 0, "open": 1, "by_engine": {"results_pead": {"n": 0, "open": 1}}},
        })
        self.assertIn("(LIVE)", txt)
        self.assertIn("Pre-Results Anticipation", txt)
        self.assertIn("Brokerage Action", txt)
        self.assertIn("Catalyst", txt)
        self.assertIn("Daily Momentum", txt)
        self.assertIn("NO TRADE", txt)
        self.assertIn("WATCH-BIAS", txt)
        self.assertNotIn("Inv:", txt)


if __name__ == "__main__":
    unittest.main()
