"""Extend the archived ten portfolios using only the approved local April–October inputs."""
from pathlib import Path
import argparse
import sys
import json
from hashlib import file_digest

import duckdb
import pandas as pd
import numpy as np

REPO = Path(__file__).resolve().parents[1]
ANCHOR = pd.Timestamp('2026-03-31')
END = pd.Timestamp('2026-10-30')
START = pd.Timestamp('2018-12-28')
BENCH = {'Sector Momentum': 'Industry_momentum_220_6', 'Equal-Weight ETFs': 'ETF_equal_weight'}

sys.path.insert(0, str(REPO/'vendor/quantsplaybook_rrg'))
from rrg_pipeline import EXCLUDE, bind_upstream, verify_upstream
import rrg_repair_inputs as repair
from rrg_factorial import CELLS, BASELINES, select_cells, contrasts, use_settlements
from rrg_report_tushare import validate
from src.factor_algo import equal_weight_benchmark, compute_rrg, classify_quadrant
from src.strategy import distance_from_center, select_by_diffusion
from src.backtest import (build_overseas_share, build_report_universe_panel, build_exposure_panel,
                          mask_listed, run_vbt_backtest)
from src.optimizer import batch_optimize
from src.exposure import aggregate_industry_weights
import vectorbt as vbt


def source(name):
    return "read_parquet('" + (DATA/(name+'.parquet')).as_posix().replace("'", "''") + "')"


def table(con, sql):
    return con.execute(sql).df()


def datecols(frame, cols):
    for col in cols:
        frame[col] = pd.to_datetime(frame[col]).astype('datetime64[ns]')
    return frame


def wide(frame, value, key='code', when='date'):
    return frame.pivot(index=when, columns=key, values=value).sort_index().sort_index(axis=1)


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def init_db():
    db=ARCHIVE/'inputs.duckdb'
    config=json.loads((ARCHIVE/'run.json').read_text())
    assert digest(db)==config['input_sha256']
    assert verify_upstream()==config['upstream_commit']
    for line in (DATA/'SHA256SUMS.txt').read_text().splitlines():
        sha,name=line.split('  ',1)
        assert digest(DATA/name)==sha,name
    bind_upstream(db)
    con=duckdb.connect(str(db),read_only=True)
    con.execute('SET threads=4')
    for alias in ['open_days','citic_membership_intervals','citic_level1_daily','stock_daily_close',
                  'stock_daily_free_float','etf_daily_quotes','etf_adjustment_factors','etf_new_disclosures']:
        con.execute(f'CREATE TEMP VIEW oos_{alias} AS SELECT * FROM {source(alias)}')
    con.execute("""CREATE TEMP VIEW oos_members AS
       SELECT DISTINCT strptime(d.trade_date,'%Y%m%d')::DATE AS trade_date,
              m.ts_code AS stock_code,m.l1_code AS industry_code
       FROM oos_open_days d JOIN oos_citic_membership_intervals m
       ON d.trade_date>=m.in_date AND (m.out_date IS NULL OR d.trade_date<m.out_date)""")
    assert con.execute("""SELECT count(*) FROM (SELECT trade_date,stock_code
                          FROM oos_members GROUP BY 1,2 HAVING count(*)>1)""").fetchone()[0]==0
    return con,config


