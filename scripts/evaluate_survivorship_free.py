"""A) Survivorship-free point-in-time universe evaluation.

Reconstructs the tradable USDT spot pool as it existed on each day, from Binance
public monthly klines (data.binance.vision) for every USDT symbol including ones
later delisted. At each weekly rebalance the universe is the top-15 by trailing
30-day quote volume among symbols with a complete 30-day history; signals are the
trailing 7-day close return; execution is at the next day's close; fee 0.1%/side.

Run after scripts/download_sf_monthly.py has populated ../data/sf/series/.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import math
from pathlib import Path
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_real_data import _spearman, _stats  # reuse metric helpers

ROOT = Path(__file__).resolve().parent.parent
SF = ROOT.parent / 'data' / 'sf'
SERIES = SF / 'series'
START = date(2024, 1, 9)
END = date(2026, 11, 30)
FEE = 0.001
TOP_N = 15
LOOKBACK_VOL = 30
WINDOW = 7
DELIST_LOSS = 0.5   # 持仓币在持有期内退市/停牌下架时的保守折价损失（不再按最后收盘价无损变现）


def D(s):
    return date.fromisoformat(s)


def load_series():
    data = {}
    for p in sorted(SERIES.glob('*.json')):
        raw = json.loads(p.read_text(encoding='utf-8'))
        if not raw:
            continue
        dates = sorted(raw)
        data[p.stem] = dict(
            dates=dates,
            idx={d: i for i, d in enumerate(dates)},
            close=[raw[d][0] for d in dates],
            qvol=[raw[d][1] for d in dates],
        )
    return data


def build_pit(data):
    """Per symbol: day -> (qvol30, ret7) when the prior 30 days are complete."""
    pit = {}
    activity = {}
    for sym, s in data.items():
        dates, close, qvol = s['dates'], s['close'], s['qvol']
        m = {}
        for i in range(LOOKBACK_VOL - 1, len(dates)):
            if (D(dates[i]) - D(dates[i - LOOKBACK_VOL + 1])).days != LOOKBACK_VOL - 1:
                continue
            q30 = sum(qvol[i - LOOKBACK_VOL + 1:i + 1])
            m[dates[i]] = (q30, close[i] / close[i - WINDOW] - 1)
        pit[sym] = m
        activity[sym] = (dates[0], dates[-1])
    return pit, activity


def sim(daily_dates, data, weights_by_period, fee=FEE, delist_loss=DELIST_LOSS):
    """weights_by_period: list of (entry_day, exit_day, weights dict). Daily returns.

    持仓市值逐日随各币真实涨跌漂移（不再每天免费再平衡回静态权重）；调仓日按期末漂移权重与新目标权重的
    真实换手扣费；持有期内退市的币一次性计提 delist_loss 折价损失，残值转为现金。
    """
    rets, days_out = [], []
    delist_events = []
    nav = 1.0
    holdings = {}      # 币 -> 持仓市值（以初始净值为 1）
    last_price = {}    # 币 -> 最近一次有效收盘价（用于中间停牌复牌日一次性补记真实跳空收益）
    cash_val = 1.0
    for e, x, w in weights_by_period:
        if not (e in daily_dates and x in daily_dates):
            continue
        nav_before = nav
        w_old = {s: v / nav for s, v in holdings.items()} if nav > 0 else {}
        cost_frac = fee * sum(abs(w.get(s, 0.0) - w_old.get(s, 0.0)) for s in set(w) | set(w_old))
        nav_after_cost = nav * (1 - cost_frac)
        holdings = {s: nav_after_cost * wt for s, wt in w.items() if wt > 0}
        cash_val = nav_after_cost - sum(holdings.values())
        last_price = {}
        for sym in list(holdings):
            s = data.get(sym)
            if s and e.isoformat() in s['idx']:
                last_price[sym] = s['close'][s['idx'][e.isoformat()]]
            elif not s or e.isoformat() > s['dates'][-1]:
                # 入场日已退市：按退市折价结算为现金
                cash_val += holdings.pop(sym) * (1 - delist_loss)
                delist_events.append(dict(sym=sym, last_date=s['dates'][-1] if s else None,
                                          period_start=e.isoformat(), loss=delist_loss))
        d = e
        first = True
        while d < x:
            nxt = d + timedelta(days=1)
            nxt_s = nxt.isoformat()
            for sym in list(holdings):
                s = data.get(sym)
                if s and nxt_s in s['idx']:
                    px_nxt = s['close'][s['idx'][nxt_s]]
                    px_prev = last_price.get(sym)
                    if px_prev is None and d.isoformat() in s['idx']:
                        px_prev = s['close'][s['idx'][d.isoformat()]]
                    if px_prev and px_prev > 0:
                        holdings[sym] *= px_nxt / px_prev
                    last_price[sym] = px_nxt
                elif not s or nxt_s > s['dates'][-1]:
                    # 数据到此结束：视为退市，计提折价损失后变现为现金
                    cash_val += holdings.pop(sym) * (1 - delist_loss)
                    last_price.pop(sym, None)
                    delist_events.append(dict(sym=sym, last_date=s['dates'][-1] if s else None,
                                              period_start=e.isoformat(), loss=delist_loss))
                # 中间停牌：暂按最近有效价估值，保留 last_price 待复牌日一次性补记完整跳空收益
            prev_nav = nav_before if first else nav
            nav = sum(holdings.values()) + cash_val
            rets.append(nav / prev_nav - 1 if prev_nav > 0 else 0.0)
            days_out.append(d.isoformat())
            first = False
            d = nxt
    return rets, days_out, delist_events


def stats_by_year(rets, days):
    out = {}
    for y in ('2024', '2025', '2026'):
        r = [r for r, d in zip(rets, days) if d.startswith(y)]
        out[y] = _stats(r) if r else {}
    return out


def blocks(rets, days, block_days=180):
    out = []
    i = 0
    n = len(rets)
    while i + block_days <= n:
        eq = 1.0
        for r in rets[i:i + block_days]:
            eq *= 1 + r
        out.append(dict(start=days[i], end=days[i + block_days - 1], total=round(eq - 1, 4)))
        i += block_days
    return out


def tstat(xs):
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    sd = st.stdev(xs)
    return round(m / (sd / math.sqrt(len(xs))), 2) if sd else None


def main():
    data = load_series()
    if not data:
        raise SystemExit('no series; run scripts/download_sf_monthly.py first')
    pit, activity = build_pit(data)
    all_dates = set()
    for s in data.values():
        all_dates.update(s['dates'])
    all_dates = sorted(d for d in all_dates if date(2023, 12, 1) <= D(d) <= END)
    daily = [D(x) for x in all_dates]
    di = {d: i for i, d in enumerate(daily)}

    eligible_by_day = {}
    for sym, m in pit.items():
        for d in m:
            if START <= D(d) <= END:
                eligible_by_day.setdefault(d, []).append(sym)

    rebal = []
    d = START
    while d <= END:
        if d.isoformat() in eligible_by_day:
            rebal.append(d)
        d = d + timedelta(days=7)

    periods_1, periods_3, periods_mkt, periods_btc = [], [], [], []
    prev1 = prev3 = prevm = None
    ics, excess7 = [], []
    picked_counts, top15_counts = {}, {}
    delisted_ever = set()
    elig_sizes, top15_delisted_picked = [], []
    for r in rebal:
        e = r + timedelta(days=1)
        x = e + timedelta(days=7)
        if x > END or e not in di or x not in di:
            continue
        elig = eligible_by_day.get(r.isoformat(), [])
        elig_sizes.append(len(elig))
        U = sorted(elig, key=lambda s: (-pit[s][r.isoformat()][0], s))[:TOP_N]
        if len(U) < 5:
            continue
        sig = {s: pit[s][r.isoformat()][1] for s in U}
        for s in U:
            top15_counts[s] = top15_counts.get(s, 0) + 1
            if activity[s][1] < END.isoformat():
                delisted_ever.add(s)
        topsig = sorted(U, key=lambda s: (-sig[s], s))
        pick1 = topsig[0]
        picked_counts[pick1] = picked_counts.get(pick1, 0) + 1
        if activity[pick1][1] < END.isoformat():
            top15_delisted_picked.append(dict(day=r.isoformat(), sym=pick1, sig=round(sig[pick1], 4),
                                              last_date=activity[pick1][1]))
        w1 = {pick1: 1.0}
        w3 = {s: 1/3 for s in topsig[:3]}
        wm = {s: 1/len(elig) for s in elig}
        wb = {'BTCUSDT': 1.0}
        periods_1.append((e, x, w1)); periods_3.append((e, x, w3))
        periods_mkt.append((e, x, wm)); periods_btc.append((e, x, wb))
        # forward 7d from entry day close to exit day close（持有期退市按 DELIST_LOSS 折价纳入，防 KeyError 与幸存者偏差回流）
        fw = {}
        e_s, x_s = e.isoformat(), x.isoformat()
        for s in U:
            sd_ = data[s]
            if e_s in sd_['idx'] and x_s in sd_['idx']:
                fw[s] = sd_['close'][sd_['idx'][x_s]] / sd_['close'][sd_['idx'][e_s]] - 1
            elif e_s in sd_['idx']:
                # 持有期内停牌/退市：按最后可见价叠加退市折价（若是退市）计入实现收益
                idxs = [j for dd, j in sd_['idx'].items() if e_s <= dd <= x_s]
                last_px = sd_['close'][max(idxs)]
                entry_px = sd_['close'][sd_['idx'][e_s]]
                if entry_px > 0:
                    delisted = x_s > sd_['dates'][-1]
                    mult = (1.0 - DELIST_LOSS) if delisted else 1.0
                    fw[s] = (last_px / entry_px) * mult - 1.0
            elif x_s > sd_['dates'][-1]:
                fw[s] = -DELIST_LOSS
        if len(fw) >= 5 and pick1 in fw:
            common = [s for s in U if s in fw]
            ic = _spearman([sig[s] for s in common], [fw[s] for s in common])
            if ic is not None:
                ics.append(ic)
            excess7.append(fw[pick1] - sum(fw[s] for s in common) / len(common))

    r1, dd1, del1 = sim(daily, data, periods_1)
    r3, _, _ = sim(daily, data, periods_3)
    rm, _, _ = sim(daily, data, periods_mkt)
    rb, _, _ = sim(daily, data, periods_btc)

    result = dict(
        config=dict(start=START.isoformat(), end=END.isoformat(), top_n=TOP_N, lookback_vol_days=LOOKBACK_VOL,
                    signal='ret7d_closed', exec='next-day close, weekly rebalance', fee_per_side=FEE,
                    universe_rule='top15 by trailing 30d quote volume among USDT spot pairs with complete 30d history',
                    source='data.binance.vision monthly 1d klines (includes delisted pairs); months 2023-11..2026-11',
                    symbols_downloaded=len(data), symbols_active_2024_01=sum(1 for s in data if activity[s][0] <= '2024-01-31' and activity[s][1] >= '2024-01-01'),
                    symbols_delisted_before_end=sum(1 for s in data if activity[s][1] < END.isoformat()),
                    delist_loss=DELIST_LOSS),
        periods=len(periods_1),
        eligible=(dict(min=min(elig_sizes), max=max(elig_sizes), mean=round(sum(elig_sizes)/len(elig_sizes), 1))
                  if elig_sizes else {}),
        strategies=dict(
            top1=dict(all=_stats(r1), by_year=stats_by_year(r1, dd1), switches=None),
            top3=_stats(r3), top3_by_year=stats_by_year(r3, dd1),
            market=_stats(rm), market_by_year=stats_by_year(rm, dd1),
            btc=_stats(rb), btc_by_year=stats_by_year(rb, dd1),
        ),
        top1_switches=(1 if periods_1 else 0) + sum(1 for i in range(1, len(periods_1)) if periods_1[i][2] != periods_1[i-1][2]),
        blocks_180d=dict(top1=blocks(r1, dd1), market=blocks(rm, dd1)),
        rank_ic=(dict(mean=round(sum(ics)/len(ics), 5), t=tstat(ics),
                      positive_ratio=round(sum(1 for v in ics if v > 0)/len(ics), 3), n=len(ics))
                 if ics else dict(mean=None, t=None, positive_ratio=None, n=0)),
        top1_fwd7_excess=(dict(mean_pct=round(100*sum(excess7)/len(excess7), 3),
                               hit_rate=round(sum(1 for v in excess7 if v > 0)/len(excess7), 3),
                               t=tstat(excess7), n=len(excess7))
                          if excess7 else dict(mean_pct=None, hit_rate=None, t=None, n=0)),
        distinct_top1=len(picked_counts),
        top1_top10=[[s, n] for s, n in sorted(picked_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
        distinct_top15=len(top15_counts),
        top15_delisted_names=len(delisted_ever),
        top15_delisted_examples=sorted(delisted_ever)[:15],
        top1_delisted_picks=top15_delisted_picked,
        delist_events_in_sim=sorted({e['sym'] for e in del1}),
    )
    out = ROOT.parent / 'eval-sf.json'
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: result[k] for k in ('config', 'periods', 'eligible', 'strategies',
                                              'top1_switches', 'rank_ic', 'top1_fwd7_excess',
                                              'distinct_top1', 'distinct_top15', 'top15_delisted_names',
                                              'top1_top10', 'top1_delisted_picks', 'delist_events_in_sim')},
                     ensure_ascii=False, indent=1))
    print('\n180d blocks top1:', result['blocks_180d']['top1'])
    print('180d blocks mkt :', result['blocks_180d']['market'])


if __name__ == '__main__':
    main()
