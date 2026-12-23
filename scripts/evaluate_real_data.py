"""Real-data evaluation of zhiheng (M2/M3 + decision quality).

Inputs: daily Binance klines under --eval-dir (default $CHUMEN_DATA/eval or ../data/eval).
(public read-only, one file per symbol, rows as returned by /api/v3/klines).

What it does:
1. Replays every evaluation day through the real engine in a fresh ledger and checks
   the published plan against an independent ranking (3 years, dynamic universe).
2. Runs a 60-day continuous mandate to exercise replacement lineage, review ticks,
   idempotence and replay.
3. Runs robustness scenarios on real data: missing fact, source conflict, correction,
   future correction, new challenger admission.
4. Backtests the metric: top-1 by trailing 7d return vs equal-weight universe and BTC,
   with fees; rank IC and top-1 forward 7d excess.

This is an evaluation harness, not part of the production path. It does not trade.
"""
from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import statistics as st
import time
from datetime import datetime, timezone

from zhiheng.context import compare, live_facts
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
            if close_t >= boundary:      # drop the in-progress candle
                continue
            day = datetime.fromtimestamp(int(row[0]) / 1000, timezone.utc).strftime('%Y-%m-%d')
            series[day] = dict(close=Decimal(row[4]), close_time=close_t)
        data[sym] = series
    return data


def dates_upto(series, day):
    return sorted(d for d in series if d <= day)


def trailing_return(series, day, window=7):
    ds = dates_upto(series, day)
    if len(ds) < window + 1 or ds[-1] != day:
        return None
    return series[ds[-1]]['close'] / series[ds[-1 - window]]['close'] - 1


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
        ranked, ties = rank_values(values)
        tick = max(available_tick(series, day) for sym, series in data.items() if day in series and sym in values)
        plan = asyncio.run(_one_day(values, tick, sorted(universes), metric, sources, day))
        expected = [dict(subject=s, value=format(v, 'f')) for s, v in ranked]
        got = [dict(subject=r['subject'], value=r['value']) for r in plan['ranked']] if plan else []
        ok = bool(plan) and plan['status'] == 'model_optimal' and plan['selected'] == ranked[0][0] \
            and got == expected and not plan.get('gaps')
        checked += 1
        if not ok:
            mismatches += 1
            if len(details) < 10:
                details.append(dict(day=day, expected=expected[:3], got=got[:3],
                                    selected=(plan or {}).get('selected'), status=(plan or {}).get('status')))
    return dict(days_checked=checked, mismatches=mismatches, skipped=skipped,
                first=all_dates[0], last=all_dates[-1], details=details)


# ---------------- 2. 60-day continuous mandate ----------------
def continuous_run(data, metric, sources, days=60, window=7):
    all_dates = sorted({d for s in data.values() for d in s})
    eval_days = [d for d in all_dates if sum(1 for s in data.values()
                                              if d in s and trailing_return(s, d, window) is not None) >= 2]
    window_days = eval_days[-days:]
    first = window_days[0]
    # universe is what was observable on the first day of the window (no future listings)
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
        plan_counts = []
        first_rev = None
        first_plan = None
        for day in window_days:
            values = {s: trailing_return(data[s], day, window) for s in universe}
            values = {s: v for s, v in values.items() if v is not None}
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
            plans_before = len(log.view()['plans'])
            state = asyncio.run(engine.run(rounds=32))
            plans = state['plans']
            plan = plans[-1]
            if first_rev is None:
                first_rev, first_plan = plan['snapshot'], dict(plan)
            # independent expectation (prior plan keeps tie winners)
            ranked, ties = rank_values(values)
            prior = plans[-2]['selected'] if len(plans) > 1 else None
            want_selected = prior if prior in ties else ties[0]
            ok = (plan['status'] == 'model_optimal' and plan['selected'] == want_selected
                  and [r['subject'] for r in plan['ranked']] == [s for s, _ in ranked])
            checked += 1
            if not ok:
                mismatches += 1
            plan_counts.append(len(plans) - plans_before)
            # idempotence: duplicate re-ingest + rerun must not add a plan
            sym0 = next(iter(values))
            again = engine.ingest(facts_by_sym[sym0])
            assert again is False
            asyncio.run(engine.run(rounds=2))
            assert len(log.view()['plans']) == len(plans), 'duplicate delivery changed plan count'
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


