"""Run the six new repaired-report cells and assemble the 2×2×2 design."""
import argparse
import hashlib
from itertools import combinations, product
import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]

FACTORS = {
    "Ranking": ("Diffusion", "RRG Distance"),
    "Quadrant": ("Q1+Q2", "Q1 only"),
    "Order": ("Rank First", "Filter First"),
}
CELLS = dict(zip((f"F{i:02d}" for i in range(1, 9)), product(*FACTORS.values())))
BASELINES = {"F01": "Report_base", "F08": "Pure_RRG_Q1"}
METRICS = {
    "CAGR": "年化收益率",
    "Sharpe": "夏普比率",
    "Volatility": "年化波动率",
    "Maximum_Drawdown": "最大回撤",
    "Turnover": "annualized_two_way_turnover",
}
TARGET = ROOT / "results/factorial_repaired_2x2x2"


def select_cells(breadth, distance, quadrant):
    scores = {}
    for cell, (signal, quadrants, order) in CELLS.items():
        ranking = breadth if signal == "Diffusion" else distance
        allowed = quadrant.isin((1, 2) if quadrants == "Q1+Q2" else (1,))
        eligible_ranks = ranking.where(allowed) if order == "Filter First" else ranking
        top = eligible_ranks.rank(axis=1, ascending=False, method="first").le(6)
        scores[cell] = (top & allowed).astype(float)
    return scores


def contrasts():
    """Factorial differences use positive minus negative levels in FACTORS."""
    rows = {}
    for degree, kind in [(1, "main"), (2, "two_way"), (3, "three_way")]:
        for factors in combinations(range(3), degree):
            label = " × ".join(list(FACTORS)[i] for i in factors)
            rows[label] = (kind, [
                np.prod([1 if cell[i] == list(FACTORS.values())[i][1] else -1
                         for i in factors]) / 2 ** (3 - degree)
                for cell in CELLS.values()
            ])
    for i, factor in enumerate(FACTORS):
        others = [j for j in range(3) if j != i]
        for levels in product(*(list(FACTORS.values())[j] for j in others)):
            label = f"{factor} | {' / '.join(levels)}"
            rows[label] = ("conditional", [
                (1 if cell[i] == FACTORS[factor][1] else -1)
                if tuple(cell[j] for j in others) == levels else 0
                for cell in CELLS.values()
            ])
    rows["Pure_RRG_Q1 − Report_base"] = ("baseline_gap", [-1, 0, 0, 0, 0, 0, 0, 1])
    table = pd.DataFrame.from_dict(
        {name: [kind, *weights] for name, (kind, weights) in rows.items()},
        orient="index", columns=["kind", *CELLS],
    ).rename_axis("contrast")
    assert len(table) == 20 and (table[list(CELLS)].sum(axis=1) == 0).all()
    return table


def use_settlements(close, open_, plans, dates, metadata):
    for plan in plans.itertuples():
        code, formation, execution = plan.code, plan.formation_date, plan.execution_date
        assert metadata.at[code, "delist_date"] == plan.official_delist_date
        assert formation == dates[dates >= plan.official_delist_date][0]
        assert execution == close.index[close.index.get_loc(formation) + 1]
        assert plan.nav_date <= formation and plan.nav_ann_date <= formation
        assert plan.factor_date <= plan.nav_date
        assert pd.isna(open_.at[execution, code])
        np.testing.assert_allclose(plan.adjusted_settlement_price,
                                   plan.unit_nav * plan.adjustment_factor)
        close.at[execution, code] = plan.adjusted_settlement_price
        open_.at[execution, code] = plan.adjusted_settlement_price


def new_portfolio(weights, close, open_, metadata, plans, run):
    from rrg_report_tushare import validate
    from src.backtest import portfolio_stats, run_vbt_backtest

    assert np.isfinite(weights.to_numpy()).all() and weights.min().min() >= -1e-8
    assert weights.sum(axis=1).max() <= 1 + 1e-5
    for code in weights:
        used = weights.index[weights[code] > 1e-8]
        assert (used >= metadata.at[code, "list_date"]).all()
        retired = metadata.at[code, "delist_date"]
        if pd.notna(retired):
            assert (used < retired).all()
    pf = run_vbt_backtest(weights, close, open_, fees=run["fees"],
                         slippage=run["slippage"], init_cash=run["initial_cash"])
    checks = validate(pf, weights, close, run["fees"])
    nav = pf.value()
    orders = pf.orders.records_readable
    signed = orders.Size.where(orders.Side.eq("Buy"), -orders.Size)
    shares = orders.assign(signed=signed).pivot_table(
        index="Timestamp", columns="Column", values="signed", aggfunc="sum"
    ).reindex(index=close.index, columns=close.columns).fillna(0.).cumsum()
    for plan in plans.itertuples():
        assert shares.loc[plan.execution_date:, plan.code].abs().max() < 1e-5
    for code in close:
        last_mark = close[code].last_valid_index()
        if last_mark is not None:
            assert not shares.loc[shares.index > last_mark, code].gt(1e-5).any(), code
    execution_by_code = plans.set_index("code").execution_date
    checks["estimated_settlements"] = int(
        (orders.Side.eq("Sell") & orders.Timestamp.eq(orders.Column.map(execution_by_code))).sum()
    )
    checks["retired_positions_zero_after_settlement"] = True
    before = nav.shift(1).fillna(run["initial_cash"])
    traded = orders.Size * orders.Price / orders.Timestamp.map(before)
    stats = dict(portfolio_stats(pf), annualized_two_way_turnover=(
        float(traded.sum() * run["annualization"] / len(close))
    ))
    return nav / run["initial_cash"], stats, checks, orders


