"""zhiheng 真实数据评估（M2/M3 与决策质量回测）。

输入：--eval-dir 下的 Binance 日线 K 线文件（默认 $CHUMEN_DATA/eval 或 ../data/eval）。
包含：
1. 逐日独立回放引擎并校验排名；
2. 60 天连续指令流验证取代链、复查周期、幂等性与快照回放；
3. 鲁棒性场景（缺数据、多源冲突、更正、未来更正隔离、新标入池）；
4. 决策质量回测（7 日动量 Top-1 日频/周频、等权基线、BTC 持有、Rank IC 与前瞻超额收益）。

本脚本仅用于离线评测，不参与实盘交易。
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import statistics as st
import time

from zhiheng.context import compare
from zhiheng.contracts import Fact
from zhiheng.engine import ResearchEngine
from zhiheng.ledger import Ledger
from zhiheng.planner import PolicyPlanner

DAY_MS = 86_400_000
TICK_H = 3_600_000


# ---------------- data ----------------
def load_closed(eval_dir, now_ms=None):
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    boundary = (now_ms // DAY_MS) * DAY_MS
    data = {}
    for path in sorted(Path(eval_dir).glob('klines-*.json')):
        payload = json.loads(path.read_text(encoding='utf-8'))
        sym = payload['symbol']
        series = {}
        for row in payload['rows']:
            close_t = int(row[6])
            if close_t >= boundary:  # 丢弃盘中未收盘 K 线
                continue
            try:
                close_d = Decimal(str(row[4]))
            except InvalidOperation:
                continue
            if not close_d.is_finite() or close_d <= 0:
                continue
            day = datetime.fromtimestamp(int(row[0]) / 1000, timezone.utc).strftime('%Y-%m-%d')
            series[day] = dict(close=close_d, close_time=close_t)
        data[sym] = series
    return data


def _shift_day(day: str, delta_days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=delta_days)).isoformat()


def dates_upto(series, day):
    return sorted(d for d in series if d <= day)


def trailing_return(series, day, window=7):
    """按精确日历天数回溯 window 天计算收益率，杜绝跨停牌缺口错算。"""
    if day not in series:
        return None
    prev_day = _shift_day(day, -window)
    if prev_day not in series:
        return None
    c0 = series[prev_day]['close']
    c1 = series[day]['close']
    if c0 <= 0 or c1 <= 0:
        return None
    return c1 / c0 - 1


def available_tick(series, day):
    return (series[day]['close_time'] + 1) // TICK_H


def rank_values(values):
    ranked = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    best = ranked[0][1]
    ties = sorted(k for k, v in ranked if v == best)
    return ranked, ties


# ---------------- 1. per-day correctness ----------------
async def _one_day(values, tick, universe, metric, sources, day):
    log = Ledger()

    async def noop(ticket, report):
        return None

    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    try:
        engine.open(universe=universe, metric=metric, sources=sources, tick=tick)
        for sym, val in values.items():
            engine.ingest(Fact(id=f'ret7d:{sym}:{day}', subject=sym, metric=metric, value=format(val, 'f'),
                               source=sources[0], ref='eval', available=tick, expires=tick + 72))
        state = await engine.run(rounds=32)
    finally:
        log.close()
    return state['plans'][-1] if state['plans'] else None


def replay_every_day(data, metric, sources, window=7):
    all_dates = sorted({d for s in data.values() for d in s})
    if not all_dates:
        return dict(days_checked=0, mismatches=0, skipped=0, first=None, last=None, details=[])
    checked = mismatches = skipped = 0
    details = []
    for day in all_dates:
        values, universes = {}, set()
        for sym, series in data.items():
            if day in series:
                r = trailing_return(series, day, window)
                if r is not None:
                    values[sym] = r
                    universes.add(sym)
        if len(values) < 2:
            skipped += 1
            continue
        ranked, _ties = rank_values(values)
        tick = max(available_tick(series, day) for sym, series in data.items() if day in series and sym in values)
        plan = asyncio.run(_one_day(values, tick, sorted(universes), metric, sources, day))
        expected = [dict(subject=s, value=format(v, 'f')) for s, v in ranked]
        got = [dict(subject=r['subject'], value=r['value']) for r in plan['ranked']] if plan else []
        ok = (bool(plan) and plan['status'] == 'model_optimal' and plan['selected'] == ranked[0][0]
              and got == expected and not plan.get('gaps'))
        checked += 1
        if not ok:
            mismatches += 1
            if len(details) < 10:
                details.append(dict(day=day, expected=expected[:3], got=got[:3],
                                    selected=(plan or {}).get('selected'), status=(plan or {}).get('status')))
    return dict(days_checked=checked, mismatches=mismatches, skipped=skipped,
                first=all_dates[0], last=all_dates[-1], details=details)


# ---------------- 2. 60-day continuous mandate ----------------
async def _continuous_run_async(data, metric, sources, days=60, window=7):
    all_dates = sorted({d for s in data.values() for d in s})
    eval_days = [d for d in all_dates if sum(1 for s in data.values()
                                             if d in s and trailing_return(s, d, window) is not None) >= 2]
    window_days = eval_days[-days:]
    if not window_days:
        return dict(days=0, universe=0, checked=0, mismatches=0, plans_total=0, jobs={},
                    replay_old_snapshot_ok=False, first_day=None, last_day=None, facts_total=0)
    first = window_days[0]
    # 资产池严格按窗口首日可观测标的确定（零未来上币前视）
    universe = sorted({s for s in data if trailing_return(data[s], first, window) is not None})
    log = Ledger()

    async def noop(ticket, report):
        return None

    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    try:
        tick0 = max(available_tick(data[s], first) for s in universe)
        engine.open(universe=universe, metric=metric, sources=sources, tick=tick0)
        live = {}  # sym -> (id, value)
        facts_by_sym = {}
        checked = mismatches = 0
        first_rev = None
        first_plan = None
        for day in window_days:
            values = {s: trailing_return(data[s], day, window) for s in universe}
            values = {s: v for s, v in values.items() if v is not None}
            if not values:
                continue
            tick = max(available_tick(data[s], day) for s in values)
            if tick > log.view()['tick']:
                engine.advance(tick)
            for sym, val in sorted(values.items()):
                fid = f'ret7d:{sym}:{day}'
                prev = live.get(sym)
                fact = Fact(id=fid, subject=sym, metric=metric, value=format(val, 'f'), source=sources[0],
                            ref='eval', available=tick, expires=tick + 72,
                            replaces=(prev[0] if prev and prev[0] != fid else None))
                engine.ingest(fact)
                live[sym] = (fid, val)
                facts_by_sym[sym] = fact
            state = await engine.run(rounds=32)
            plans = state['plans']
            if not plans:
                mismatches += 1
                checked += 1
                continue
            plan = plans[-1]
            if first_rev is None:
                first_rev, first_plan = plan['snapshot'], dict(plan)
            # 独立校验预期（所有标的齐全时选优，缺失时应为 undetermined）
            if len(values) == len(universe):
                ranked, ties = rank_values(values)
                prior = plans[-2]['selected'] if len(plans) > 1 else None
                want_selected = prior if prior in ties else ties[0]
                ok = (plan['status'] == 'model_optimal' and plan['selected'] == want_selected
                      and [r['subject'] for r in plan['ranked']] == [s for s, _ in ranked])
            else:
                ok = plan['status'] == 'undetermined' and plan['selected'] is None
            checked += 1
            if not ok:
                mismatches += 1
            # 幂等性校验：同一事件循环内重复投递相同事实不得新增计划
            sym0 = next(iter(values))
            again = engine.ingest(facts_by_sym[sym0])
            assert again is False
            await engine.run(rounds=2)
            assert len(log.view()['plans']) == len(plans), 'duplicate delivery changed plan count'
        replay_ok = False
        if first_rev is not None and first_plan is not None:
            replayed = compare(log.view(first_rev))
            replay_ok = (replayed['selected'] == first_plan['selected']
                         and replayed['status'] == first_plan['status'])
        states = {k: j['state'] for k, j in log.view()['jobs'].items()}
        return dict(days=len(window_days), universe=len(universe), checked=checked, mismatches=mismatches,
                    plans_total=len(log.view()['plans']), jobs=states, replay_old_snapshot_ok=replay_ok,
                    first_day=window_days[0], last_day=window_days[-1],
                    facts_total=len(log.view()['facts']))
    finally:
        log.close()


def continuous_run(data, metric, sources, days=60, window=7):
    return asyncio.run(_continuous_run_async(data, metric, sources, days=days, window=window))


# ---------------- 3. robustness scenarios ----------------
async def _run_scenario_async(universe, metric, sources, facts, tick):
    log = Ledger()

    async def noop(ticket, report):
        return None

    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    engine.open(universe=universe, metric=metric, sources=sources, tick=tick)
    rev_before = log.view()['rev']
    for f in facts:
        engine.ingest(f)
    state = await engine.run(rounds=32)
    return log, engine, state, rev_before


async def _scenarios_async(data, metric, sources, window=7):
    all_dates = sorted({d for s in data.values() for d in s})
    recent = [d for d in all_dates if sum(1 for s in data.values()
                                          if d in s and trailing_return(s, d, window) is not None) >= 5][-30:]
    if not recent:
        return []
    day = recent[min(10, len(recent) - 1)]
    universe = sorted(s for s in data if trailing_return(data[s], day, window) is not None)
    values = {s: trailing_return(data[s], day, window) for s in universe}
    tick = max(available_tick(data[s], day) for s in universe)
    base = [Fact(id=f'ret7d:{s}:{day}', subject=s, metric=metric, value=format(v, 'f'),
                 source=sources[0], ref='eval', available=tick, expires=tick + 72)
            for s, v in values.items()]
    out = []

    async def noop(ticket, report):
        return None

    # 1) 缺数场景
    miss_sym = universe[0]
    log, _eng, state, _ = await _run_scenario_async(universe, metric, sources,
                                                    [f for f in base if f.subject != miss_sym], tick)
    try:
        plan = state['plans'][-1] if state['plans'] else None
        ok = (bool(plan) and plan['status'] == 'undetermined' and miss_sym in plan.get('gaps', {})
              and plan.get('selected') is None and all(r['subject'] != miss_sym for r in plan.get('ranked', [])))
        out.append(dict(name='missing_fact_is_gap', passed=ok, detail=(plan or {}).get('gaps')))
    finally:
        log.close()

    # 2) 多源冲突场景
    conflict_sym = universe[0]
    extra = Fact(id=f'ret7d:{conflict_sym}:{day}:alt', subject=conflict_sym, metric=metric,
                 value=format(values[conflict_sym] + Decimal('0.02'), 'f'), source='second-source',
                 ref='eval:alt', available=tick, expires=tick + 72)
    log, _eng, state, _ = await _run_scenario_async(universe, metric, sources + ['second-source'],
                                                    base + [extra], tick)
    try:
        plan = state['plans'][-1] if state['plans'] else None
        ok = bool(plan) and plan['status'] == 'undetermined' and plan['gaps'].get(conflict_sym) == 'conflict'
        out.append(dict(name='conflicting_sources_flagged', passed=ok, detail=(plan or {}).get('gaps')))
    finally:
        log.close()

    # 3) 更正 + 旧快照回放 + 幂等去重（全程复用单一事件循环）
    sym = universe[0]
    new_value = max(values.values()) + Decimal('0.05')
    log = Ledger()
    try:
        engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
        engine.open(universe=universe, metric=metric, sources=sources, tick=tick)
        for f in base:
            engine.ingest(f)
        first = await engine.run(rounds=32)
        old_rev = first['plans'][-1]['snapshot']
        old_selected = first['plans'][-1]['selected']
        next_tick = tick + 24
        corr = Fact(id=f'ret7d:{sym}:{day}:corr', subject=sym, metric=metric, value=format(new_value, 'f'),
                    source=sources[0], ref='eval:corr', available=next_tick, expires=next_tick + 72,
                    replaces=next(f.id for f in base if f.subject == sym))
        engine.ingest(corr)
        before = compare(log.view())
        not_polluted = before['selected'] == old_selected
        engine.advance(next_tick)
        second = await engine.run(rounds=32)
        new_plan = second['plans'][-1]
        replay_old = compare(log.view(old_rev))
        dup_ingest = engine.ingest(corr)
        plans_before = len(second['plans'])
        await engine.run(rounds=2)
        ok = (not_polluted and new_plan['selected'] == sym and replay_old['selected'] == old_selected
              and dup_ingest is False and len(log.view()['plans']) == plans_before)
        out.append(dict(name='correction_replay_idempotent', passed=ok,
                        detail=dict(old=old_selected, new=new_plan['selected'], dup=dup_ingest,
                                    not_polluted=not_polluted)))
    finally:
        log.close()

    # 4) 新标入池与旧快照隔离
    early_day = recent[0]
    early_universe = sorted(s for s in data if trailing_return(data[s], early_day, window) is not None)
    ev = {s: trailing_return(data[s], early_day, window) for s in early_universe}
    etick = max(available_tick(data[s], early_day) for s in early_universe)
    log = Ledger()
    try:
        engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
        engine.open(universe=early_universe, metric=metric, sources=sources, tick=etick)
        for s, v in ev.items():
            engine.ingest(Fact(id=f'ret7d:{s}:{early_day}', subject=s, metric=metric, value=format(v, 'f'),
                               source=sources[0], ref='eval', available=etick, expires=etick + 72))
        st1 = await engine.run(rounds=32)
        old_rev2 = st1['plans'][-1]['snapshot']
        old_plan = st1['plans'][-1]
        new_sym = 'NEWUSDT'
        admitted = engine.admit([new_sym])
        gap_after = compare(log.view())
        engine.ingest(Fact(id=f'ret7d:{new_sym}:{early_day}', subject=new_sym, metric=metric,
                           value=format(max(ev.values()) + Decimal('0.5'), 'f'), source=sources[0],
                           ref='eval', available=etick, expires=etick + 72))
        st2 = await engine.run(rounds=32)
        new_plan2 = st2['plans'][-1]
        old_again = compare(log.view(old_rev2))
        ok = (admitted and gap_after['status'] == 'undetermined' and new_plan2['selected'] == new_sym
              and len(new_plan2['ranked']) == len(ev) + 1
              and len(old_plan['ranked']) == len(ev) and old_again['selected'] == old_plan['selected'])
        out.append(dict(name='new_challenger_admission', passed=ok,
                        detail=dict(admitted=admitted, selected=new_plan2['selected'],
                                    old_coverage=len(old_plan['ranked']))))
    finally:
        log.close()
    return out


def scenarios(data, metric, sources, window=7):
    return asyncio.run(_scenarios_async(data, metric, sources, window=window))


# ---------------- 4. decision-quality backtest ----------------
def _spearman(xs, ys):
    if len(xs) < 2:
        return 0.0

    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        out = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                out[order[k]] = avg
            i = j + 1
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else 0.0


def _stats(returns, freq=365):
    if not returns:
        return {}
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq = max(0.0, eq * (1 + r))
        peak = max(peak, eq)
        if peak > 0:
            max_dd = min(max_dd, eq / peak - 1)
    mean = sum(returns) / len(returns)
    sd = st.stdev(returns) if len(returns) > 1 else 0.0
    years = len(returns) / freq
    total = eq - 1.0
    if years <= 0:
        cagr = None
    elif eq <= 0.0:
        cagr = -1.0
    else:
        cagr = round(eq ** (1.0 / years) - 1.0, 4)
    return dict(days=len(returns), total=round(total, 4), cagr=cagr,
                vol=round(sd * math.sqrt(freq), 4),
                sharpe=round(mean / sd * math.sqrt(freq), 2) if sd else None,
                max_drawdown=round(max_dd, 4),
                win_rate=round(sum(1 for r in returns if r > 0) / len(returns), 3))


def tstat_hac(xs, max_lag):
    """Newey-West(Bartlett 核) 的 t 值：重叠 7 日窗口的样本自相关很强，朴素 t 会被放大约 sqrt(7) 倍。"""
    n = len(xs)
    if n < 3:
        return None
    m = sum(xs) / n
    dev = [x - m for x in xs]
    var = sum(d * d for d in dev) / n
    for lag in range(1, min(max_lag, n - 1) + 1):
        w = 1 - lag / (max_lag + 1)
        var += 2 * w * sum(dev[i] * dev[i - lag] for i in range(lag, n)) / n
    if var <= 0:
        return None
    return round(m / math.sqrt(var / n), 2)


def backtest(data, window=7, fee=0.001, delist_loss=0.5):
    """保守回测：第 d 日收盘计算的信号，在次日（d+1）收盘执行。"""
    closes = {s: {d: float(v['close']) for d, v in series.items()} for s, series in data.items()}
    last_date = {s: (max(cs) if cs else None) for s, cs in closes.items()}
    all_dates = sorted({d for cs in closes.values() for d in cs})

    def back(sym, d, k=window):
        cs = closes.get(sym)
        if not cs or d not in cs:
            return None
        prev_d = _shift_day(d, -k)
        if prev_d not in cs or cs[prev_d] <= 0:
            return None
        return cs[d] / cs[prev_d] - 1.0

    def fwd(sym, d, k=1):
        cs = closes.get(sym)
        if not cs or d not in cs or cs[d] <= 0:
            return None
        nxt_d = _shift_day(d, k)
        if nxt_d not in cs:
            return None
        return cs[nxt_d] / cs[d] - 1.0

    def is_delisted_by(sym, target_d):
        ld = last_date.get(sym)
        return ld is None or ld < target_d

    signal_days = [d for d in all_dates
                   if sum(1 for s in closes if back(s, d, window) is not None) >= 5]
    if len(signal_days) < 2:
        empty_stat = dict(mean=None, t=None, t_naive=None, t_nonoverlap=None, positive_ratio=None, n=0)
        empty_ex = dict(mean_pct=None, hit_rate=None, t=None, t_naive=None, t_nonoverlap=None, n=0)
        return dict(fee=fee, window=window, exec_lag_days=1,
                    period=dict(first=None, last=None, days=0),
                    top1_daily={}, top1_daily_switches=0,
                    top1_weekly={}, top1_weekly_switches=0,
                    equal_weight={}, btc_hold={},
                    rank_ic=empty_stat, top1_forward7_excess=empty_ex)

    trade_days = signal_days[1:]
    sig_for = {signal_days[i + 1]: signal_days[i] for i in range(len(signal_days) - 1)}

    def ordered_picks(d, exec_day):
        c = {}
        for s in closes:
            if exec_day not in closes[s]:
                continue
            b = back(s, d)
            if b is not None:
                c[s] = b
        return sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))

    def _step_single_asset(holding, last_px, e, nxt_d):
        """推进单标持仓一天（e -> nxt_d），支持停牌跳空补记与退市折价。"""
        if holding is None:
            return 0.0, None, None
        cs = closes[holding]
        if nxt_d in cs and last_px and last_px > 0:
            px_next = cs[nxt_d]
            return px_next / last_px - 1.0, holding, px_next
        if is_delisted_by(holding, nxt_d):
            return -delist_loss, None, None
        # 临时停牌：当日记 0，保留 last_px 待复牌日一次性结算真实跳空
        return 0.0, holding, last_px

    # 1) 日频 top-1（单标缺数/退市不截断全局回测）
    rets_daily, switches_daily = [], 0
    holding = None
    last_px = None
    for e in trade_days:
        nxt_d = _shift_day(e, 1)
        if nxt_d > all_dates[-1]:
            break
        picks = ordered_picks(sig_for[e], e)
        desired = picks[0][0] if picks else None
        # 仅当当前持仓在 e 日可卖出（或当前空仓）时才能换仓
        can_exit = (holding is None) or (e in closes[holding])
        cost = 0.0
        if desired != holding and can_exit:
            if holding is not None:
                cost += fee
            if desired is not None:
                cost += fee
            switches_daily += 1
            holding = desired
            last_px = closes[holding][e] if holding is not None else None
        elif holding is not None and e in closes[holding]:
            last_px = closes[holding][e]
        r, holding, last_px = _step_single_asset(holding, last_px, e, nxt_d)
        rets_daily.append(r - cost)

    # 2) 周频 top-1 再平衡
    rets_weekly, switches_weekly = [], 0
    rebal_set = set(trade_days[::7])
    holding = None
    last_px = None
    for e in trade_days:
        nxt_d = _shift_day(e, 1)
        if nxt_d > all_dates[-1]:
            break
        cost = 0.0
        if e in rebal_set:
            picks = ordered_picks(sig_for[e], e)
            desired = picks[0][0] if picks else None
            can_exit = (holding is None) or (e in closes[holding])
            if desired != holding and can_exit:
                if holding is not None:
                    cost += fee
                if desired is not None:
                    cost += fee
                switches_weekly += 1
                holding = desired
                last_px = closes[holding][e] if holding is not None else None
        if holding is not None and e in closes[holding]:
            last_px = closes[holding][e]
        r, holding, last_px = _step_single_asset(holding, last_px, e, nxt_d)
        rets_weekly.append(r - cost)

    # 3) 等权基线与 BTC 持有（去除 e+1 前视：仅按 e 日可交易标的建仓）
    rets_eq, rets_btc = [], []
    held_eq: dict[str, float] = {}
    eq_last_px: dict[str, float] = {}
    for ti, e in enumerate(trade_days):
        nxt_d = _shift_day(e, 1)
        if nxt_d > all_dates[-1]:
            break
        avail = sorted(s for s in closes if e in closes[s])
        cost = 0.0
        if avail and (ti % 7 == 0 or not held_eq):
            # 停牌中无法交易的旧持仓锁定权重，剩余权重等权分配给可交易标的
            frozen = {s: w for s, w in held_eq.items() if s not in closes or e not in closes[s]}
            free_w = max(0.0, 1.0 - sum(frozen.values()))
            w_new = dict(frozen)
            if free_w > 0:
                per = free_w / len(avail)
                for s in avail:
                    w_new[s] = w_new.get(s, 0.0) + per
            cost = fee * sum(abs(w_new.get(s, 0.0) - held_eq.get(s, 0.0)) for s in set(w_new) | set(held_eq))
            held_eq = {s: w for s, w in w_new.items() if w > 0}
            for s in avail:
                if s in held_eq:
                    eq_last_px[s] = closes[s][e]
        if held_eq:
            gross = 0.0
            grown: dict[str, float] = {}
            for s, w in list(held_eq.items()):
                if e in closes[s]:
                    eq_last_px[s] = closes[s][e]
                if nxt_d in closes[s] and eq_last_px.get(s, 0.0) > 0:
                    r_s = closes[s][nxt_d] / eq_last_px[s] - 1.0
                    eq_last_px[s] = closes[s][nxt_d]
                    gross += w * r_s
                    grown[s] = w * max(0.0, 1.0 + r_s)
                elif is_delisted_by(s, nxt_d):
                    gross += w * (-delist_loss)
                    # 退市清仓转现金，不再留在组合中
                    eq_last_px.pop(s, None)
                else:
                    # 停牌：维持当前名义权重等待复牌
                    grown[s] = w
            tot = sum(grown.values())
            held_eq = {s: v / tot for s, v in grown.items()} if tot > 0 else {}
            rets_eq.append(gross - cost)
        rb = fwd('BTCUSDT', e, 1) if 'BTCUSDT' in closes else None
        if rb is not None:
            rets_btc.append(rb)

    # 4) Rank IC 与 top-1 前瞻 7 日超额（先按纯信号排序，再观测 7 日收益；退市按 -delist_loss 计入，零前视筛选）
    ics, excess7 = [], []
    for e in trade_days:
        d = sig_for[e]
        nxt7 = _shift_day(e, 7)
        if nxt7 > all_dates[-1]:
            break
        cands = ordered_picks(d, e)
        if len(cands) < 5:
            continue
        fw_map = {}
        for s, _b in cands:
            f7 = fwd(s, e, 7)
            if f7 is not None:
                fw_map[s] = f7
            elif is_delisted_by(s, nxt7):
                fw_map[s] = -delist_loss
        rows = [(s, b, fw_map[s]) for s, b in cands if s in fw_map]
        if len(rows) >= 5:
            ics.append(_spearman([x[1] for x in rows], [x[2] for x in rows]))
            top_sym = cands[0][0]
            if top_sym in fw_map:
                excess7.append(fw_map[top_sym] - sum(x[2] for x in rows) / len(rows))

    def tstat(xs):
        if len(xs) < 2:
            return None
        m = sum(xs) / len(xs)
        sd = st.stdev(xs)
        return round(m / (sd / math.sqrt(len(xs))), 2) if sd else None

    rank_ic_out = (dict(mean=round(sum(ics) / len(ics), 5), t=tstat_hac(ics, window - 1),
                        t_naive=tstat(ics), t_nonoverlap=tstat(ics[::window]),
                        positive_ratio=round(sum(1 for x in ics if x > 0) / len(ics), 3), n=len(ics))
                   if ics else dict(mean=None, t=None, t_naive=None, t_nonoverlap=None,
                                    positive_ratio=None, n=0))
    excess7_out = (dict(mean_pct=round(100 * sum(excess7) / len(excess7), 3),
                        hit_rate=round(sum(1 for x in excess7 if x > 0) / len(excess7), 3),
                        t=tstat_hac(excess7, window - 1), t_naive=tstat(excess7),
                        t_nonoverlap=tstat(excess7[::window]), n=len(excess7))
                   if excess7 else dict(mean_pct=None, hit_rate=None, t=None,
                                        t_naive=None, t_nonoverlap=None, n=0))

    return dict(fee=fee, window=window, exec_lag_days=1,
                period=dict(first=trade_days[0], last=trade_days[-1], days=len(trade_days)),
                top1_daily=_stats(rets_daily), top1_daily_switches=switches_daily,
                top1_weekly=_stats(rets_weekly), top1_weekly_switches=switches_weekly,
                equal_weight=_stats(rets_eq), btc_hold=_stats(rets_btc),
                rank_ic=rank_ic_out, top1_forward7_excess=excess7_out)


def main():
    root = Path(__file__).resolve().parent.parent
    default_eval = (Path(os.environ['CHUMEN_DATA']) / 'eval'
                    if os.environ.get('CHUMEN_DATA') else root.parent / 'data' / 'eval')
    p = argparse.ArgumentParser()
    p.add_argument('--eval-dir', default=str(default_eval))
    p.add_argument('--config', default=str(root / 'configs' / 'binance-spot-7d.json'))
    p.add_argument('--out', default=str(root / 'eval-report.json'))
    p.add_argument('--skip-replay', action='store_true')
    a = p.parse_args()
    cfg = json.loads(Path(a.config).read_text(encoding='utf-8'))
    data = load_closed(a.eval_dir)
    sources = ['binance-spot-public']
    t0 = time.time()
    out = dict(universe=sorted(data), data_days={s: len(v) for s, v in data.items()},
               window_days=cfg['window_days'], metric=cfg['metric'])
    if not a.skip_replay:
        out['replay'] = replay_every_day(data, cfg['metric'], sources)
    out['continuous'] = continuous_run(data, cfg['metric'], sources)
    out['scenarios'] = scenarios(data, cfg['metric'], sources)
    out['backtest'] = backtest(data, window=cfg['window_days'], fee=0.001)
    bt0 = backtest(data, window=cfg['window_days'], fee=0.0)
    out['backtest_zero_fee'] = dict(period=bt0['period'], top1_daily=bt0['top1_daily'],
                                     top1_weekly=bt0['top1_weekly'])
    out['seconds'] = round(time.time() - t0, 1)
    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