def build_signals(con, dates):
    it=table(con,"""SELECT trade_date AS date, code, close FROM zx_industry_daily
        WHERE trade_date >= DATE '2024-01-01' AND code NOT IN ('CI005029.CI','CI005030.CI')
        UNION ALL SELECT strptime(trade_date,'%Y%m%d')::DATE,ts_code,close FROM oos_citic_level1_daily""")
    ip=wide(datecols(it,['date']),'close')
    ratio,mom=compute_rrg(ip,equal_weight_benchmark(ip),220,60,20)
    for name,result in [('rs_ratio',ratio),('rs_momentum',mom)]:
        old=pd.read_parquet(SIGNALS/f'{name}.parquet')
        np.testing.assert_allclose(result.loc['2025-09-01':ANCHOR],old.loc['2025-09-01':ANCHOR],rtol=0,atol=1e-10)
    breadth_raw=table(con,"""WITH days AS (
       SELECT trade_date AS day FROM trade_days WHERE trade_date >= DATE '2024-09-01'
       UNION ALL SELECT strptime(trade_date,'%Y%m%d')::DATE FROM oos_open_days),
       matches AS (SELECT day,lag(day,220) OVER(ORDER BY day) AS lag_day FROM days),
       prices AS (SELECT date,stock_code,close FROM ashares_close WHERE date >= DATE '2024-09-01'
         UNION ALL SELECT strptime(trade_date,'%Y%m%d')::DATE,ts_code,close FROM oos_stock_daily_close),
       caps AS (SELECT date,stock_code,float_mv FROM ashares_float_mv WHERE date >= DATE '2025-09-01'
         UNION ALL SELECT strptime(trade_date,'%Y%m%d')::DATE,ts_code,float_mv_cny FROM oos_stock_daily_free_float),
       mem AS (SELECT trade_date,stock_code,industry_code FROM zx_membership WHERE trade_date >= DATE '2025-09-01'
         UNION ALL SELECT * FROM oos_members)
       SELECT d.day AS date,m.industry_code AS code,
              SUM(CASE WHEN now.close>prior.close THEN cap.float_mv ELSE 0 END)/SUM(cap.float_mv) AS breadth
       FROM matches d
       JOIN caps cap ON cap.date=d.day
       JOIN mem m ON m.trade_date=d.day AND m.stock_code=cap.stock_code
       JOIN prices now ON now.date=d.day AND now.stock_code=cap.stock_code
       JOIN prices prior ON prior.date=d.lag_day AND prior.stock_code=cap.stock_code
       WHERE now.close IS NOT NULL AND prior.close IS NOT NULL
         AND m.industry_code NOT IN ('CI005029.CI','CI005030.CI')
       GROUP BY 1,2 ORDER BY 1,2""")
    breadth=wide(datecols(breadth_raw,['date']),'breadth').reindex(ip.index).rolling(20).mean()
    old=pd.read_parquet(SIGNALS/'diffusion_etf/free_float_diffusion.parquet')
    np.testing.assert_allclose(breadth.loc['2026-01-01':ANCHOR],old.loc['2026-01-01':ANCHOR],rtol=0,atol=1e-10)
    assert all(frame.loc[dates].notna().all().all() for frame in (ratio,mom,breadth))
    scores=select_cells(breadth.loc[dates],distance_from_center(ratio,mom).loc[dates],
                        classify_quadrant(ratio,mom).loc[dates])
    for cell,name in BASELINES.items():
        prev=pd.read_parquet(ARCHIVE/f'{name}_signals.parquet')
        np.testing.assert_array_equal(scores[cell].loc[ANCHOR],prev.loc[ANCHOR])
    scores['Sector Momentum']=select_by_diffusion(ip.pct_change(220,fill_method=None),top_n=6).loc[dates].astype(float)
    return scores


def prices_and_meta(con):
    # Reuse the original metadata repair and taxonomy rules, with the OOS end date.
    repair.OUT=OUT/'input_audit'
    repair.OUT.mkdir(exist_ok=True)
    repair.RAW=ARCHIVE_ROOT/'data/rrg/repair_20261107/raw'
    repair.END=str(END.date())
    meta=repair.metadata().set_index('ts_code')
    traded=table(con,"""SELECT date,code,adjclose,adjopen,amount FROM etf_daily
         WHERE date>=DATE '2018-12-28'
       UNION ALL
       SELECT strptime(p.trade_date,'%Y%m%d')::DATE,p.ts_code,p.close*a.adj_factor,
              p.open*a.adj_factor,p.amount*1000
         FROM oos_etf_daily_quotes p JOIN oos_etf_adjustment_factors a USING(ts_code,trade_date)
        WHERE a.adj_factor>0""")
    traded=datecols(traded,['date'])
    for field in ['adjclose','adjopen']:
        traded[field]=traded[field].where(traded[field]>0)
    close,open_,amount=[wide(traded,k) for k in ['adjclose','adjopen','amount']]
    expected=pd.DatetimeIndex(table(con,"""SELECT trade_date AS date FROM trade_days WHERE trade_date>=DATE '2018-12-28'
         UNION ALL SELECT strptime(trade_date,'%Y%m%d')::DATE FROM oos_open_days ORDER BY 1""").date)
    pd.testing.assert_index_equal(expected.as_unit('ns'),close.index,check_names=False)
    return meta,close,open_,amount


