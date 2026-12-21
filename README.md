# NSE F&O Momentum Radar

Two-stage daily momentum scanner for **NSE F&O-enabled stocks only** (long or short futures, 2–4 session horizon), running in **LIVE signal tracking mode** (no automated broker execution; every `20:30` pick and `09:30` `ENTER`/`WAIT`/`DROP` decision is permanently logged and scored net of `0.15%` round-trip costs vs Nifty 50).

## Daily Workflow (IST, Mon–Fri)

1. **`20:30` Evening Scan (`evening`)**: After market close + F&O & delivery bhavcopies, ranks F&O stocks across OOS-validated engines and outputs **max 5 picks** (max 2 per sector; abstains with `NO TRADE` when nothing qualifies), plus **Avoid / Filtered** and **Pre-Results WATCH** (WATCH only — never emits `BUY`). Saves picks to `data/evening_picks.json`.
2. **`09:30` Confirmation (`confirm`, 09:15–10:30)**: Strictly confirms picks saved by the prior `20:30` evening scan (outputs `NO PICKS TO CONFIRM` if none exist). Requires open alignment + VWAP alignment + (`vol_pace >= 1.1x` OR clean futures OI `>= 3%`) to mark **`ENTER`**; otherwise **`WAIT`** or **`DROP`**. If market data is stale (`> 30 min`) or bhavcopy is missing, marks **`STALE`** and emits **no `ENTER`**.
3. **Manual Midday Refresh (`intraday`, 10:30–14:30)** & **`14:45` BTST Scan (`btst`, 14:30–16:00)**: Labeled honestly as `Intraday Scan HH:MM` or `14:45 BTST Scan` (never masquerades as `09:30 Confirmation`).

## Fail-Closed OOS Policy & Engines

- If `data/backtest_oos.json` is missing or corrupt, **all trade engines fail closed (`DISABLED`)**.
- Engines are labeled `ENABLED` only if `IS > 0`, `OOS > 0`, and `OOS 95% CI > 0`; `PROVISIONAL` if `OOS > 0` (`n >= 5`) but `IS <= 0` or CI straddles 0; `DISABLED` if `OOS <= 0` or `n < 5`.
- `overnight_catalyst` — Material post-close/pre-open filings (`medium`/`high` tier vs mcap & annual revenue, guidance change, governance/severe operational; routine bond/CD credit ratings & small amounts excluded; proposed/show-cause notices probability-weighted `0.25x`).
- `results_pead` — Post-earnings drift vs point-in-time peer median + margin change + Day-1 price/volume confirmation.
- `oi_quadrant` — Rollover-excluded per-expiry futures OI change × price direction.
- `sector_laggard` — Strong/weak industry vs Nifty with laggard volume pickup.
- `pullback_breakout` — Relative-strength uptrend pullback or delivery-confirmed breakout/breakdown.
- `pre_results_watch` — Expectations-gap **WATCH only**.

## Setup & Commands

```powershell
# Start foreground server (http://127.0.0.1:8379)
.\.venv\Scripts\python.exe -u radar\server.py

# Run unbiased walk-forward backtest & regenerate BACKTEST_REPORT.md
.\.venv\Scripts\python.exe radar\backtest.py

# Run full test suite
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Key Environment Variables

- `DAILY_RUN_IST`: `09:30,14:45,20:30`
- `PAPER_TRADE`: `0` (default `LIVE` signal tracking) or `1` (`PAPER` label)
- `FUTURES_COST_BPS`: Round-trip futures cost in bps (`15` = 0.15% default)
- `RISK_PER_TRADE_INR`: Per-trade risk budget for F&O lot sizing (`10000` default)
- `UPSTOX_ACCESS_TOKEN`: Preferred live quotes, VWAP, intraday/daily candles, and futures OI
