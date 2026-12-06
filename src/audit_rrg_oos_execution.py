"""Validate all next-open OOS trades against the source quote and adjustment data."""
import argparse
from pathlib import Path
import pandas as pd
import numpy as np
import json

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--archive', required=True, type=Path)
parser.add_argument('--factorial-archive', required=True, type=Path)
parser.add_argument('--inputs', required=True, type=Path)
parser.add_argument('--output', required=True, type=Path)
args = parser.parse_args()
base = args.archive/'results/rrg_tushare_repaired_20261107'
fac = args.factorial_archive
out = args.output
quotes = pd.read_parquet(args.inputs/'etf_daily_quotes.parquet')
factor = pd.read_parquet(args.inputs/'etf_adjustment_factors.parquet')
quotes=quotes.merge(factor,on=['ts_code','trade_date'],validate='one_to_one')
quotes=quotes.loc[quotes.open.gt(0)&quotes.adj_factor.gt(0)]
valid=set(zip(pd.to_datetime(quotes.trade_date),quotes.ts_code))
date=pd.read_csv(out/'daily_nav.csv',index_col=0,parse_dates=True).index
records=pd.read_csv(out/'oos_orders.csv',parse_dates=['Timestamp'])
old_files={'F01':'Report_base','F08':'Pure_RRG_Q1','Sector Momentum':'Industry_momentum_220_6','Equal-Weight ETFs':'ETF_equal_weight'}
def share_change(frame):
    return frame.Size.where(frame.Side.eq('Buy'),-frame.Size).groupby(frame.Column).sum()

count=0
for strategy, orders in records.groupby('strategy'):
    hist=pd.read_csv((base if strategy in old_files else fac)/f'{old_files.get(strategy,strategy)}_orders.csv',parse_dates=['Timestamp'])
    positions=share_change(hist)
    file=base/f'{old_files[strategy]}_weights.parquet' if strategy in old_files else fac/f'{strategy}_weights.parquet'
    targets=pd.concat([pd.read_parquet(file).loc[[date[0]]],pd.read_parquet(out/f'weights_{strategy}.parquet')]).fillna(0.)
    for formation,target in targets.iterrows():
        execution=date[date.get_loc(formation)+1]
        should_have_quotes=set(target[target>1e-8].index)|set(positions[positions>1e-5].index)
        missing=[code for code in should_have_quotes if (execution,code) not in valid]
        assert not missing,(strategy,str(execution),missing)
        day=orders.loc[orders.Timestamp.eq(execution)]
        expected=day.merge(quotes[['ts_code','trade_date','open','adj_factor']],left_on=['Column',day.Timestamp.dt.strftime('%Y%m%d')],right_on=['ts_code','trade_date'],how='left',validate='many_to_one')
        np.testing.assert_allclose(expected.Price,expected.open*expected.adj_factor,rtol=1e-12)
        positions=positions.add(share_change(day),fill_value=0.)
        count+=1
assert count==70
path=out/'validation.json'
q=json.loads(path.read_text())
q['independent_execution_price_audit']={'portfolio_rebalances':count,'missing_open_prices_for_preexisting_or_target_positions':0,
 'execution_prices_matched_raw_open_times_same_day_adjustment':True}
path.write_text(json.dumps(q,indent=2,ensure_ascii=False)+'\n')
print('Independently verified open prices for all 70 fund/strategy rebalances, including exits.')
