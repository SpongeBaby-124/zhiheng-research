#!/usr/bin/env python3
"""R5-Fix 阶段二验收：不信任 runner 的派生字段，独立从 D 自己的订单/成交回放账本，
并与每条决策的实际模型 payload（account / memory / 修订号 / 权重分配）逐项比对。

用法：
  python scripts/r5_fix_phase2_verify.py [--windows W1,W2] [--tag smoke|final]
输出：
  runs/r5_fix/phase2/verification_<tag>.json 与 .md
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import r5_fix as fx  # noqa: E402
from r5_experiment import assignment_block, validate_d  # noqa: E402

RUNS = ROOT / 'runs'
OUT = RUNS / 'r5_fix' / 'phase2'
WINDOWS = {
    'W1': dict(run='truman_r5a_w1_20261221_205751', out='w1'),
    'W2': dict(run='truman_r5a_w2_20261221_205751', out='w2'),
}
FEE = 0.001


def load_jsonl(p: Path):
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def approx(a, b, tol=1e-6):
    return abs(float(a) - float(b)) <= tol


def verify_window(tag: str):
    cfg = WINDOWS[tag]
    run_dir = RUNS / cfg['run']
    wd = OUT / cfg['out']
    a = fx.load_a(run_dir)
    accounts = a['accounts']
    days = sorted(accounts)
    start_day = days[0]
    any_ctx = a['rounds'].get(start_day) or next(iter(a['rounds'].values()))
    universe = list((any_ctx.get('mandate') or {}).get('universe') or [])
    closes = {sym: {d: float(accounts[d]['prices'][sym]) for d in days
                    if (accounts[d].get('prices') or {}).get(sym) is not None}
              for sym in universe}
    closes = {k: v for k, v in closes.items() if v}
    init_cash = float(a['summary'].get('init_cash') or 100000.0)
    old_rows = load_jsonl(run_dir / 'd_decisions.jsonl')
    old_valid = {r['day']: r for r in old_rows if r.get('valid') and r.get('target')}
    dec_days = sorted(old_valid)
    decisions = load_jsonl(wd / 'decisions.jsonl')
    fills = load_jsonl(wd / 'fills.jsonl')
    daily = load_jsonl(wd / 'daily.jsonl')
    orders = load_jsonl(wd / 'orders.jsonl')
    calls = load_jsonl(wd / 'calls.jsonl')
    problems = []

    daily_by_day = {r['day']: r for r in daily}
    dec_by_day = {r['day']: r for r in decisions}
    # ---- 独立回放（只使用 orders/target + A 市场收盘价，不使用 runner 的 account） ----
    cash = init_cash
    pos = {}
    pending = []
    replay_daily = {}
    replay_fills = []
    replay_decisions_log = []
    decision_checks = []
    seq = 0
    for day in sorted(daily_by_day):
        date = fx._date_of(day)
        prices = {k: float(v) for k, v in (accounts[day].get('prices') or {}).items()}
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
                replay_fills.append(dict(day=day, date=date, symbol=s, side=o['side'], qty=q, price=px,
                                         fee=round(f, 4), plan_day=ob.get('plan_day'),
                                         order_id=o.get('order_id'), due_day=ob['due_day']))
            pending.remove(ob)
        equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
        acct = dict(cash=float(cash), positions=dict(pos), prices=prices, equity=equity,
                    open_orders=[dict(symbol=o['symbol'], side=o['side'], qty=o['qty'],
                                      due_day=x['due_day'], order_id=o.get('order_id'))
                                 for x in pending for o in x['orders']],
                    as_of=(day + 1) * 24)
        replay_daily[day] = acct
        # 与 runner daily 对照（仅对 runner 已写出的日子）
        rd = daily_by_day[day]
        if not approx(rd['equity'], equity, 1e-5):
            problems.append(f'{tag} day {day}: daily equity {rd["equity"]} != replay {equity}')
        if not approx(rd['cash'], round(cash, 2), 0.011):
            problems.append(f'{tag} day {day}: daily cash {rd["cash"]} != replay {cash}')
        if rd['positions'] != {k: round(v, 8) for k, v in pos.items()}:
            problems.append(f'{tag} day {day}: daily positions mismatch')

        if day in dec_by_day:
            rec = dec_by_day[day]
            seq += 1
            S, W = rec['S'], rec['W']
            # 1) S/W 与原 A 完全一致
            if S != list(old_valid[day]['S']) or not approx(W, old_valid[day]['W'], 1e-9):
                problems.append(f'{tag} day {day}: S/W differs from original A')
            # 2) payload 硬绑定
            raw = rec['input_payload']
            if fx.hashlib.sha256(raw.encode()).hexdigest() != rec['input_payload_sha256']:
                problems.append(f'{tag} day {day}: payload sha mismatch')
            ctx = json.loads(raw)
            acct_in_payload = ctx['account']
            for k in ('cash', 'positions', 'equity', 'prices', 'open_orders', 'as_of'):
                if acct_in_payload.get(k) != acct.get(k):
                    problems.append(f'{tag} day {day}: payload.account.{k} mismatch (payload={acct_in_payload.get(k)!r} replay={acct.get(k)!r})')
            # 3) memory 由独立回放的 D 状态重建
            base = a['rounds'][day]
            nctx, _st = fx.neutralize_context(base)
            mem = fx.build_memory(day=day, date=date, equity=equity, cash=cash, positions=pos,
                                  prices=prices, daily_log=[dict(day=d, date=fx._date_of(d),
                                                                equity=replay_daily[d]['equity'],
                                                                cash=round(replay_daily[d]['cash'], 2),
                                                                positions=replay_daily[d]['positions'])
                                                           for d in sorted(replay_daily) if d < day],
                                  decisions_log=[x for x in replay_decisions_log if x['day'] < day],
                                  fills_log=replay_fills, init_cash=init_cash, start_day=start_day,
                                  closes=closes,
                                  news_archive=(base.get('memory') or {}).get('news_archive') or [])
            if mem != ctx.get('memory'):
                # 给出差异字段辅助定位
                diffs = [k for k in set(mem) | set(ctx.get('memory') or {}) if mem.get(k) != (ctx.get('memory') or {}).get(k)]
                problems.append(f'{tag} day {day}: payload.memory != independently rebuilt memory (fields={diffs})')
            if rec.get('revision') is not None or ctx.get('revision') != seq:
                if ctx.get('revision') != seq:
                    problems.append(f'{tag} day {day}: revision {ctx.get("revision")} != {seq}')
            if rec.get('memory_summary', {}).get('sha256') != fx.hashlib.sha256(
                    json.dumps(mem, ensure_ascii=False, sort_keys=True).encode()).hexdigest():
                problems.append(f'{tag} day {day}: memory_summary sha mismatch')
            # 4) 映射与中立性
            want_assign = assignment_block(S, W)
            if ctx.get('weighting_assignment') != want_assign:
                problems.append(f'{tag} day {day}: weighting_assignment mismatch')
            if ctx.get('previous') is not None or ctx.get('jobs') not in ([], None):
                problems.append(f'{tag} day {day}: previous/jobs not neutralized')
            ev = ctx.get('evidence') or []
            bad = [f.get('id') for f in ev if str(f.get('id', '')).startswith('worker:') or f.get('metric') == 'worker_report']
            if bad:
                problems.append(f'{tag} day {day}: worker evidence present: {bad[:3]}')
            if ctx.get('evidence_count') != len(ev):
                problems.append(f'{tag} day {day}: evidence_count mismatch')
            if ctx.get('evidence_digest') != fx.hashlib.sha256(fx.encode(ev).encode()).hexdigest():
                problems.append(f'{tag} day {day}: evidence_digest mismatch')
            if ctx.get('ranking') != fx.neutral_ranking(ev, ctx.get('mandate') or {}):
                problems.append(f'{tag} day {day}: ranking != neutral ranking')
            # 5) 与 A 的账户/记忆不同（隔离的直接证据）
            a_mem = base.get('memory') or {}
            a_acct = base.get('account') or {}
            same_acct = all(a_acct.get(k) == acct_in_payload.get(k) for k in ('cash', 'positions', 'equity'))
            same_mem = all(a_mem.get(k) == (ctx.get('memory') or {}).get(k) for k in ('positions', 'equity', 'cash_pct', 'drawdown_pct', 'decisions_recent'))
            if same_acct and same_mem and day != dec_days[0]:
                problems.append(f'{tag} day {day}: D account AND memory still equal A at same day')
            # 6) 输出证据 ID 都是真实存在的
            live = {f.get('id') for f in ev}
            ev_out = rec.get('evidence_ids') or []
            missing = [x for x in ev_out if x not in live]
            if missing:
                problems.append(f'{tag} day {day}: output evidence not in live evidence: {missing[:3]}')
            # 7) valid/target 与 raw_output 一致 + validate_d 复验
            outd = rec.get('raw_output') or {}
            tgt_raw = outd.get('target') or []
            if bool(rec.get('valid')) != bool(rec.get('target') is not None):
                problems.append(f'{tag} day {day}: valid/target inconsistency')
            if rec.get('valid'):
                tw = sum(t['weight'] for t in rec['target'])
                if not approx(tw, W, 2e-2):
                    problems.append(f'{tag} day {day}: target sum {tw} vs W {W}')
                for t in rec['target']:
                    if t['weight'] < 0 or t['weight'] > W + 1e-9:
                        problems.append(f'{tag} day {day}: weight out of range {t}')
            if rec.get('attempts') and not any(x.get('ok') for x in rec['attempts']):
                problems.append(f'{tag} day {day}: no successful attempt but recorded')
            # 8) raw messages 里 user prompt 是同一份 payload
            raw_msgs = rec.get('raw_messages') or []
            uhit = False
            for m in raw_msgs:
                for p in (m.get('parts') or []):
                    c = p.get('content')
                    if isinstance(c, str) and c == raw:
                        uhit = True
            if not uhit:
                problems.append(f'{tag} day {day}: raw_messages does not contain exact payload as a message part')

            # 独立记忆/决策日志推进（order scheduling）
            if rec.get('valid') and rec.get('target'):
                target = rec['target']
                # 交叉核对 orders 文件
                neworders = [o for o in orders if o.get('call_id') == rec.get('call_id')]
                if len(neworders) != len(rec.get('orders') or []):
                    problems.append(f'{tag} day {day}: orders.jsonl count != decision orders')
                if target:
                    from zhiheng.broker import compute_orders
                    res = compute_orders(target, dict(cash=cash, positions=pos, prices=prices, equity=equity),
                                         fee=FEE, step=1e-6, min_notional=10.0)
                    if len(res['orders']) != len(rec.get('orders') or []):
                        problems.append(f'{tag} day {day}: recomputed orders count mismatch')
                    for o in res['orders']:
                        oo = dict(o)
                        if not any(x.get('symbol') == o['symbol'] and x.get('side') == o['side']
                                   and approx(x.get('qty'), o['qty'], 1e-9) for x in (rec.get('orders') or [])):
                            problems.append(f'{tag} day {day}: recomputed order missing {o}')
                    replay_decisions_log.append(dict(day=day, date=date, action='publish', target=target,
                                                     why_better=rec.get('why_better') or '',
                                                     reason=rec.get('reason') or '',
                                                     rejudge_if=rec.get('rejudge_if') or '',
                                                     equity=equity))
                    # schedule recomputed orders (use stored order_id linkage by index)
                    stored = rec.get('orders') or []
                    if len(stored) == len(res['orders']) and all(
                            x['symbol'] == y['symbol'] and x['side'] == y['side'] and approx(x['qty'], y['qty'], 1e-9)
                            for x, y in zip(stored, res['orders'])):
                        to_sched = []
                        for i, o in enumerate(res['orders']):
                            oo = dict(o)
                            oo['order_id'] = stored[i].get('order_id') or f"{rec.get('call_id')}-{i}"
                            to_sched.append(oo)
                        if to_sched:
                            pending.append(dict(due_day=day + 1, plan_day=day, orders=to_sched))
            decision_checks.append(dict(day=day, date=date, seq=seq, account_ok=acct_in_payload == acct,
                                        equity=equity, cash=round(cash, 2), revision=ctx.get('revision'),
                                        valid=bool(rec.get('valid')),
                                        target_n=len(rec.get('target') or []),
                                        S=len(S), W=W,
                                        evidence=len(ev), evidence_dropped=rec.get('evidence_dropped'),
                                        account_equals_A=same_acct, memory_equals_A=same_mem,
                                        usage=(rec.get('usage') or {}),
                                        attempts=len(rec.get('attempts') or [])))

    # fills.jsonl 独立回放对比（按天/序号）
    fl_key = lambda r: (r['day'], r.get('order_id'), r['symbol'], r['side'])
    rec_fills_sorted = sorted(fills, key=fl_key)
    replay_fills_sorted = sorted(replay_fills, key=fl_key)
    if len(rec_fills_sorted) != len(replay_fills_sorted):
        problems.append(f'{tag}: fills count {len(rec_fills_sorted)} != replay {len(replay_fills_sorted)}')
    else:
        for rf, rp in zip(rec_fills_sorted, replay_fills_sorted):
            if rf['day'] != rp['day'] or rf['symbol'] != rp['symbol'] or rf['side'] != rp['side'] \
                    or not approx(rf['qty'], rp['qty'], 1e-9) or not approx(rf['price'], rp['price'], 1e-9) \
                    or not approx(rf['fee'], rp['fee'], 1e-4):
                problems.append(f'{tag}: fill mismatch {rf} vs {rp}')
                break
    # 每个成交都挂到决策订单
    order_ids = {o['order_id'] for o in orders}
    for f in fills:
        if f.get('order_id') not in order_ids:
            problems.append(f'{tag}: fill without order link: {f}')
    # summary / progress 是否完整
    summary = json.loads((wd / 'summary.json').read_text()) if (wd / 'summary.json').exists() else {}
    # usage totals
    usage_tot = {}
    for r in decisions:
        for k, v in (r.get('usage') or {}).items():
            if isinstance(v, (int, float)):
                usage_tot[k] = usage_tot.get(k, 0) + v
    return dict(window=tag, decision_days_done=len(decisions), decision_days_total=len(dec_days),
                market_days_done=len(daily), market_days_total=len(days),
                decisions=decision_checks, problems=problems,
                fills_checked=len(fills), orders_checked=len(orders),
                calls_logged=len(calls), usage_total=usage_tot,
                summary=summary)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--windows', default='W1,W2')
    ap.add_argument('--tag', default='smoke')
    args = ap.parse_args()
    tags = [x.strip().upper() for x in args.windows.split(',') if x.strip()]
    results = [verify_window(t) for t in tags]
    all_problems = [p for r in results for p in r['problems']]
    out = dict(tag=args.tag, results=results, all_problems=all_problems,
               ok=not all_problems)
    (OUT / f'verification_{args.tag}.json').write_text(json.dumps(out, ensure_ascii=False, indent=1))
    lines = [f'# R5-Fix 阶段二验收（{args.tag}）', '',
             f'- 结果：{"全部通过" if out["ok"] else "存在失败项"}（problems={len(all_problems)}）']
    for r in results:
        lines += ['', f'## {r["window"]}：决策日 {r["decision_days_done"]}/{r["decision_days_total"]}，市场日 {r["market_days_done"]}/{r["market_days_total"]}',
                  f'- 成交 {r["fills_checked"]}，订单 {r["orders_checked"]}，calls 日志 {r["calls_logged"]}',
                  f'- usage 合计：{json.dumps(r["usage_total"], ensure_ascii=False)}',
                  '', '| 决策日 | seq | 有效 | 目标数 | S | W | 证据 | payload账户=D账本 | 账户≠A | 记忆≠A | 输出token |',
                  '|---|---|---|---|---|---|---|---|---|---|---|']
        for d in r['decisions']:
            lines.append(f"| {d['day']} | {d['seq']} | {d['valid']} | {d['target_n']} | {d['S']} | {d['W']} | {d['evidence']} | {d['account_ok']} | {not d['account_equals_A']} | {not d['memory_equals_A']} | {d['usage'].get('output_tokens')} |")
    if all_problems:
        lines += ['', '## 问题', ''] + [f'- {p}' for p in all_problems[:80]]
    (OUT / f'verification_{args.tag}.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps(dict(ok=out['ok'], problems=all_problems[:20], results=[dict(window=r['window'],
                 decisions=r['decision_days_done'], days=r['market_days_done'],
                 problems=len(r['problems']), usage=r['usage_total']) for r in results]),
                 ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
