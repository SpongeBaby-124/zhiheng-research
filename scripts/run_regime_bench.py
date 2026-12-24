"""多市场体制 60 天离线基准评测（0 LLM 成本，严格防过拟合）。

在 6 个不同市场体制窗口（涵盖牛市主升、结构分化、震荡阴跌、急跌熊市以及既有 round1/round2）上，
用同一 simworld 执行口径（0.1% 手续费、次日收盘成交、零未来函数）横向对比：
  1. ew_hold              全池等权买入持有
  2. top7_daily           原 7 日动量前 7 等权满仓基线
  3. quant_core_equal     新通用量化底座（风险调整动量+效率+广度现金风控+持仓缓冲+死区+等权）
  4. quant_core_inv_vol   同上，采用有界逆波动率配重
  5. quant_core_no_regime 消融：关闭广度现金风控（验证体制仓位控制的独立贡献）

用法:
  python scripts/run_regime_bench.py [--days 60] [--out runs/regime_bench.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zhiheng.simworld import build_world, load_closes, run_world
from zhiheng.contracts import Decision, Target
from zhiheng.strategy import QuantCoreStrategy

# 6 个互不重叠的跨体制 60 天窗口：含既有 round1/round2 与 4 个 2025-12 ~ 2026-11 严格样本外窗口
REGIMES = [
    dict(name='round1_bull_chop', start=20243, label='2025-06-04 (round1 偏多震荡)'),
    dict(name='round2_disp_bear', start=20376, label='2025-10-15 (round2 慢熊分化)'),
    dict(name='oos_chop_bear', start=20436, label='2025-12-14 (样本外 震荡阴跌，零重叠)'),
    dict(name='oos_dispersion', start=20538, label='2026-03-26 (样本外 结构分化)'),
    dict(name='oos_strong_bull', start=20658, label='2026-07-24 (样本外 强牛主升)'),
    dict(name='oos_crash_bear', start=20718, label='2026-09-22 (样本外 急跌熊市)'),
]


def make_ew_hold():
    done = {'built': False}

    async def planner(ctx):
        if done['built']:
            return Decision('wait', '等权买入持有：保持现仓不动')
        uni = list((ctx.get('mandate') or {}).get('universe') or [])
        if not uni:
            return Decision('wait', '无候选标的')
        # 向下取整避免 14 等分时 round(1/14, 6)*14 = 1.000006 > 1.0 被引擎拒收
        w = math.floor(1_000_000 / len(uni)) / 1_000_000
        done['built'] = True
        return Decision('publish', '等权建仓买入持有', target=[Target(s, w) for s in uni],
                        why_better='全池等权买入持有基线')

    return planner


def make_top7_daily():
    async def planner(ctx):
        latest = {}
        for e in ctx.get('evidence') or []:
            if e.get('metric') != 'ret7d_closed':
                continue
            try:
                v = float(e['value'])
            except Exception:
                continue
            s = e['subject']
            key = (int(e.get('available') or 0), str(e.get('id') or ''))
            if s not in latest or key > (latest[s][0], latest[s][1]):
                latest[s] = (key[0], key[1], v)
        ranked = [s for s, _ in sorted(((s, rec[2]) for s, rec in latest.items()), key=lambda kv: (-kv[1], kv[0]))][:7]
        if not ranked:
            return Decision('wait', '无候选')
        # 向下取整防 3/6 等除不尽币数总权超 1.0 被引擎拒收
        w = math.floor(1_000_000 / len(ranked)) / 1_000_000
        return Decision('publish', 'top7 满仓等权', target=[Target(s, w) for s in ranked],
                        why_better='7日动量前7等权满仓基线')

    return planner


def max_drawdown_pct(daily):
    peak, mdd = 0.0, 0.0
    for r in daily:
        eq = float(r['equity'])
        peak = max(peak, eq)
        if peak > 0:
            mdd = min(mdd, eq / peak - 1.0)
    return round(mdd * 100, 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=60)
    ap.add_argument('--out', default='runs/regime_bench.json')
    a = ap.parse_args()

    uni0 = list(json.loads((ROOT / 'configs/binance-spot-7d.json').read_text(encoding='utf-8'))['universe'])
    closes_raw = load_closes(uni0)
    world, _, closes, uni = build_world({s: dict(v) for s, v in closes_raw.items()}, list(uni0), scenario={})

    arms_factory = [
        ('ew_hold', make_ew_hold),
        ('top7_daily', make_top7_daily),
        ('quant_core_equal', lambda: QuantCoreStrategy(weight_method='equal', use_regime_sizing=True, use_no_trade_zone=True)),
        ('quant_core_inv_vol', lambda: QuantCoreStrategy(weight_method='inv_vol', use_regime_sizing=True, use_no_trade_zone=True)),
        ('quant_core_no_regime', lambda: QuantCoreStrategy(weight_method='equal', use_regime_sizing=False, use_no_trade_zone=True)),
    ]

    results = {}
    for reg in REGIMES:
        rname, start = reg['name'], reg['start']
        results[rname] = dict(label=reg['label'], start_day=start, arms={})
        print(f"\n=== {rname}: {reg['label']} ===", flush=True)
        for aname, factory in arms_factory:
            out = asyncio.run(run_world(closes, start, a.days, scenario={}, world=world,
                                        planner=factory(), timeout=60, log_dir=None, worker=None))
            summ = out['summary']
            mdd = max_drawdown_pct(out['daily'])
            calmar = round(summ['total_pct'] / abs(mdd), 2) if mdd < -1e-6 else None
            avg_cash = round(st.mean(100.0 * r['cash'] / r['equity'] for r in out['daily'] if r['equity'] > 0), 1)
            rec = dict(total_pct=summ['total_pct'], sharpe=summ['sharpe'], mdd_pct=mdd,
                       calmar=calmar, fills=summ['fills'], avg_cash_pct=avg_cash)
            results[rname]['arms'][aname] = rec
            print(f"  {aname:22s} | ret={rec['total_pct']:+6.2f}% | sharpe={str(rec['sharpe']):>5s} | "
                  f"mdd={rec['mdd_pct']:+6.2f}% | calmar={str(rec['calmar']):>5s} | "
                  f"fills={rec['fills']:3d} | cash={rec['avg_cash_pct']:4.1f}%", flush=True)

    # 跨 6 个体制窗口汇总（均等加权，检验全市场泛化能力）
    summary = {}
    print('\n=== CROSS-REGIME SUMMARY (6 x 60d windows) ===', flush=True)
    for aname, _ in arms_factory:
        rets = [results[r['name']]['arms'][aname]['total_pct'] for r in REGIMES]
        sharpes = [results[r['name']]['arms'][aname]['sharpe'] for r in REGIMES
                   if results[r['name']]['arms'][aname]['sharpe'] is not None]
        mdds = [results[r['name']]['arms'][aname]['mdd_pct'] for r in REGIMES]
        fills = [results[r['name']]['arms'][aname]['fills'] for r in REGIMES]
        # 6 个窗口连续复利净值
        comp = 1.0
        for x in rets:
            comp *= (1.0 + x / 100.0)
        srec = dict(
            mean_ret_pct=round(st.mean(rets), 2),
            compound_6win_pct=round((comp - 1.0) * 100, 2),
            mean_sharpe=round(st.mean(sharpes), 2) if sharpes else None,
            mean_mdd_pct=round(st.mean(mdds), 2),
            worst_mdd_pct=min(mdds),
            pos_windows=f"{sum(1 for x in rets if x > 0)}/{len(rets)}",
            mean_fills=round(st.mean(fills), 1),
        )
        summary[aname] = srec
        print(f"  {aname:22s} | mean={srec['mean_ret_pct']:+6.2f}% | comp={srec['compound_6win_pct']:+7.2f}% | "
              f"sharpe={str(srec['mean_sharpe']):>5s} | avgMDD={srec['mean_mdd_pct']:+6.2f}% | "
              f"worstMDD={srec['worst_mdd_pct']:+6.2f}% | win={srec['pos_windows']} | fills={srec['mean_fills']:5.1f}",
              flush=True)

    out_path = ROOT / a.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(dict(days=a.days, regimes=results, summary=summary),
                                   ensure_ascii=False, indent=1), encoding='utf-8')
    print('\nwrote', out_path)


if __name__ == '__main__':
    main()
