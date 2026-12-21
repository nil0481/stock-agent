# Walk-Forward Backtest Report (NSE F&O)

- **Generated**: 2026-12-21 12:42 IST
- **In-Sample (IS) Window**: 2026-06-15 to 2026-10-05 (78 sessions)
- **Out-of-Sample (OOS) Window**: 2026-10-06 to 2026-12-18 (52 sessions)
- **Cost Assumption**: 15 bps (0.15% round-trip futures)
- **Executable Entry & Confirmation**: 09:30/09:45 live-identical confirm (gap + open + VWAP + vol_pace >= 1.1x)
- **Universe**: Point-in-time NSE F&O `STF` constituents on each date (no survivorship bias).
- **Zero Selection Bias**: Engines are NEVER selected on OOS and re-tested on that same OOS. Status is `PROVISIONAL` when OOS > 0 but IS <= 0 or 95% CI straddles 0.

## Per-Engine Out-of-Sample (OOS) Results (09:30 ENTER trades only)

| Engine | Status | n (OOS) | Win% | Net Expectancy | Median Net | Avg Win | Avg Loss | Excess vs Nifty | Max DD (Eq-Wt) | 95% CI |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `overnight_catalyst` | DISABLED | 4 | 75.0% | -0.08% | +0.43% | +1.04% | -3.46% | -0.31% | -0.69% | [-2.47%, +2.31%] |
| `results_pead` | PROVISIONAL | 13 | 61.5% | +1.20% | +1.07% | +2.90% | -1.54% | +0.83% | -1.36% | [-0.26%, +2.65%] |
| `oi_quadrant` | PROVISIONAL | 37 | 56.8% | +0.73% | +0.66% | +2.99% | -2.23% | +0.20% | -1.79% | [-0.34%, +1.80%] |
| `sector_laggard` | DISABLED | 8 | 37.5% | -1.00% | -1.26% | +1.85% | -2.70% | -1.71% | -2.40% | [-2.95%, +0.96%] |
| `pullback_breakout` | PROVISIONAL | 7 | 57.1% | +0.90% | +0.21% | +2.53% | -1.28% | +1.15% | -0.63% | [-1.25%, +3.04%] |

## Per-Engine In-Sample (IS) Reference

| Engine | n (IS) | Win% | Net Expectancy | Median Net | Excess vs Nifty | Max DD | 95% CI |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `overnight_catalyst` | 4 | 50.0% | -0.14% | +0.30% | -0.64% | -0.80% | [-3.11%, +2.82%] |
| `results_pead` | 9 | 22.2% | -1.15% | -1.60% | -1.09% | -2.05% | [-2.08%, -0.22%] |
| `oi_quadrant` | 62 | 40.3% | -0.27% | -0.43% | -0.54% | -5.46% | [-1.01%, +0.47%] |
| `sector_laggard` | 9 | 77.8% | +1.08% | +1.55% | +0.19% | -0.31% | [+0.11%, +2.05%] |
| `pullback_breakout` | 31 | 45.2% | +0.08% | -0.24% | -0.08% | -2.37% | [-0.80%, +0.96%] |

## 09:30 Confirmation Value-Add (OOS Counterfactuals)

| Action | n (OOS) | Win% | Net Expectancy | Excess vs Nifty |
| --- | ---: | ---: | ---: | ---: |
| `ENTER` | 69 | 56.5% | +0.59% | +0.17% |
| `WAIT_counterfactual` | 132 | 46.2% | -0.10% | +0.04% |
| `DROP_counterfactual` | 36 | 47.2% | -0.80% | -0.31% |

## Unbiased Top-5 Portfolio Results (Max 5 Open, Max 2/Sector)

- **All engines (OOS, no selection)**: n=70, win%=57.1%, net exp=+0.66%, excess vs Nifty=+0.25%, max DD=-4.55%
- **IS-selected engines (pullback_breakout, sector_laggard) tested on untouched OOS**: n=18, win%=50.0%, net exp=+0.07%, excess vs Nifty=-0.01%, max DD=-1.98%
- **Expanding Monthly Nested Walk-Forward (strictly past-month refit)**: n=43, win%=46.5%, net exp=+0.06%, excess vs Nifty=-0.16%, max DD=-3.13%

## What Remains Unproven / Honest Caveats

- **No statistical proof of edge yet**: All per-engine OOS 95% confidence intervals straddle zero, and every `PROVISIONAL` engine (`results_pead`, `oi_quadrant`, `pullback_breakout`) was negative in IS or had a 95% CI crossing zero. Unbiased IS-selected (`+0.07%` net) and nested walk-forward (`+0.06%` net) portfolios are near flat after 15 bps costs.
- **Sample & regime length**: Backtest spans one 6-month window (Jun–Dec 2026); multi-year bear and sideways regimes are untested.
- **Historical catalyst coverage**: Backtest uses NSE announcement text without full historical PDF extraction or live LLM extraction.
- **Live tracking required**: Every evening pick and 09:30 `ENTER`/`WAIT`/`DROP` decision is permanently logged in `data/track.json` so live confirmation quality and net expectancy can be verified before risking capital.
