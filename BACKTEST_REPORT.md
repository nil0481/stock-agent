# v3 Walk-Forward Backtest Report (NSE F&O)

- **Generated**: 2026-12-21 13:18 IST
- **In-Sample (IS) Window**: 2026-06-15 to 2026-10-05 (78 sessions)
- **Out-of-Sample (OOS) Window**: 2026-10-06 to 2026-12-18 (52 sessions)
- **Cost Assumption**: 15 bps (0.15% round-trip futures)
- **Executable Entry & Confirmation**: 09:30/09:45 live-identical confirm (gap + open + VWAP + vol_pace >= 1.1x)
- **Universe**: Point-in-time NSE F&O `STF` constituents on each date.
- **Zero Selection Bias**: `ENABLED` requires IS > 0 AND OOS > 0 AND 95% CI > 0; otherwise `PROVISIONAL`, `WATCH-BIAS`, `UNVALIDATED`, or `DISABLED`.

## Per-Engine Out-of-Sample (OOS) Results (09:30 ENTER trades)

| Engine | Status | n (OOS) | Win% | Net Exp | Median | Avg Win | Avg Loss | Ex Nifty | Max DD | Max Gap SL | 95% CI |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `pre_results_anticipation` | PROVISIONAL | 24 | 50.0% | +0.10% | +0.23% | +3.99% | -3.78% | -2.54% | -3.52% | -6.44% | [-1.71%, +1.92%] |
| `overnight_catalyst` | PROVISIONAL | 5 | 80.0% | +0.41% | +0.85% | +1.38% | -3.46% | +0.42% | -0.69% | n/a | [-1.68%, +2.49%] |
| `daily_momentum` | DISABLED | 12 | 41.7% | -0.37% | -0.69% | +1.40% | -1.64% | -0.08% | -2.12% | n/a | [-1.45%, +0.70%] |
| `results_pead` | PROVISIONAL | 14 | 64.3% | +1.20% | +1.16% | +2.72% | -1.54% | +0.88% | -1.36% | n/a | [-0.15%, +2.55%] |
| `oi_quadrant` | PROVISIONAL | 37 | 59.5% | +0.83% | +0.89% | +3.02% | -2.38% | +0.28% | -1.75% | n/a | [-0.24%, +1.91%] |
| `sector_laggard` | DISABLED | 8 | 37.5% | -1.00% | -1.26% | +1.85% | -2.70% | -1.71% | -2.40% | n/a | [-2.95%, +0.96%] |
| `pullback_breakout` | DISABLED | 13 | 53.8% | -0.20% | +0.21% | +2.20% | -3.00% | +0.10% | -2.24% | n/a | [-2.03%, +1.62%] |
| `brokerage_action` | UNVALIDATED | 0 | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |

## Per-Engine In-Sample (IS) Reference

| Engine | n (IS) | Win% | Net Exp | Median | Ex Nifty | Max DD | Max Gap SL | 95% CI |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `pre_results_anticipation` | 23 | 47.8% | -0.22% | -0.68% | -0.48% | -4.43% | -12.71% | [-2.27%, +1.83%] |
| `overnight_catalyst` | 5 | 40.0% | -1.10% | -0.94% | -0.92% | -1.10% | -4.02% | [-4.06%, +1.87%] |
| `daily_momentum` | 30 | 60.0% | +1.13% | +0.24% | +0.98% | -1.97% | n/a | [-0.02%, +2.29%] |
| `results_pead` | 10 | 20.0% | -1.69% | -1.71% | -1.46% | -3.35% | n/a | [-3.05%, -0.34%] |
| `oi_quadrant` | 61 | 41.0% | -0.24% | -0.22% | -0.53% | -5.46% | n/a | [-0.99%, +0.50%] |
| `sector_laggard` | 8 | 75.0% | +1.02% | +1.18% | +0.23% | -0.31% | n/a | [-0.07%, +2.11%] |
| `pullback_breakout` | 35 | 45.7% | +0.18% | -0.20% | -0.04% | -1.68% | n/a | [-0.62%, +0.99%] |
| `brokerage_action` | 0 | n/a | n/a | n/a | n/a | n/a | n/a | n/a |

## Overnight Catalyst Coverage Diagnostics (IS + OOS Combined)

- Seen: 7053 | Routine filtered: 4276 | Credit-rating filtered: 192 | Neutral kw: 2331
- Amount missing: 201 | Mcap/Rev missing: 0 | Low materiality: 31 | Passed materiality: 22 | Passed ENTER: 21 | WATCH: 1

## 09:30 Confirmation Value-Add (OOS)

| Action | n (OOS) | Win% | Net Exp | Ex Nifty |
| --- | ---: | ---: | ---: | ---: |
| `ENTER` | 113 | 54.9% | +0.33% | -0.44% |
| `WAIT_counterfactual` | 219 | 46.6% | -0.16% | +0.05% |
| `DROP_counterfactual` | 51 | 51.0% | -0.37% | -0.26% |

## Unbiased Top-5 Portfolio Results (Max 5 Open, Max 2/Sector)

- **All trade engines (OOS)**: n=74, win%=56.8%, net exp=+0.59%, exNifty=+0.25%, max DD=-4.55%
- **IS-selected (daily_momentum, pullback_breakout, sector_laggard) on untouched OOS**: n=34, win%=47.1%, net exp=-0.46%, exNifty=-0.34%, max DD=-4.92%
- **Expanding Monthly Nested Walk-Forward**: n=78, win%=51.3%, net exp=+0.13%, exNifty=+0.17%, max DD=-5.33%

## What Remains Unproven / Honest Caveats

- **No confirmed statistical edge yet**: `PROVISIONAL` engines (`pre_results_anticipation`, `overnight_catalyst`, `results_pead`, `oi_quadrant`) have OOS CIs crossing zero or negative IS performance. No engine carries `ENABLED` without positive IS + OOS and CI > 0 (or 15+ live positive sessions).
- **`brokerage_action`**: Marked `UNVALIDATED` (no historical brokerage dataset; live-track only until 30+ live signals are scored).
- **`pre_results_anticipation`**: If OOS <= 0, ships as `WATCH-BIAS` only (never `ENTER`); gap-risk is flagged explicitly (`EXIT-BEFORE-RESULTS` vs `HOLD-THROUGH-RESULTS`).
- **Live tracking**: Cumulative stats count picks on/after `TRACKING_START_DATE` in `data/track.json` separately by engine and slot.
