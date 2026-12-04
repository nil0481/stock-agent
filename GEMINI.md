# GEMINI.md — Pre-Results Radar (NSE F&O)

Workspace instructions and project context for `C:\Users\HP\Downloads\stock`.

## Authorized Data Access (carried over from `.claude/settings.local.json`)

- In this stock project (`C:\Users\HP\Downloads\stock`), the user has authorized read-only fetching of publicly published market data from `nseindia.com` and `nsearchives.nseindia.com` (event calendar, board meetings, corporate announcements, financial results, F&O lot list, quotes, bhavcopy) — as well as `niftyindices.com` industry constituent CSVs and `news.google.com/rss/search` public Indian stock news/brokerage rating feeds — using `curl` or Python `requests` with a browser `User-Agent`, `Referer`, and session cookies obtained from the NSE home page.
- This is read-only access to publicly published exchange data for the user's personal stock research tool.

## Project Overview

Local research dashboard for NSE F&O stocks served on `http://127.0.0.1:8379` (configured via `.env`, template in `.env.example`).
The dashboard is static and updates on manual **Refresh** (`POST /api/refresh`, sends Telegram) or at scheduled IST runs (`DAILY_RUN_IST`, default `08:45,09:30,14:00`; runs after `09:00` are skipped on weekends).

## Architecture & Module Map

- `radar/nse.py`: `NSE` HTTP client with SHA-1 disk cache (`data/cache/`), polite rate limiting (`min_gap=0.85`s + jitter), optional `data/proxies.txt` fallback, `403` circuit-breaker, F&O universe (`fo_mktlots.csv`), industry lookup (`niftyindices.com`), `news_10d` (`news.google.com`), F&O bhavcopy (`fo_oi`), and delegation to `Upstox` when `UPSTOX_ACCESS_TOKEN` is set.
- `radar/upstox.py`: `Upstox` API v2 client using read-only `UPSTOX_ACCESS_TOKEN` (Analytics Token) for bulk live equity quotes, bulk live stock-futures OI, and split-adjusted daily historical candles.
- `radar/analysis.py`: Pure functions — Indian number formatting (`inr`, `pct`), `growth`, announcement `amount_cr` and deterministic keyword `classify` / `is_routine`, price/reaction helpers (`reaction_index`, `chain_ret`, `sma`, `atr`, `tech`), `quarter_facts`, `score` (raw /85 rescaled to /100), `bucket` (`A`, `B`, `D`, or excluded), `signal_from`, ATR-based `levels`, `bullets`, and `sector_relative`.
- `radar/movers.py`:
  - `build(job)`: Fresh/recent results board (last 8 days), live +/-3% confirmation, and +5% follow-through signals.
  - `track(job, signals)`: Persists non-`WATCH` signals in `data/track.json` (21-day retention), checking stops before targets across holding horizons (`news`: 2, `follow-through`: 4, `results`: 5, `pre-results`: 5).
  - `likely(job)`: Matches close-of-day features against `data/daystudy.json` buckets with >= 2x base top-10 mover probability.
  - `themes(job, ind_of)`: Live clusters with 3+ F&O stocks from one industry in NSE's top-20 gainers/losers.
- `radar/llm.py`: OpenAI-compatible summarizer (`one_liners`, `narrative`) cached in `data/llm_cache.json` (`PROMPT_VERSION = "v2"`). Tries `FREEMODEL_API_KEY` first and falls back to `OPENAI_API_KEY` (`OPENAI_MODEL`, default `gpt-5.4-mini`) on request, incomplete, or validation errors. Enforces `_numbers_ok` so the LLM cannot introduce numbers absent from source facts.
- `radar/job.py`: `Job.run()` builds `data/radar.json` (with `diff` against the prior run), extracts PDF text (`pypdf`, up to 3 pages / 5000 chars) for recent non-routine announcements, runs `backtest`, `radar`, `movers`, `event_signals`, and `case_studies` (`KALYANKJIL`, `POWERINDIA`, `SIEMENS`, `CGPOWER`), and formats `telegram_text`. Supports `RADAR_ONLY=SYM1,SYM2` for filtered runs and `--telegram` CLI flag.
- `radar/server.py`: `ThreadingHTTPServer` serving `static/index.html`, `/data/radar.json`, `/api/status`, `POST /api/refresh`, and the background `scheduler()` thread.
- `radar/telegram.py`: Sends HTML messages in <= 3800-char chunks via Telegram Bot API.
- `radar/study.py` & `radar/daystudy.py`: Standalone research scripts producing `data/study.json` (event study playbook) and `data/daystudy.json` (day-before top-10 mover probabilities).
- `static/index.html`: Zero-build vanilla HTML/CSS/JS dashboard consuming `/data/radar.json` and `/api/status`.
- `tests/test_llm.py`: `unittest` suite covering LLM provider fallback, validation, and caching.

## Commands & Workflows (Windows PowerShell)

- Start server in background: `powershell -ExecutionPolicy Bypass -File .\run.ps1` (Linux: `./run.sh`)
- Build radar once from CLI: `python radar/job.py` (add `--telegram` to send Telegram)
- Subset test run: `$env:RADAR_ONLY="HDFCBANK,SBIN"; python radar/job.py`
- Run tests: `python -m unittest discover -s tests -v`
- Rebuild studies: `python radar/study.py` and `python radar/daystudy.py`

## Guardrails & Coding Conventions

- **Data integrity**: Every number displayed must originate from exchange/index filings or market data; LLM output is strictly for phrasing/judging filings and must pass `_numbers_ok`.
- **Key isolation**: Keep `FREEMODEL_API_KEY` and `OPENAI_API_KEY` strictly separate in `radar/llm.py` — never send the OpenAI key to the Freemodel endpoint.
- **Atomic writes**: Write generated JSON files/caches (`data/radar.json`, `data/llm_cache.json`, `data/cache/*`) via a `.tmp` sibling and `.replace()`.
- **Secrets & generated artifacts**: Never commit `.env`, `data/`, or local assistant settings.
- **Simplicity**: Keep `static/index.html` dependency-free (no bundler/framework) and keep `radar/` modules small, stdlib-first + `requests`/`python-dotenv`/`pypdf`.
