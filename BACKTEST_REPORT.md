# Walk-Forward Backtest Report (NSE F&O)

- **Generated**: 2026-12-21 12:04 IST
- **In-Sample (IS) Window**: 2026-06-15 to 2026-10-05 (78 sessions)
- **Out-of-Sample (OOS) Window**: 2026-10-06 to 2026-12-18 (52 sessions)
- **Cost Assumption**: 15 bps (0.15% round-trip futures)
- **Executable Entry**: 09:45 IST (09:15 30m bar close)
- **Universe**: Point-in-time NSE F&O `STF` constituents on each date (no survivorship bias).
- **Lookahead Guards**: Overnight catalysts strictly `(d 15:30, d+1 09:10)`; same-day stops/targets checked strictly on bars after entry.

## Per-Engine Out-of-Sample (OOS) Results

| Engine | Status | n (OOS) | Win% | Net Expectancy | Median Net | Avg Win | Avg Loss | Excess vs Nifty | Max DD (Eq-Wt) | 95% CI |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `overnight_catalyst` | ENABLED | 71 | 62.0% | +0.45% | +0.42% | +2.06% | -2.18% | +0.46% | -2.60% | [-0.23%, +1.12%] |
| `results_pead` | ENABLED | 39 | 53.8% | +0.79% | +0.53% | +2.91% | -1.68% | +0.16% | -1.64% | [-0.13%, +1.71%] |
| `oi_quadrant` | DISABLED | 121 | 47.9% | -0.06% | -0.12% | +2.63% | -2.53% | +0.14% | -7.90% | [-0.65%, +0.53%] |
| `sector_laggard` | ENABLED | 39 | 53.8% | +0.17% | +0.26% | +1.89% | -1.83% | -0.29% | -2.67% | [-0.69%, +1.03%] |
| `pullback_breakout` | DISABLED | 24 | 37.5% | -1.04% | -0.69% | +1.85% | -2.77% | -0.47% | -5.93% | [-2.21%, +0.14%] |

## Per-Engine In-Sample (IS) Reference

| Engine | n (IS) | Win% | Net Expectancy | Median Net | Excess vs Nifty | Max DD | 95% CI |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `overnight_catalyst` | 105 | 49.5% | -0.18% | -0.11% | -0.15% | -7.08% | [-0.64%, +0.28%] |
| `results_pead` | 19 | 36.8% | -0.67% | -0.41% | -0.78% | -2.89% | [-1.29%, -0.05%] |
| `oi_quadrant` | 160 | 43.1% | -0.26% | -0.25% | -0.30% | -9.63% | [-0.67%, +0.15%] |
| `sector_laggard` | 24 | 41.7% | -0.37% | -0.20% | -0.85% | -3.34% | [-1.27%, +0.53%] |
| `pullback_breakout` | 109 | 49.5% | +0.22% | -0.02% | +0.24% | -3.75% | [-0.28%, +0.72%] |

## OI Quadrant Breakdown (OOS)

| Quadrant | n (OOS) | Win% | Net Expectancy | Excess vs Nifty |
| --- | ---: | ---: | ---: | ---: |
| `long_buildup` | 28 | 42.9% | -0.09% | +0.10% |
| `short_buildup` | 66 | 45.5% | -0.43% | +0.44% |
| `short_covering` | 23 | 60.9% | +1.28% | -0.75% |
| `long_unwinding` | 4 | 50.0% | -1.46% | +0.62% |

## Equal-Weight Top-5 Portfolio (Max 5 Open, Max 2/Sector)

- **All engines combined (OOS)**: n=127, win%=54.3%, net exp=+0.10%, excess vs Nifty=+0.07%, max DD=-10.97%
- **OOS-gated surviving engines**: n=98, win%=58.2%, net exp=+0.66%, excess vs Nifty=+0.44%, max DD=-4.60%

## What Remains Unproven / Caveats

- Backtest covers one 6-month market regime (Jun-Dec 2026); longer multi-year bear/chop regimes remain untested.
- All per-engine 95% CIs in OOS still straddle zero (n=24 to 121), and IS vs OOS regime performance differed (e.g. `overnight_catalyst` & `results_pead` were negative in Jun-Oct IS and positive in Oct-Dec OOS; `sector_laggard` had +0.17% net expectancy but -0.29% excess vs Nifty).
- Overnight catalyst engine in historical backtest uses announcement text/description without full historical PDF extraction for every announcement, and without live LLM structured extraction.
- Pre-results engine is demoted to `WATCH` only and never emits automated `LONG`/`SHORT` entries.
- Paper-trade verification via `data/track.json` at live 09:30 confirmation prices is required before live capital deployment.
