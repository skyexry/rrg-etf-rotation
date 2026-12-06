# Out-of-sample RRG factorial experiment

The April 1–October 30, 2026 evaluation compares eight fixed RRG selection rules and two ETF benchmarks over seven complete months (142 trading days). It extends the original portfolios from the March 31 close. F04 earned **13.15%** after fees, ahead of Sector Momentum (**−6.76%**) and Equal-Weight ETFs (**−9.85%**). F05 led on cumulative return (**29.95%**) and Sharpe (**1.471**). F04 had a shallower drawdown than F05 (**−12.42%** versus **−21.51%**).

| Matched comparison | In-sample annualized gap (pp) | OOS cumulative gap (pp) | Positive OOS pairs |
| --- | ---: | ---: | ---: |
| Q1 only vs. Q1 + Q2 | +5.64 | −1.39 | 3/4 |
| Diffusion vs. RRG Distance | +3.39 | −1.27 | 1/4 |
| Filter First vs. Rank First | +3.10 | −11.96 | 0/4 |

Each gap averages four pairs that differ only on the named design dimension. All four Filter First portfolios had shallower maximum drawdowns than their matched Rank First portfolios. The table labels the different return horizons. The linked comparison table also reports annualized differences for both periods. Findings describe this seven-month observation window.

![Daily cumulative net returns and matched cumulative differences](out_of_sample_summary.png)

## Files

- [Ten-portfolio performance](performance_ranked.csv), [daily net asset value](daily_nav.csv) and [monthly net returns](monthly_returns.csv)
- [Twelve matched comparisons](matched_pairs.csv), [in-sample vs. OOS contrast summary](in_sample_vs_oos_effects.csv) and [F04 monthly benchmark gaps](f04_benchmark_monthly_comparison.csv)
- [Execution and accounting validation](validation.json) and [factorial rule definitions](../factorial_repaired_2x2x2/)

## Reproducing the evaluation

Use Python 3.12 and the repository requirements. An authorized local copy of the repaired Factor_Replication data, the original factorial run with its saved target weights, and the checked April–October input increment are required. Those underlying inputs and trade-level results stay in the local research archive.

From the repository root, run the following after pointing each input path at its local archive. The output directory must be new.

    python src/rrg_factorial_oos.py \
      --archive /path/to/Factor_Replication \
      --factorial-archive /path/to/local/original/factorial_repaired_2x2x2 \
      --inputs /path/to/unpacked/april-october-inputs \
      --output /path/to/new/oos-result

    python src/audit_rrg_oos_execution.py \
      --archive /path/to/Factor_Replication \
      --factorial-archive /path/to/local/original/factorial_repaired_2x2x2 \
      --inputs /path/to/unpacked/april-october-inputs \
      --output /path/to/new/oos-result

The extended run uses the archived March 31 target for the April 1 open. It then uses month-end formation, next-open execution, 3 bp per side, and the original dynamic sector-exposure caps. The October-end signal would execute in November, outside this evaluation. Holdings vintages are selected using information available as of each formation date. All ten pre-April net asset value paths matched their archived values. An independent audit verified adjusted opening prices across 70 portfolio-rebalance observations.
