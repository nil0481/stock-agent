# NSE F&O Momentum Radar v3

Four-engine momentum scanner for **NSE F&O-enabled stocks only** (2–4 session / up to 1-week horizon), running in **LIVE signal tracking mode** (no automated broker orders; every pick and `09:30` decision is permanently logged and scored net of `0.15%` round-trip costs vs Nifty 50).

## Signal Engines (separately labelled & tracked)

1. **`pre_results_anticipation` (Engine A)**: 1–5 sessions before results; scores point-in-time industry peer season read-through, company acceleration/margins/guidance, run-up vs sector, delivery %, OI buildup, and valuation percentile; flags `EXIT-BEFORE-RESULTS` vs `HOLD-THROUGH-RESULTS` using historical gap size vs stop and applies a **half risk budget**. Ships as `WATCH-BIAS` unless OOS positive.
2. **`brokerage_action` (Engine B)**: Public brokerage upgrades/downgrades & target revisions (`>10%` implied upside/downside, not already `>=3%` moved). Marked `UNVALIDATED` (live-track only until 30+ live signals scored).
3. **`overnight_catalyst` (Engine C)**: Material post-close/pre-open filings + PDF extraction (`medium`/`high` tier vs mcap & annual revenue, guidance, governance; routine bond/CD ratings excluded; proposed/show-cause notices `0.25x` weighted). Emits coverage diagnostics and `Catalyst WATCH` for below-threshold material items.
4. **`daily_momentum` (Engine D)**: Top F&O gainers/losers continuation vs reversal classification + `results_pead`, `oi_quadrant`, `sector_laggard`, and `pullback_breakout`.

## Daily Workflow (IST, Mon–Fri)

- **`20:30` Evening Scan (`evening`)**: Scans all F&O stocks across the 4 engine groups; saves `data/evening_picks.json`.
- **`08:45` Overnight Update (`overnight`, 08:30–09:14)**: Re-checks prior `20:30` picks against post-20:30 filings and overnight global context (US close, Brent, USDINR, GIFT Nifty if reachable else `n/a`), outputting `KEEP` / `DOWNGRADE-TO-WATCH` / `CANCEL` plus a separate `New Overnight Catalyst WATCH` list (`NO PICKS TO UPDATE` / `EVENING SCAN MISSED` if missing).
- **`09:30` Confirmation (`confirm`, 09:15–10:30)**: Strictly confirms `KEEP` picks from prior `20:30` (`NO PICKS TO CONFIRM` if none; `08:45` `CANCEL` picks emit as `DROP` with overnight reason, `DOWNGRADE-TO-WATCH` as `WAIT`). Requires open + VWAP + (`vol_pace >= 1.1x` or clean OI `>= 3%`). Over-budget 1-lot SL (`> RISK_PER_TRADE_RS`) is flagged **`ENTER-WATCH`**; already moved `>=4%` in trade direction is downgraded to **`WAIT`** (unless catalyst `<60 min` old).
- **Manual Midday Refresh (`10:30–14:30`)**: Labeled `Manual Intraday Scan HH:MM` and tracked separately in the `intraday` tracker.
- **`14:45` BTST Scan (`btst`, 14:30–16:00)**.
- **Smart Refresh (`POST /api/refresh`) & Morning Catch-up**:
  - When laptop is ON overnight, scheduled slots (`08:45,09:30,14:45,20:30`) fire automatically and record completion per `(session, slot)` in `data/slot_state.json`; wake-from-sleep/startup also auto-catches up any missed slot within 2 hours (`late run HH:MM`).
  - When laptop was OFF overnight, clicking **Refresh** runs all **due** missed slots for the current session in chronological order (`20:30 Evening -> 08:45 Overnight -> 09:30 Confirm -> 14:45 BTST`), each sending its clearly labelled Telegram message (`manual catch-up HH:MM (...)`) and marking the slot `done` so repeated Refresh clicks never duplicate slots or tracker rows. Future slots whose scheduled time has not arrived yet remain `pending` for their scheduled time (e.g. a Refresh at `08:30` runs missed `20:30 Evening` and leaves `08:45 Overnight` pending until `08:45`).
  - Once all due slots are complete, **Refresh** during market hours (`09:15–15:30`) runs `Manual Intraday Scan HH:MM` (`manual-intraday`). For urgent event days (Budget, RBI, major news) when scheduled slots are still pending, use the separate **"Intraday scan now"** button (`POST /api/intraday`) to run an immediate manual intraday scan without altering `evening_picks.json` or scheduled slot state.

Default scheduler slots: `DAILY_RUN_IST=08:45,09:30,14:45,20:30`.

## Telegram Format (Compact Mobile)

```text
📡 F&O Radar (LIVE) · 20:30 Evening · 21 Dec
✅ ENTER (1)
🟢 CROMPTON LONG · Catalyst · sc65 · PROVISIONAL
Order ₹125cr (0.9% mcap) · Entry 223.5-228.0 · SL 211.6 · Tgt 244.3 · 3d
Lot 2150 · Margin ₹95.0k · SL risk ₹9.2k
🟡 ENTER-WATCH (1)
🔴 OIL SHORT · Brokerage · sc67 · UNVALIDATED
Citi downgrade · Entry 421.6-426.1 · SL 437.2 · Tgt 406.1 · 3d
Lot 1400 · Margin ₹1.31L · SL risk ₹18.7k ⚠️ over budget
👀 WATCH: BPCL SHORT (show-cause ₹3,306cr) · +2 more
⏳ WAIT/DROP: BSE, LTF (2)
🚫 No trade: Pre-Results, Daily Momentum
📊 Tracker: ENTER 6 open · 0 closed · win — · net —
🔗 Dashboard
```

## Commands & Environment Variables

```powershell
# Start foreground server (http://127.0.0.1:8379)
.\.venv\Scripts\python.exe -u radar\server.py

# Run v3 walk-forward backtest & regenerate BACKTEST_REPORT.md
.\.venv\Scripts\python.exe radar\backtest.py

# Run full test suite
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

- `PAPER_TRADE=0` (default `LIVE`), `FUTURES_COST_BPS=15`, `RISK_PER_TRADE_RS=10000`, `TRACKING_START_DATE=YYYY-MM-DD` (auto-initialized on first v3 `20:30` scan if unset).