def load_portfolios(con):
    # Old archive records and new releases coexist. Choose the revision known at
    # formation before aggregation so later announcements cannot hide an earlier vintage.
    data=table(con,"""SELECT * FROM etf_portfolio WHERE end_date >= DATE '2023-01-01'
      UNION ALL
      SELECT ts_code,symbol,strptime(ann_date,'%Y%m%d')::DATE,strptime(end_date,'%Y%m%d')::DATE,
             mkv,amount,stk_mkv_ratio,stk_float_ratio FROM oos_etf_new_disclosures""")
    hold=datecols(data,['ann_date','end_date'])
    mapping=table(con,"""SELECT trade_date,stock_code AS code,industry_code
      FROM zx_membership WHERE trade_date >= DATE '2022-12-01'
      UNION ALL SELECT trade_date,stock_code,industry_code FROM oos_members""")
    return hold, datecols(mapping,['trade_date'])


def build_weights(con,meta,close,amount,scores,formations):
    hold,mapping=load_portfolios(con)
    blocks={}
    for date in formations:
        # Vendor groups by ETF and quarter, using the latest fully available snapshot.
        h=hold.loc[hold.ann_date.le(date)&hold.end_date.le(date)].sort_values('ann_date',kind='stable')
        h=h.drop_duplicates(['code','end_date','symbol'],keep='last').sort_values(['end_date','code','symbol'])
        # Match the original rule: build the ADV winner panel first, then apply
        # active listing and same-formation price checks before exposures.
        eligible=meta.loc[meta.eligible].dropna(subset=['list_date','index_code'])
        h=h[h.code.isin(eligible.index)]
        sw=aggregate_industry_weights(h,mapping,anchor='end_date',denominator='nav')
        ovs=build_overseas_share(h)
        panel=build_report_universe_panel(eligible,amount,pd.DatetimeIndex([date]),
                                          lookback=20,overseas_share=ovs,overseas_threshold=.5)
        for index_code,code in panel.loc[date].dropna().items():
            listing,retirement=eligible.loc[code,['list_date','delist_date']]
            if (listing>date or (pd.notna(retirement) and retirement<=date)
                or code not in close or pd.isna(close.at[date,code])):
                panel.loc[date,index_code]=None
        blocks[date]=build_exposure_panel(panel,sw)[date]
        print('Candidates',date.date(),len(blocks[date]),flush=True)
    weights={}
    for name,signal in scores.items():
        target=batch_optimize(signal,exposures=blocks,dates=formations,preset='base',strict=True)
        target=mask_listed(target,meta).fillna(0.)
        for date,E in blocks.items():
            selected=signal.loc[date][signal.loc[date]>0].index
            if len(selected):
                v=E.reindex(columns=selected,fill_value=0).T @ target.loc[date].reindex(E.index,fill_value=0)
                assert v.max()<=1/len(selected)+1e-6
            else:
                assert target.loc[date].sum()<=1e-9
        weights[name]=target
    weights['Equal-Weight ETFs']=pd.DataFrame({d:pd.Series(1/len(E),index=E.index) for d,E in blocks.items()}).T.fillna(0.)
    pd.DataFrame([(d,c) for d,E in blocks.items() for c in E.index],columns=['formation','code']).to_csv(OUT/'oos_candidates.csv',index=False)
    return weights


def history_weights(name):
    if name in BASELINES or name in BENCH:
        source_name=BASELINES.get(name,BENCH.get(name))
        return pd.read_parquet(ARCHIVE/f'{source_name}_weights.parquet')
    return pd.read_parquet(FACTORIAL/f'{name}_weights.parquet')


def _portfolio_stats(nav,orders):
    ret=nav.pct_change(fill_method=None).iloc[1:]
    assert len(ret)==142 and ret.notna().all() and nav.index[0]==ANCHOR
    cumulative=nav.iloc[-1]/nav.iloc[0]-1
    cagr=(1+cumulative)**(252/len(ret))-1
    volatility=ret.std()*np.sqrt(252)
    return dict(Cumulative_Net_Return=cumulative,CAGR=cagr,Sharpe=ret.mean()/ret.std()*np.sqrt(252),
        Volatility=volatility,Maximum_Drawdown=(nav/nav.cummax()-1).min(),
        Two_Way_Turnover=((orders.Size*orders.Price)/orders.Timestamp.map(nav.shift(1))).sum(),
        Fees_CNY=orders.Fees.sum(),Orders=len(orders),Sessions=len(ret))