# ---------------- 3. robustness scenarios ----------------
def _run_scenario(day, data, universe, metric, sources, facts, tick):
    log = Ledger()

    async def noop(ticket, report):
        return None

    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    engine.open(universe=universe, metric=metric, sources=sources, tick=tick)
    rev_before = log.view()['rev']
    for f in facts:
        engine.ingest(f)
    state = asyncio.run(engine.run(rounds=32))
    return log, engine, state, rev_before


def scenarios(data, metric, sources, window=7):
    all_dates = sorted({d for s in data.values() for d in s})
    recent = [d for d in all_dates if sum(1 for s in data.values()
                                           if d in s and trailing_return(s, d, window) is not None) >= 5][-30:]
    day = recent[10]
    universe = sorted(s for s in data if trailing_return(data[s], day, window) is not None)
    values = {s: trailing_return(data[s], day, window) for s in universe}
    tick = max(available_tick(data[s], day) for s in universe)
    base = [Fact(id=f'ret7d:{s}:{day}', subject=s, metric=metric, value=format(v, 'f'),
                 source=sources[0], ref='eval', available=tick, expires=tick + 72)
            for s, v in values.items()]
    out = []

    # missing fact
    miss_sym = universe[0]
    log, eng, state, _ = _run_scenario(day, data, universe, metric, sources,
                                       [f for f in base if f.subject != miss_sym], tick)
    plan = state['plans'][-1] if state['plans'] else None
    ok = bool(plan) and plan['status'] == 'undetermined' and miss_sym in plan.get('gaps', {}) \
        and plan.get('selected') is None and all(r['subject'] != miss_sym for r in plan.get('ranked', []))
    out.append(dict(name='missing_fact_is_gap', passed=ok, detail=(plan or {}).get('gaps')))
    log.close()

    # conflict from a second source
    conflict_sym = universe[0]
    extra = Fact(id=f'ret7d:{conflict_sym}:{day}:alt', subject=conflict_sym, metric=metric,
                 value=format(values[conflict_sym] + Decimal('0.02'), 'f'), source='second-source',
                 ref='eval:alt', available=tick, expires=tick + 72)
    log, eng, state, _ = _run_scenario(day, data, universe, metric, sources + ['second-source'],
                                      base + [extra], tick)
    plan = state['plans'][-1] if state['plans'] else None
    ok = bool(plan) and plan['status'] == 'undetermined' and plan['gaps'].get(conflict_sym) == 'conflict'
    out.append(dict(name='conflicting_sources_flagged', passed=ok, detail=(plan or {}).get('gaps')))
    log.close()

    # correction + replay of old snapshot + idempotent duplicate
    sym = universe[0]
    old_value = values[sym]
    new_value = max(values.values()) + Decimal('0.05')
    log = Ledger()

    async def noop(ticket, report):
        return None

    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    engine.open(universe=universe, metric=metric, sources=sources, tick=tick)
    for f in base:
        engine.ingest(f)
    first = asyncio.run(engine.run(rounds=32))
    old_rev = first['plans'][-1]['snapshot']
    old_selected = first['plans'][-1]['selected']
    next_tick = tick + 24
    corr = Fact(id=f'ret7d:{sym}:{day}:corr', subject=sym, metric=metric, value=format(new_value, 'f'),
                source=sources[0], ref='eval:corr', available=next_tick, expires=next_tick + 72,
                replaces=next(f.id for f in base if f.subject == sym))
    engine.ingest(corr)
    # future correction must not pollute the current snapshot
    before = compare(log.view())
    not_polluted = before['selected'] == old_selected
    engine.advance(next_tick)
    second = asyncio.run(engine.run(rounds=32))
    new_plan = second['plans'][-1]
    replay_old = compare(log.view(old_rev))
    dup_ingest = engine.ingest(corr)
    plans_before = len(second['plans'])
    asyncio.run(engine.run(rounds=2))
    ok = (not_polluted and new_plan['selected'] == sym and replay_old['selected'] == old_selected
          and dup_ingest is False and len(log.view()['plans']) == plans_before)
    out.append(dict(name='correction_replay_idempotent', passed=ok,
                    detail=dict(old=old_selected, new=new_plan['selected'], dup=dup_ingest,
                                not_polluted=not_polluted)))
    log.close()

    # new challenger admission on an old snapshot
    early_day = recent[0]
    early_universe = sorted(s for s in data if trailing_return(data[s], early_day, window) is not None)
    ev = {s: trailing_return(data[s], early_day, window) for s in early_universe}
    etick = max(available_tick(data[s], early_day) for s in early_universe)
    log = Ledger()
    engine = ResearchEngine(log, PolicyPlanner(review_hours=24), {'market': noop, 'coverage': noop})
    engine.open(universe=early_universe, metric=metric, sources=sources, tick=etick)
    for s, v in ev.items():
        engine.ingest(Fact(id=f'ret7d:{s}:{early_day}', subject=s, metric=metric, value=format(v, 'f'),
                           source=sources[0], ref='eval', available=etick, expires=etick + 72))
    st1 = asyncio.run(engine.run(rounds=32))
    old_rev2 = st1['plans'][-1]['snapshot']
    old_plan = st1['plans'][-1]
    new_sym = 'NEWUSDT'
    admitted = engine.admit([new_sym])
    gap_after = compare(log.view())
    engine.ingest(Fact(id=f'ret7d:{new_sym}:{early_day}', subject=new_sym, metric=metric,
                       value=format(max(ev.values()) + Decimal('0.5'), 'f'), source=sources[0],
                       ref='eval', available=etick, expires=etick + 72))
    st2 = asyncio.run(engine.run(rounds=32))
    new_plan2 = st2['plans'][-1]
    old_again = compare(log.view(old_rev2))
    ok = (admitted and gap_after['status'] == 'undetermined' and new_plan2['selected'] == new_sym
          and len(new_plan2['ranked']) == len(ev) + 1
          and len(old_plan['ranked']) == len(ev) and old_again['selected'] == old_plan['selected'])
    out.append(dict(name='new_challenger_admission', passed=ok,
                    detail=dict(admitted=admitted, selected=new_plan2['selected'],
                                old_coverage=len(old_plan['ranked']))))
    log.close()
    return out


