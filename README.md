# NSE F&O Momentum Radar

Two-stage daily momentum scanner for **NSE F&O-enabled stocks only** (long or short futures, 2–4 session horizon), evaluated by **net expectancy after transaction costs** and **excess return vs Nifty 50** — paper-trade mode first.

## Daily Workflow (IST, Mon–Fri)

1. **`20:30` Evening Scan (`evening`)**: After market close + F&O & delivery bhavcopies, ranks all F&O stocks across OOS-validated engines and outputs **max 5 picks** (max 2 per sector; abstains with `NO TRADE` when nothing qualifies), plus an **Avoid / Already Moved** list and a **Pre-Results WATCH** list (WATCH only — never emits `BUY`). Saves picks to `data/evening_picks.json`.
2. **`09:30` Confirmation (`confirm`)**: Next morning, checks each evening pick for opening gap, price vs open/VWAP, volume pace, live rollover-clean futures OI, and data freshness (`<= 30 min`). Marks each **`ENTER` / `WAIT` / `DROP`**; if market data is stale (`> 30 min`) or bhavcopy is missing, marks **`STALE`** and emits **no `ENTER`**. Logs confirmed entries at **09:30 confirmation price** (never previous close).
3. **`14:45` BTST Scan (`btst`, optional)**: Pre-close scan using the same OOS-validated engines at scan-time price.

## Engines & OOS Gating

- `overnight_catalyst` — Post-close / pre-open material announcements & filings scored vs market cap and annual revenue (LLM used as structured extractor only).
- `results_pead` — Post-earnings drift using point-in-time surprise vs peer median reported so far this season + margin change + Day-1 price/volume confirmation.
- `oi_quadrant` — Rollover-excluded per-expiry futures OI change × price direction (excludes `dte <= 4` rollover window & lot-size changes).
- `sector_laggard` — Strong/weak industry vs Nifty (5d/21d) with volume-confirmed laggard catch-up.
- `pullback_breakout` — Relative-strength uptrend pullback or delivery-confirmed breakout/breakdown.
- `pre_results_watch` — Expectations-gap **WATCH only** (never emits trade entries).

Engines with negative out-of-sample net expectancy in `python radar/backtest.py` (`data/backtest_oos.json` & `BACKTEST_REPORT.md`) ship **disabled** automatically.

## Setup & Commands

Copy `.env.example` to `.env` and fill keys (`UPSTOX_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, optional `FREEMODEL_API_KEY` / `OPENAI_API_KEY`):

```powershell
# Start background server (http://127.0.0.1:8379)
powershell -ExecutionPolicy Bypass -File .\run.ps1

# Run walk-forward backtest & generate BACKTEST_REPORT.md
python radar/backtest.py

# Run one scan manually (slot inferred from IST time, or override via RADAR_SLOT)
python radar/job.py
$env:RADAR_SLOT="evening"; python radar/job.py
$env:RADAR_ONLY="RELIANCE,TCS,INFY"; python radar/job.py --telegram

# Run test suite
python -m unittest discover -s tests -v
```

## Key Environment Variables

- `DAILY_RUN_IST`: Comma-separated IST times (`09:30,14:45,20:30`).
- `PAPER_TRADE`: `1` (default) marks all signals and dashboard in paper-trade mode.
- `FUTURES_COST_BPS`: Round-trip futures brokerage + STT + exchange + slippage assumption in bps (`15` = 0.15% default).
- `UPSTOX_ACCESS_TOKEN`: Preferred live quotes, VWAP (`average_price`), intraday candles, Nifty 50 index, split-adjusted daily bars, and live futures OI; NSE is used as fallback.
- `RADAR_SLOT`: Optional override (`evening`, `confirm`, `btst`).
- `RADAR_ONLY`: Optional comma-separated symbol subset for quick testing.