def replay(con,meta,close,open_,weights,config):
    old_nav=pd.read_csv(FACTORIAL/'daily_nav.csv',index_col=0,parse_dates=True)
    baseline=pd.read_csv(ARCHIVE/'net_nav.csv',index_col=0,parse_dates=True)
    baseline=baseline[list(BENCH.values())].rename(columns={v:k for k,v in BENCH.items()})
    compare=old_nav.join(baseline)
    settlements=pd.read_csv(ARCHIVE/'approved_nav_settlement_plan.csv',
                             parse_dates=['official_delist_date','formation_date','execution_date','nav_date','nav_ann_date','factor_date'])
    olddb=table(con,"SELECT ts_code FROM etf_meta").ts_code
    assert settlements.code.isin(olddb).all()
    # Old settlement inputs are replayed verbatim; compare against archived NAV before interpreting OOS.
    use_settlements(close,open_,settlements,history_weights('Equal-Weight ETFs').index,meta)
    result,net_nav,month_returns,orders_out,qual={}, {}, {}, [], {}
    vbt.settings.portfolio['call_seq']='auto'
    for name,oos_weights in weights.items():
        historic=history_weights(name)
        assert historic.index[-1]==ANCHOR
        w=pd.concat([historic,oos_weights]).fillna(0.)
        for code in w.columns[w.gt(1e-8).any()]:
            active=w.index[w[code]>1e-8]
            if code in meta.index and pd.notna(meta.loc[code,'delist_date']):
                assert (active[active>ANCHOR]<meta.loc[code,'delist_date']).all()
        # Retain active columns in their same sorted relative order. Vendor treatment
        # of cash sharing, order sequencing and daily valuation is reused unchanged.
        assess_cols=sorted(w.columns[w.abs().gt(0).any()])
        w=w.reindex(columns=assess_cols)
        cl=close.reindex(columns=assess_cols)
        op=open_.reindex(columns=assess_cols)
        pf=run_vbt_backtest(w,cl,op,fees=config['fees'],slippage=config['slippage'],init_cash=config['initial_cash'])
        quality=validate(pf,w,cl,config['fees'])
        nav=pf.value()
        old=nav.loc[:ANCHOR]/config['initial_cash']
        np.testing.assert_allclose(old,compare[name],rtol=1e-10,atol=1e-11,err_msg=name)
        oos_orders=pf.orders.records_readable.loc[lambda df:df.Timestamp.gt(ANCHOR)].copy()
        shares=pf.assets().loc[ANCHOR:]
        if isinstance(shares,pd.Series):
            shares=shares.to_frame()
        stale=[]
        for code in shares.columns:
            if not shares[code].gt(1e-5).any():
                continue
            last=cl[code].last_valid_index()
            if last is not None and last<END and shares.loc[shares.index>last,code].gt(1e-5).any():
                stale.append(dict(code=code,last_quote=str(last.date()),terminal_shares=float(shares[code].iloc[-1]),
                   delist_date=str(meta.at[code,'delist_date']) if code in meta.index else None,
                   stale_weight=float(shares[code].iloc[-1]*cl.at[last,code]/nav.iloc[-1])))
        desired=w.reindex(op.index).shift()
        relevant=op.loc[ANCHOR:].isna() & desired.loc[ANCHOR:].gt(1e-8)
        for day,code in zip(*np.where(relevant.to_numpy())):
            print('Missing desired execution',name,relevant.index[day].date(),relevant.columns[code],flush=True)
        missed=int(relevant.to_numpy().sum())
        result[name]=_portfolio_stats(nav.loc[ANCHOR:],oos_orders)
        net_nav[name]=nav.loc[ANCHOR:]/nav.loc[ANCHOR]
        month_returns[name]=nav.loc[ANCHOR:].resample('ME').last().pct_change(fill_method=None).iloc[1:]
        orders_out.append(oos_orders.assign(strategy=name))
        qual[name]={'archived_nav_max_abs_difference':float((old-compare[name]).abs().max()),
                    'stale_held_positions':stale,'missing_open_for_positive_target':missed,
                    'accounting_validated':quality['accounting_passed'],'fees_validated':quality['fees_passed'],
                    'next_open_execution_verified':quality['next_open_dates_passed']}
        print(name,round(result[name]['Cumulative_Net_Return']*100,4),'%', 'stale',stale, flush=True)
    perf=pd.DataFrame(result).T
    perf.index.name='Strategy'
    monthly=pd.DataFrame(month_returns)
    net=pd.DataFrame(net_nav)
    perf.to_csv(OUT/'performance.csv')
    monthly.to_csv(OUT/'monthly_returns.csv')
    net.to_csv(OUT/'daily_nav.csv')
    pd.concat(orders_out,ignore_index=True).to_csv(OUT/'oos_orders.csv',index=False)
    metric_cols=['Cumulative_Net_Return','CAGR','Sharpe','Volatility','Maximum_Drawdown']
    contrasts_=contrasts()
    perf8=perf.loc[list(CELLS),metric_cols]
    deltas=contrasts_[list(CELLS)] @ perf8
    deltas.insert(0,'Mean_Monthly_Net_Return',contrasts_[list(CELLS)] @ monthly[list(CELLS)].mean())
    # Orient ranking like the report (Diffusion minus Distance). Nothing changes
    # for quadrant and order; interaction signs retain the archived definitions.
    flip=deltas.index.to_series().eq('Ranking') | deltas.index.to_series().str.startswith('Ranking |')
    deltas.loc[flip]*=-1
    deltas.insert(0,'Kind',contrasts_.kind)
    deltas.to_csv(OUT/'effects.csv')
    paired=[]
    for factor in ('Quadrant','Ranking','Order'):
        names=[n for n in deltas.index if n.startswith(factor+' |')]
        for n in names:
            r=contrasts_.loc[n,list(CELLS)]*(-1 if factor=='Ranking' else 1)
            p=r.idxmax(); m=r.idxmin()
            paired.append(dict(Dimension=factor,Fixed_settings=n.split(' | ',1)[1],
                               Preferred=p,Alternative=m,**deltas.loc[n].drop('Kind').to_dict()))
    pd.DataFrame(paired).to_csv(OUT/'matched_pairs.csv',index=False)
    print(perf.sort_values('Cumulative_Net_Return',ascending=False).to_string(),flush=True)
    print(deltas.loc[['Quadrant','Ranking','Order']].to_string(),flush=True)
    return qual


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    con,config=init_db()
    sessions=pd.DatetimeIndex(table(con,"SELECT strptime(trade_date,'%Y%m%d') AS date FROM oos_open_days ORDER BY 1").date).as_unit('ns')
    assert (len(sessions),sessions[0],sessions[-1])==(142,pd.Timestamp('2026-04-01'),END)
    formations=pd.DatetimeIndex(pd.Series(sessions,index=sessions).groupby(sessions.to_period('M')).max().iloc[:-1].to_list())
    score_dates=formations.insert(0,ANCHOR)
    scores=build_signals(con,score_dates)
    print('March signal fingerprints and earlier warm-up windows match archive.',flush=True)
    meta,close,open_,amount=prices_and_meta(con)
    weights=build_weights(con,meta,close,amount,scores,formations)
    pd.concat([s.stack().rename(n) for n,s in scores.items()],axis=1).to_csv(OUT/'sector_selections.csv')
    for n,w in weights.items():
        w.rename_axis(index='formation',columns='ETF').to_parquet(OUT/f'weights_{n}.parquet')
    qual=replay(con,meta,close,open_,weights,config)
    notes=dict(valuation_anchor=str(ANCHOR.date()),last_session=str(END.date()),sessions=142,
               months=7,new_formation_dates=[str(d.date()) for d in formations],
               first_execution='2026-04-01; archived 2026-03-31 target',
               ongoing_portfolios='continuous historical replay and valuation rebased at 2026-03-31',
               fees_per_side=config['fees'],source_database_sha256=config['input_sha256'],
               october_end_signal='not executed; next session is November and excluded',
               use_all_earlier_announcements_before_dedup=True,quality=qual)
    (OUT/'validation.json').write_text(json.dumps(notes,indent=2,ensure_ascii=False)+'\n')

if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=REPO.parent/'Factor_Replication',
                        help='Authorized local Factor_Replication directory.')
    parser.add_argument('--factorial-archive', type=Path,
                        default=REPO/'results/factorial_repaired_2x2x2',
                        help='Local original factorial run, including archived target weights.')
    parser.add_argument('--inputs', required=True, type=Path,
                        help='Unpacked April–October input directory with SHA256SUMS.txt.')
    parser.add_argument('--output', required=True, type=Path,
                        help='New directory for generated results and input audit.')
    args = parser.parse_args()
    ARCHIVE_ROOT = args.archive.resolve()
    ARCHIVE = ARCHIVE_ROOT/'results/rrg_tushare_repaired_20261107'
    SIGNALS = ARCHIVE_ROOT/'results/rrg_report_settings_20261107'
    FACTORIAL = args.factorial_archive.resolve()
    DATA = args.inputs.resolve()
    OUT = args.output.resolve()
    if OUT.exists():
        parser.error('Choose a new --output directory.')
    main()