def main(archive, target):
    from rrg_pipeline import bind_upstream, verify_upstream, write_json
    from rrg_report_tushare import START, END, sha

    source = archive / "results/rrg_tushare_repaired_20261107"
    signals = archive / "results/rrg_report_settings_20261107"
    official = ROOT / "reports/english"
    run = json.loads((source / "run.json").read_text())
    assert run == json.loads((ROOT / "results/04_validation/main_run.json").read_text())
    assert (run["period"], run["params"], run["fees"], run["slippage"],
            run["annualization"], run["initial_cash"]) == (
        [START, END], [220, 60, 20, 6], .0003, 0, 252, 1e7,
    )
    database = source / "inputs.duckdb"
    assert sha(database) == run["input_sha256"]
    assert verify_upstream() == run["upstream_commit"]
    bind_upstream(database)

    import cvxpy
    import vectorbt as vbt
    from src.backtest import build_exposure_panel, mask_listed
    from src.data_provider import fetch_etf_daily
    from src.factor_algo import classify_quadrant
    from src.optimizer import batch_optimize
    from src.strategy import distance_from_center

    report_nav = pd.read_csv(official / "data/net_nav.csv", index_col=0, parse_dates=True)
    report_stats = pd.read_csv(official / "tables/main_performance.csv", index_col="strategy")
    panel = pd.read_parquet(source / "candidate_etf_panel.parquet")
    dates = panel.index
    cached = {
        "breadth": signals / "diffusion_etf/free_float_diffusion.parquet",
        "ratio": signals / "rs_ratio.parquet",
        "momentum": signals / "rs_momentum.parquet",
        "industry_weights": source / "visible_etf_industry_weights.parquet",
        "candidate_panel": source / "candidate_etf_panel.parquet",
        "settlements": source / "approved_nav_settlement_plan.csv",
    }
    breadth, ratio, momentum = [pd.read_parquet(cached[key]).loc[dates]
                                for key in ("breadth", "ratio", "momentum")]
    assert breadth.columns.equals(ratio.columns) and ratio.columns.equals(momentum.columns)
    quadrant = classify_quadrant(ratio, momentum)
    distance = distance_from_center(ratio, momentum)
    scores = select_cells(breadth, distance, quadrant)
    archived_checks = {}
    for cell, name in BASELINES.items():
        expected = pd.read_parquet(source / f"{name}_signals.parquet")
        pd.testing.assert_frame_equal(scores[cell], expected, check_freq=False, check_names=False)
        archived_checks[cell] = {"strategy": name, "identical_signals": True, "formations": len(dates)}

    exposures = build_exposure_panel(panel, pd.read_parquet(cached["industry_weights"]))
    assert set(exposures) == set(dates)
    history = pd.read_csv(source / "effective_candidate_history.csv", parse_dates=["date"])
    for date, group in history.groupby("date"):
        assert set(group.code) == set(exposures[date].index)
    assert history.date.nunique() == len(dates)
    columns = sorted(set().union(*(set(matrix.index) for matrix in exposures.values())))
    close, open_, _ = fetch_etf_daily(columns, START, END, lookback=25)
    close, open_ = close.loc[START:, columns], open_.loc[START:, columns]
    pd.testing.assert_index_equal(close.index.as_unit("ns"), report_nav.index, check_names=False)
    assert len(close) == 1756
    metadata = pd.read_parquet(source / "etf_metadata_audit.parquet").set_index("ts_code")
    plans = pd.read_csv(cached["settlements"], parse_dates=[
        "official_delist_date", "formation_date", "execution_date", "nav_date", "nav_ann_date", "factor_date"
    ])
    use_settlements(close, open_, plans, dates, metadata)
    executable = dates[dates < close.index[-1]]
    assert len(executable) == 87
    target.mkdir(parents=True, exist_ok=False)
    print("Baseline signals identical; repaired inputs and ETF universe verified.", flush=True)

    nav, performance, allocation, picks, checks = {}, [], [], [], {}
    previous = vbt.settings.portfolio["call_seq"]
    vbt.settings.portfolio["call_seq"] = "auto"
    try:
        for cell, levels in CELLS.items():
            score = scores[cell]
            print(cell, *levels, flush=True)
            if cell in BASELINES:
                name = BASELINES[cell]
                nav[cell], stats = report_nav[name], report_stats.loc[name]
                weights = pd.read_parquet(source / f"{name}_weights.parquet")
                provenance = name
            else:
                weights = mask_listed(batch_optimize(
                    score, exposures=exposures, dates=dates, preset="base", strict=True,
                ), metadata).reindex(columns=columns).fillna(0.)
                nav[cell], stats, checks[cell], orders = new_portfolio(
                    weights, close, open_, metadata, plans, run
                )
                orders.to_csv(target / f"{cell}_orders.csv", index=False)
                weights.to_parquet(target / f"{cell}_weights.parquet")
                provenance = "new"
            score.to_parquet(target / f"{cell}_signals.parquet")
            counts = score.loc[executable].sum(axis=1).astype(int)
            perf = {metric: float(stats[key]) for metric, key in METRICS.items()}
            performance.append(dict(cell=cell, **dict(zip(FACTORS, levels)), source=provenance,
                                    **perf, Mean_Selected_Industries=counts.mean()))
            for d, k in counts.items():
                w = weights.loc[d].fillna(0.)
                chosen = score.columns[score.loc[d].astype(bool)]
                matrix = exposures[d]
                aligned = matrix.reindex(columns=chosen, fill_value=0)
                actual_exposure = aligned.T @ w.reindex(matrix.index, fill_value=0)
                if k:
                    assert actual_exposure.max() <= 1 / k + 1e-6
                allocation.append(dict(
                    cell=cell, formation_date=d, k=k, cap=1 / k if k else np.nan,
                    q1=int(quadrant.loc[d, chosen].eq(1).sum()),
                    q2=int(quadrant.loc[d, chosen].eq(2).sum()),
                    target_cash=max(0., 1 - w.sum()),
                    largest_etf_weight=w.max(), target_etf_hhi=w.pow(2).sum(),
                    max_selected_exposure=actual_exposure.max() if k else np.nan,
                ))
                picks.extend(dict(cell=cell, formation_date=d, industry=s,
                                  quadrant=int(quadrant.at[d, s]), diffusion=breadth.at[d, s],
                                  rs_ratio=ratio.at[d, s], rs_momentum=momentum.at[d, s],
                                  distance=distance.at[d, s]) for s in chosen)
    finally:
        vbt.settings.portfolio["call_seq"] = previous

    nav = pd.DataFrame(nav).rename_axis("date")
    monthly = nav.resample("ME").last().pct_change(fill_method=None).loc["2019":]
    assert monthly.shape == (87, 8) and monthly.notna().all().all()
    archived_monthly = pd.read_csv(source / "monthly_returns_complete.csv", index_col=0, parse_dates=True)
    for cell, name in BASELINES.items():
        np.testing.assert_allclose(monthly[cell], archived_monthly[name], rtol=0, atol=1e-12)
    perf = pd.DataFrame(performance).set_index("cell")
    weights = contrasts()
    metric_data = perf[[*METRICS, "Mean_Selected_Industries"]]
    differences = weights[list(CELLS)] @ metric_data
    differences.insert(0, "Mean_Monthly_Net_Return", weights[list(CELLS)] @ monthly.mean())
    differences.insert(0, "kind", weights.kind)
    perf.to_csv(target / "performance.csv")
    weights.to_csv(target / "contrast_weights.csv")
    differences.to_csv(target / "effects.csv")
    nav.to_csv(target / "daily_nav.csv")
    monthly.to_csv(target / "monthly_returns.csv")
    pd.DataFrame(allocation).to_csv(target / "monthly_allocation.csv", index=False)
    pd.DataFrame(picks).to_csv(target / "industry_picks.csv", index=False)
    write_json(target / "validation.json", dict(
        report_settings=run, optimizer="base, strict, dynamic 1/k",
        execution="next-open, auto sell-first, zero exits, archived settlement prices",
        trading_days=len(nav), complete_months=len(monthly), executable_formations=len(executable),
        candidate_etfs=len(columns), baseline_checks=archived_checks, new_backtest_checks=checks,
        versions={"pandas": pd.__version__, "cvxpy": cvxpy.__version__, "vectorbt": vbt.__version__},
        cache_sha256={key: hashlib.sha256(path.read_bytes()).hexdigest()
                      for key, path in cached.items()},
    ))
    print(perf.to_string(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ROOT.parent / "Factor_Replication")
    parser.add_argument("--output", type=Path, default=TARGET)
    args = parser.parse_args()
    main(args.archive, args.output)
