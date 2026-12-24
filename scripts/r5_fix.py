#!/usr/bin/env python3
"""R5-Fix: D-group account-context isolation (model-free regression).

问题（见 runs/r5_d_export_20261222/ 审计）：R5 的 D 组在调用配重模型时，把 A 组的
整份 ROUND context（account + memory + previous + jobs ...）原样发给了模型，但 D 的
订单/成交/费用走的是 D 自己从 init_cash 起算的回放账户，模型输入账 != 执行账。

本脚本实现修复后的 D 组回放核心：
  * 中立市场事实（mandate / world / evidence / ranking）复用同世界同日的那一份，
    但剔除 A 组的私有物：worker_report 事实、jobs（A 的工单）、previous（A 的 selected），
    以及依赖 A 账户的 memory.bench / ranking 的 prior tie-break；
  * D 自己的 account / memory（positions、equity、cash_pct、peak_equity、drawdown_pct、
    history、decisions_recent、fills_recent、bench）全部由 D 自己的回放状态独立生成；
  * 窗口内逐日串行推进；窗口之间互不依赖，可并发；
  * 先用既有 D 目标序列做无模型回归：验证 120 个市场日 / 105 个决策日账户一致，
    并逐字段复现原 D 账户的成交、费用与期末权益。

用法：
  python scripts/r5_fix.py regression                 # 跑 W1+W2 无模型回归，写到 runs/r5_fix/
  python scripts/r5_fix.py regression --windows W1
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from zhiheng.broker import compute_orders  # noqa: E402
from zhiheng.contracts import encode  # noqa: E402

FEE = 0.001
NOTE = ('历史摘要与旧新闻仅供回溯；evidence 引用只能填本轮 evidence 里的 id（旧 id 已过期会被拒）。')

WINDOWS = {
    'W1': dict(run='truman_r5a_w1_20261221_205751', start_day=20440),
    'W2': dict(run='truman_r5a_w2_20261221_205751', start_day=20510),
}
RUNS = ROOT / 'runs'
OUT_BASE = RUNS / 'r5_fix'


def _date_of(d: int) -> str:
    return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')


def _eq(a, b, tol=1e-9):
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= tol
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_eq(a[k], b[k], tol) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_eq(x, y, tol) for x, y in zip(a, b))
    return a == b


# --------------------------------------------------------------------------- #
# 读 A 的产物：只用价格（同世界同日）与中立事实（ROUND.context 的中立部分）
# --------------------------------------------------------------------------- #

def load_a(run_dir: Path):
    """只读 A 的 ledger / summary，不改写 A 的任何文件。"""
    accounts, rounds, summary = {}, {}, {}
    sp = run_dir / 'summary.json'
    if sp.exists():
        summary = json.loads(sp.read_text())
    for line in open(run_dir / 'ledger.jsonl'):
        e = json.loads(line)
        k, d = e['kind'], e['data']
        if k == 'ACCOUNT':
            accounts[d['as_of'] // 24 - 1] = d
        elif k == 'ROUND' and not d.get('rejected'):
            dec = d.get('decision') or {}
            ctx = d.get('context') or {}
            if dec.get('action') == 'publish' and dec.get('target') is not None and ctx.get('as_of'):
                rounds[ctx['as_of'] // 24 - 1] = ctx
    return dict(accounts=accounts, rounds=rounds, summary=summary)


def neutral_ranking(evidence, mandate):
    """复刻 zhiheng.context.compare()，但不带 A 的 prior（tie-break 不用 A 的 selected）。

    排序/并列语义与 compare() 相同：value 降序、同值按 subject 升序；
    winners = 与第一名同值的所有 subject；selected = winners[0]（无 A prior）。
    """
    cfg = mandate or {}
    universe = list(cfg.get('universe') or [])
    metric = cfg.get('metric')
    groups = {x: [] for x in universe}
    for f in evidence:
        if f.get('metric') == metric and f.get('subject') in groups:
            groups[f['subject']].append(f)
    ranked, gaps = [], {}
    for subject, items in groups.items():
        vals = {Decimal(str(f['value'])) for f in items}
        if len(vals) != 1:
            gaps[subject] = 'conflict' if vals else 'missing'
        else:
            ranked.append((vals.pop(), subject, sorted(f['id'] for f in items)))
    ranked.sort(key=lambda r: r[1])
    ranked.sort(key=lambda r: r[0], reverse=True)
    winners = [r[1] for r in ranked if ranked and r[0] == ranked[0][0]]
    return dict(status='undetermined' if gaps else 'model_optimal',
                selected=None if gaps else (winners[0] if winners else None),
                ties=winners if not gaps else [], gaps=gaps,
                ranked=[dict(subject=n, value=str(v), evidence=ids) for v, n, ids in ranked])


def _is_a_private_fact(f: dict) -> bool:
    """A 组私有的研究产物：通用 worker 的研究报告（worker_report / worker: 前缀）。"""
    return f.get('metric') == 'worker_report' or str(f.get('id', '')).startswith('worker:')


def neutralize_context(base: dict):
    """把 A 的 ROUND context 压成中立事实包。

    去掉/清空一切 A 私有字段；account、memory、revision 置 None，留给 D 回放填充。
    """
    ctx = copy.deepcopy(base)
    ev_all = ctx.get('evidence') or []
    ev = [f for f in ev_all if not _is_a_private_fact(f)]
    removed = len(ev_all) - len(ev)
    ctx['evidence'] = ev
    ctx['evidence_count'] = len(ev)
    ctx['omitted'] = int(ctx.get('omitted') or 0) + removed
    ctx['evidence_digest'] = hashlib.sha256(encode(ev).encode()).hexdigest()
    ctx['ranking'] = neutral_ranking(ev, ctx.get('mandate') or {})
    ctx['jobs'] = []
    ctx['archived_jobs'] = 0
    ctx['previous'] = None
    ctx['account'] = None
    ctx['memory'] = None
    ctx['revision'] = None
    stats = dict(worker_report_removed=removed,
                 jobs_removed=len(base.get('jobs') or []),
                 had_previous=base.get('previous') is not None)
    return ctx, stats


# --------------------------------------------------------------------------- #
# D 自己的状态 / 记忆 / 上下文
# --------------------------------------------------------------------------- #

def build_memory(*, day, date, equity, cash, positions, prices, daily_log, decisions_log,
                 fills_log, init_cash, start_day, closes, news_archive):
    """与 simworld.run_world 的 MEMORY 结构完全一致，但数字全部来自 D 自己的状态。"""
    peak = max([init_cash] + [x['equity'] for x in daily_log] + [equity])
    pweights = {s: round(float(q) * prices.get(s, 0.0) / equity, 4)
                for s, q in positions.items()
                if float(q) > 0 and prices.get(s, 0.0) > 0}
    hist = [dict(day=x['day'], date=x['date'], equity=round(x['equity'], 2),
                 cash_pct=round(100.0 * x['cash'] / x['equity'], 1) if x['equity'] else None,
                 n_pos=len(x['positions']))
            for x in daily_log[-30:]]
    recent_dec = [dict(day=x['day'], action=x.get('action'), target=x.get('target'),
                       why_better=(x.get('why_better') or '')[:300],
                       reason=(x.get('reason') or '')[:200])
                  for x in decisions_log[-8:]]
    recent_fills = [dict(day=x['day'], symbol=x['symbol'], side=x['side'],
                         qty=x['qty'], price=x['price']) for x in fills_log[-12:]]
    bench = {}
    per = {}
    for sym, cs in closes.items():
        if start_day in cs and day in cs and float(cs[start_day]) > 0:
            per[sym] = float(cs[day]) / float(cs[start_day]) - 1
    if per:
        ew = sum(per.values()) / len(per)
        mine = equity / init_cash - 1
        bench = dict(ew_pct=round(ew * 100, 2), your_pct=round(mine * 100, 2),
                     excess_vs_ew_pct=round((mine - ew) * 100, 2))
        b = closes.get('4ERFUSDT')
        if b and start_day in b and day in b and float(b[start_day]) > 0:
            bench['btc_pct'] = round((float(b[day]) / float(b[start_day]) - 1) * 100, 2)
    return dict(day=day, date=date, equity=round(equity, 2), bench=bench,
                positions=pweights,
                cash_pct=round(100.0 * cash / equity, 1) if equity else None,
                peak_equity=round(peak, 2),
                drawdown_pct=round(100.0 * (equity / peak - 1), 2) if peak else None,
                history=hist, decisions_recent=recent_dec, fills_recent=recent_fills,
                news_archive=news_archive, note=NOTE)


def build_d_context(*, neutral_ctx, account, memory, revision):
    """中立事实包 + D 自己的账户/记忆 = D 的最终上下文（不含 A 的任何账户派生字段）。"""
    ctx = copy.deepcopy(neutral_ctx)
    ctx['account'] = account
    ctx['memory'] = memory
    ctx['revision'] = revision
    return ctx


def replay_window(run_dir: Path, targets: dict, *, init_cash: float = 100000.0,
                  decision_meta: dict | None = None):
    """D 组修复后的逐日串行回放（无模型）。

    targets: {day: [{'symbol','weight'}, ...]}（回归用旧的 D 目标序列；phase 2 由模型产出）。
    decision_meta: {day: row}，仅用于把该日决策文本写进 D 自己的 decisions_recent 记忆。
    """
    a = load_a(run_dir)
    accounts = a['accounts']
    days = sorted(accounts)
    if not days:
        raise ValueError(f'no ACCOUNT events in {run_dir}')
    start_day = days[0]
    any_ctx = a['rounds'][start_day] if start_day in a['rounds'] else next(iter(a['rounds'].values()))
    universe = list((any_ctx.get('mandate') or {}).get('universe') or [])
    closes = {sym: {d: float(accounts[d]['prices'][sym]) for d in days
                    if (accounts[d].get('prices') or {}).get(sym) is not None}
              for sym in universe}
    closes = {k: v for k, v in closes.items() if v}
    decision_meta = decision_meta or {}

    cash = float(init_cash)
    pos = {}
    pending = []
    fills_log, daily_log, decisions_log, ctx_log = [], [], [], []
    stats = dict(days=0, decisions=0, worker_report_removed=0, jobs_removed_days=0,
                 had_previous_days=0, revision=0)

    for day in days:
        date = _date_of(day)
        prices = {k: float(v) for k, v in (accounts[day].get('prices') or {}).items()}

        # 1) 结算昨日挂单（当日收盘价，0.1% 费）
        for ob in [x for x in pending if x['due_day'] == day]:
            for o in ob['orders']:
                s = o['symbol']
                if s not in prices:
                    continue
                px = prices[s]
                q = o['qty']
                if q <= 0:
                    continue
                if o['side'] == 'sell':
                    q = min(q, pos.get(s, 0.0))
                    if q <= 0:
                        continue
                    f = q * px * FEE
                    cash += q * px - f
                    pos[s] = round(pos.get(s, 0.0) - q, 8)
                    if pos[s] <= 1e-9:
                        pos.pop(s, None)
                else:
                    if q * px * (1 + FEE) > cash:
                        q = math.floor(cash / (px * (1 + FEE)) * 1e6) / 1e6
                    if q <= 0:
                        continue
                    f = q * px * FEE
                    cash -= q * px + f
                    pos[s] = round(pos.get(s, 0.0) + q, 8)
                fills_log.append(dict(day=day, date=date, symbol=s, side=o['side'],
                                      qty=q, price=px, fee=round(f, 4)))
            pending.remove(ob)

        # 2) 收盘盯市 + D 自己的账户快照
        equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
        acct = dict(cash=float(cash), positions=dict(pos), prices=prices,
                    equity=equity, open_orders=[dict(symbol=o['symbol'], side=o['side'],
                                                     qty=o['qty'], due_day=x['due_day'])
                                                for x in pending for o in x['orders']],
                    as_of=(day + 1) * 24)

        # 3) 决策日：中立事实 + D 自己的 account/memory
        if day in targets and targets[day] is not None:
            base = a['rounds'].get(day)
            if base is None:
                raise KeyError(f'missing A ROUND context for decision day {day}')
            nctx, st = neutralize_context(base)
            stats['days'] += 1
            stats['worker_report_removed'] += st['worker_report_removed']
            stats['jobs_removed_days'] += int(st['jobs_removed'] > 0)
            stats['had_previous_days'] += int(st['had_previous'])
            stats['revision'] += 1
            mem = build_memory(day=day, date=date, equity=equity, cash=cash,
                               positions=pos, prices=prices, daily_log=daily_log,
                               decisions_log=decisions_log, fills_log=fills_log,
                               init_cash=init_cash, start_day=start_day, closes=closes,
                               news_archive=(base.get('memory') or {}).get('news_archive') or [])
            ctx = build_d_context(neutral_ctx=nctx, account=acct, memory=mem,
                                  revision=stats['revision'])
            ctx_log.append(dict(day=day, date=date, context=ctx))

            target = targets[day]
            res = compute_orders(target, dict(cash=cash, positions=dict(pos), prices=prices,
                                              equity=equity), fee=FEE)
            if res['orders']:
                pending.append(dict(due_day=day + 1, orders=res['orders']))
            meta = decision_meta.get(day) or {}
            decisions_log.append(dict(day=day, date=date, action='publish', target=target,
                                      why_better=meta.get('why_better') or '',
                                      reason=meta.get('reason') or '',
                                      rejudge_if=meta.get('rejudge_if') or '',
                                      equity=equity))
            stats['decisions'] += 1

        # 4) 写 D 自己的日账
        daily_log.append(dict(day=day, date=date, equity=equity, cash=round(cash, 2),
                              positions=dict(pos)))

    return dict(ctx_log=ctx_log, daily=daily_log, fills=fills_log,
                decisions=decisions_log, neutral_stats=stats,
                start_day=start_day, days=days)


# --------------------------------------------------------------------------- #
# 回归：跑两个窗口，和旧 D 产物对账
# --------------------------------------------------------------------------- #

def load_old_d(run_dir: Path):
    rows = [json.loads(l) for l in open(run_dir / 'd_decisions.jsonl') if l.strip()]
    valid = {r['day']: r for r in rows if r.get('valid') and r.get('target')}
    daily = [json.loads(l) for l in open(run_dir / 'r5_D_daily.jsonl') if l.strip()]
    fills = [json.loads(l) for l in open(run_dir / 'r5_D_fills.jsonl') if l.strip()]
    return rows, valid, daily, fills


def _weights_from_daily(row, prices):
    eq = row['equity']
    return {s: round(q * prices.get(s, 0.0) / eq, 4)
            for s, q in row['positions'].items()
            if q > 0 and prices.get(s, 0.0) > 0}


def verify_window(tag: str):
    cfg = WINDOWS[tag]
    run_dir = RUNS / cfg['run']
    old_rows, old_valid, old_daily, old_fills = load_old_d(run_dir)
    targets = {d: r['target'] for d, r in old_valid.items()}
    a = load_a(run_dir)
    old_d_by_day = {x['day']: x for x in old_daily}
    acct_days = sorted(a['accounts'])

    out = replay_window(run_dir, targets, decision_meta=old_valid)
    ctx_by_day = {c['day']: c['context'] for c in out['ctx_log']}
    fills = out['fills']

    # --- A. 市场日账簿一致性（本窗口全部 60 天，用旧 D daily 独立复算） ---
    mkt_eq_ok = 0
    for row in old_daily:
        prices = {k: float(v) for k, v in a['accounts'][row['day']]['prices'].items()}
        val = sum(q * prices.get(s, 0.0) for s, q in row['positions'].items())
        if abs(row['cash'] + val - row['equity']) <= 0.02:
            mkt_eq_ok += 1

    # --- B. 决策日：ctx 的 account/memory 必须 == D 自己那天的实际状态（由旧 D daily 独立算） ---
    cons, bad = [], []
    for day in sorted(ctx_by_day):
        c = ctx_by_day[day]
        od = old_d_by_day.get(day)
        prices = {k: float(v) for k, v in a['accounts'][day]['prices'].items()}
        dw = _weights_from_daily(od, prices)
        # peak / drawdown 由旧 D daily 的 equity 序列算
        eqs = [x['equity'] for x in old_daily if x['day'] <= day]
        peak = max([100000.0] + eqs)
        checks = dict(
            account_positions=_eq(c['account']['positions'], od['positions']),
            account_cash=_eq(round(c['account']['cash'], 2), round(od['cash'], 2), tol=0.01),
            account_equity=_eq(c['account']['equity'], od['equity'], tol=1e-6),
            mem_positions=_eq(c['memory']['positions'], dw, tol=1e-4),
            mem_equity=_eq(c['memory']['equity'], round(od['equity'], 2), tol=0.01),
            mem_cash_pct=_eq(c['memory']['cash_pct'], round(100.0 * c['account']['cash'] / od['equity'], 1), tol=0.11),
            mem_drawdown=_eq(c['memory']['drawdown_pct'], round(100.0 * (od['equity'] / peak - 1), 2), tol=0.02),
            mem_peak=_eq(c['memory']['peak_equity'], round(peak, 2), tol=0.02),
            mem_history=_eq(c['memory']['history'],
                            [dict(day=x['day'], date=x['date'], equity=round(x['equity'], 2),
                                  cash_pct=round(100.0 * x['cash'] / x['equity'], 1), n_pos=len(x['positions']))
                             for x in [z for z in old_daily if z['day'] < day][-30:]], tol=0.11),
            mem_fills_recent=_eq(c['memory']['fills_recent'],
                                 [dict(day=x['day'], symbol=x['symbol'], side=x['side'],
                                       qty=x['qty'], price=x['price'])
                                  for x in [z for z in fills if z['day'] <= day][-12:]], tol=1e-9),
            no_private_evidence=all(f.get('metric') != 'worker_report' for f in c['evidence']),
            jobs_empty=(c['jobs'] == [] and c['archived_jobs'] == 0),
            previous_none=(c['previous'] is None),
            ranking_neutral=(c['ranking'] == neutral_ranking(c['evidence'], c['mandate'])),
            revision_is_d_own=isinstance(c['revision'], int) and 1 <= c['revision'] <= len(ctx_by_day),
        )
        cons.append(dict(day=day, **checks))
        if not all(checks.values()):
            bad.append((day, [k for k, v in checks.items() if not v]))

    # --- C. 复现旧 D：成交 / 费用 / 期末权益 ---
    fees_new = round(sum(f['fee'] for f in out['fills']), 2)
    fees_old = round(sum(f['fee'] for f in old_fills), 2)
    fills_ok = _eq(out['fills'], old_fills, tol=1e-6)
    daily_ok = _eq(out['daily'], old_daily, tol=1e-4)
    eq_new = out['daily'][-1]['equity']
    eq_old = old_daily[-1]['equity']

    # --- D. 与 A 的状态对照（应几乎全部不同） ---
    same_as_a = differ_from_a = 0
    old_a_ctx = a['rounds']
    for d, c in ctx_by_day.items():
        aw = (old_a_ctx[d].get('memory') or {}).get('positions') or {}
        if _eq(c['memory']['positions'], aw, tol=1e-4):
            same_as_a += 1
        else:
            differ_from_a += 1

    stats = dict(
        window=tag, run=cfg['run'],
        market_days=len(acct_days), decision_days=len(ctx_by_day),
        market_day_equity_reconciled=f'{mkt_eq_ok}/{len(old_daily)}',
        decision_day_account_consistent=sum(1 for x in cons if all(v for k, v in x.items() if k != 'day')),
        decision_day_account_consistent_ratio=f'{sum(1 for x in cons if all(v for k, v in x.items() if k != "day"))}/{len(cons)}',
        bad_days=bad[:5],
        daily_matches_old=daily_ok, fills_match_old=fills_ok,
        fees_new=fees_new, fees_old=fees_old,
        final_equity_new=eq_new, final_equity_old=eq_old,
        trades_new=len(out['fills']), trades_old=len(old_fills),
        days_where_ctx_positions_equal_A=same_as_a,
        days_where_ctx_positions_differ_A=differ_from_a,
        neutral=out['neutral_stats'],
        all_ok=bool(not bad and fills_ok and daily_ok and mkt_eq_ok == len(old_daily)
                    and fees_new == fees_old and eq_new == eq_old),
    )
    return out, stats, cons


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['regression'])
    ap.add_argument('--windows', default='W1,W2')
    ap.add_argument('--parallel', action='store_true', help='窗口并行（窗口内仍串行）')
    a = ap.parse_args()
    tags = [x.strip() for x in a.windows.split(',') if x.strip()]
    OUT_BASE.mkdir(parents=True, exist_ok=True)
    report = {}
    if a.parallel and len(tags) > 1:
        with ThreadPoolExecutor(max_workers=len(tags)) as ex:
            results = list(ex.map(verify_window, tags))
    else:
        results = [verify_window(t) for t in tags]
    for tag, (out, stats, cons) in zip(tags, results):
        od = OUT_BASE / tag.lower()
        od.mkdir(parents=True, exist_ok=True)
        (od / 'D_context_snapshots.jsonl').write_text(
            ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in out['ctx_log']))
        (od / 'daily.jsonl').write_text(
            ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in out['daily']))
        (od / 'fills.jsonl').write_text(
            ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in out['fills']))
        (od / 'consistency.jsonl').write_text(
            ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in cons))
        (od / 'regression_report.json').write_text(json.dumps(stats, ensure_ascii=False, indent=1))
        report[tag] = stats
        print(tag, 'all_ok=', stats['all_ok'],
              'days', stats['market_days'], 'decisions', stats['decision_days'],
              'consistent', stats['decision_day_account_consistent_ratio'],
              'fills_ok', stats['fills_match_old'], 'daily_ok', stats['daily_matches_old'],
              'fees', stats['fees_new'], stats['fees_old'], 'equity', stats['final_equity_new'], stats['final_equity_old'])
        if stats['bad_days']:
            print('  BAD:', stats['bad_days'])
    (OUT_BASE / 'regression_summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print('wrote', OUT_BASE / 'regression_summary.json')


if __name__ == '__main__':
    main()