# ---------------- 4. decision-quality backtest ----------------
def _spearman(xs, ys):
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


def _series_arrays(series):
    ds = sorted(series)
    return ds, [float(series[d]['close']) for d in ds]


def _stats(returns, freq=365):
    if not returns:
        return {}
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= 1 + r
        peak = max(peak, eq)
        max_dd = min(max_dd, eq / peak - 1)
    mean = sum(returns) / len(returns)
    sd = st.stdev(returns) if len(returns) > 1 else 0.0
    years = len(returns) / freq
    total = eq - 1
    return dict(days=len(returns), total=round(total, 4),
                cagr=round((1 + total) ** (1 / years) - 1, 4) if years > 0 else None,
                vol=round(sd * math.sqrt(freq), 4), sharpe=round(mean / sd * math.sqrt(freq), 2) if sd else None,
                max_drawdown=round(max_dd, 4), win_rate=round(sum(1 for r in returns if r > 0) / len(returns), 3))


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


def backtest(data, window=7, fee=0.001):
    """Conservative: a signal computed at day d close is executed at the NEXT day close."""
    arrs = {s: _series_arrays(series) for s, series in data.items()}
    idx = {s: {d: i for i, d in enumerate(ds)} for s, (ds, _c) in arrs.items()}
    all_dates = sorted({d for s in data.values() for d in s})
    signal_days = [d for d in all_dates
                   if sum(1 for s in data if d in idx[s] and idx[s][d] >= window) >= 5]

    def back(sym, d, k=window):
        i = idx[sym][d]
        if i < k:
            return None
        return arrs[sym][1][i] / arrs[sym][1][i - k] - 1

    def fwd(sym, d, k=1):
        i = idx[sym][d]
        if i + k >= len(arrs[sym][0]):
            return None
        return arrs[sym][1][i + k] / arrs[sym][1][i] - 1

    trade_days = signal_days[1:]
    sig_for = {signal_days[i + 1]: signal_days[i] for i in range(len(signal_days) - 1)}

    def ordered_picks(d):
        c = {}
        for s in data:
            if d not in idx[s]:
                continue
            b = back(s, d)
            if b is not None:
                c[s] = b
        return sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))

    # daily top-1
    rets_daily, switches_daily = [], 0
    prev = None
    for e in trade_days:
        pick = ordered_picks(sig_for[e])[0][0]
        r = fwd(pick, e, 1)
        if r is None:
            break
        cost = 0.0 if prev == pick else fee + (fee if prev is not None else 0.0)
        if prev != pick:
            switches_daily += 1
        prev = pick
        rets_daily.append(r - cost)

    # weekly top-1 rebalance
    rets_weekly, switches_weekly = [], 0
    rebal = trade_days[::7]
    prev = None
    for wi, e in enumerate(rebal):
        pick = ordered_picks(sig_for[e])[0][0]
        cost = 0.0 if prev == pick else fee + (fee if prev is not None else 0.0)
        if prev != pick:
            switches_weekly += 1
        prev = pick
        nxt = rebal[wi + 1] if wi + 1 < len(rebal) else None
        for e2 in trade_days:
            if e2 < e or (nxt and e2 >= nxt):
                continue
            r = fwd(pick, e2, 1)
            if r is None:
                break
            rets_weekly.append(r - (cost if e2 == e else 0.0))

    # equal weight & BTC (same conservative entry days)
    rets_eq, rets_btc = [], []
    held_eq = {}
    for ti, e in enumerate(trade_days):
        # 等权基线：每周再平衡到等权，期间权重随涨跌漂移，并按真实换手扣费（与策略同一费率口径）
        avail = [s for s in data if e in idx[s] and fwd(s, e, 1) is not None]
        if avail:
            if ti % 7 == 0 or not held_eq:
                w_new = {s: 1.0 / len(avail) for s in avail}
                cost = fee * sum(abs(w_new.get(s, 0.0) - held_eq.get(s, 0.0)) for s in set(w_new) | set(held_eq))
                held_eq = w_new
            else:
                cost = 0.0
            r_by = {s: (fwd(s, e, 1) if e in idx[s] else None) for s in held_eq}
            gross = sum(w * r_by[s] for s, w in held_eq.items() if r_by[s] is not None)
            grown = {s: w * (1 + (r_by[s] if r_by[s] is not None else 0.0)) for s, w in held_eq.items()}
            tot = sum(grown.values())
            held_eq = {s: v / tot for s, v in grown.items()} if tot > 0 else {}
            rets_eq.append(gross - cost)
        rb = fwd('BTCUSDT', e, 1) if 'BTCUSDT' in data and e in idx['BTCUSDT'] else None
        if rb is not None:
            rets_btc.append(rb)

    # rank IC: signal at d vs forward 7d starting at the next day close
    ics, excess7 = [], []
    for e in trade_days:
        d = sig_for[e]
        rows = []
        for s in data:
            if d not in idx[s] or e not in idx[s]:
                continue
            b, f = back(s, d), fwd(s, e, 7)
            if b is not None and f is not None:
                rows.append((b, f))
        if len(rows) >= 5:
            ics.append(_spearman([x[0] for x in rows], [x[1] for x in rows]))
            top = sorted(rows, key=lambda x: -x[0])[0][1]
            excess7.append(top - sum(x[1] for x in rows) / len(rows))

    def tstat(xs):
        if len(xs) < 2:
            return None
        m = sum(xs) / len(xs)
        sd = st.stdev(xs)
        return round(m / (sd / math.sqrt(len(xs))), 2) if sd else None

    # yearly top-1 weekly return (from the same trade log)
    return dict(fee=fee, window=window, exec_lag_days=1,
                period=dict(first=trade_days[0], last=trade_days[-1], days=len(trade_days)),
                top1_daily=_stats(rets_daily), top1_daily_switches=switches_daily,
                top1_weekly=_stats(rets_weekly), top1_weekly_switches=switches_weekly,
                equal_weight=_stats(rets_eq), btc_hold=_stats(rets_btc),
                rank_ic=dict(mean=round(sum(ics) / len(ics), 5), t=tstat_hac(ics, window - 1),
                             t_naive=tstat(ics), t_nonoverlap=tstat(ics[::window]),
                             positive_ratio=round(sum(1 for x in ics if x > 0) / len(ics), 3), n=len(ics)),
                top1_forward7_excess=dict(mean_pct=round(100 * sum(excess7) / len(excess7), 3),
                                          hit_rate=round(sum(1 for x in excess7 if x > 0) / len(excess7), 3),
                                          t=tstat_hac(excess7, window - 1), t_naive=tstat(excess7),
                                          t_nonoverlap=tstat(excess7[::window]), n=len(excess7)))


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
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
