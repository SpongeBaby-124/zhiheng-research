#!/usr/bin/env python3
"""R5-Fix 阶段二：仅 W1/W2 的 D 组重新决策（真实模型调用，逐日串行、窗口间并发）。

- 冻结条件：原 A 的 S/W/决策日（来自 A run 的 d_decisions.jsonl），原 model
  deepseek-v4.1-flash-1214 @ maas 端点，原 prompt weight_v1.txt，budget 400000（同 A），
  scenario round2 seed=11，fee 0.1% 单边，init_cash 100000，次日收盘成交。
- D 的账户/记忆完全由 D 自己逐日推进（r5_fix 的中立化 + D 自己的 state）。
- 每窗口先跑前 N 个决策日（--limit-decisions 3），记录后可直接重跑同命令续跑，
  已记录的决策日不会再调用模型（按记录回放，只对未记录决策日调用）。
- 完整保留：模型输入 payload、输出、raw messages、usage、evidence ids、决策前账户、
  memory 摘要、订单、成交、费用、attempt 记录、模型版本、实际调用次数。
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import r5_fix as fx  # noqa: E402
from r5_experiment import assignment_block, validate_d, DEV_TOL  # noqa: E402
from zhiheng.broker import compute_orders  # noqa: E402
from zhiheng.llm import make_agent  # noqa: E402

RUNS = ROOT / 'runs'
OUT = RUNS / 'r5_fix' / 'phase2'
MODEL = 'deepseek-v4.1-flash-1214'
BASE_URL = 'https://maas-api.antdigital.com/v1'
PROMPT = ROOT / 'zhiheng' / 'prompts' / 'weight_v1.txt'
FEE = 0.001
MIN_NOTIONAL = 10.0
QTY_STEP = 1e-6
WINDOWS = {
    'W1': dict(tag='w1', run='truman_r5a_w1_20261221_205751'),
    'W2': dict(tag='w2', run='truman_r5a_w2_20261221_205751'),
}


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def atomic_write(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)


def append_line(path: Path, obj):
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + '\n')
        fh.flush()
        os.fsync(fh.fileno())


def load_old_d(run_dir: Path):
    rows = [json.loads(l) for l in (run_dir / 'd_decisions.jsonl').read_text().splitlines() if l.strip()]
    valid = {r['day']: r for r in rows if r.get('valid') and r.get('target')}
    return rows, valid


def artifact(res):
    import dataclasses
    out = {}
    o = res.output
    try:
        if dataclasses.is_dataclass(o):
            out['output'] = dataclasses.asdict(o)
        elif hasattr(o, 'model_dump'):
            out['output'] = o.model_dump(mode='json')
        else:
            out['output'] = o
    except Exception:
        out['output'] = None
    try:
        raw = res.new_messages_json()
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode('utf-8')
        out['raw_messages'] = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        try:
            raw = res.new_messages_json()
            out['raw_messages_raw'] = raw.decode('utf-8', 'replace') if isinstance(raw, (bytes, bytearray)) else str(raw)
        except Exception:
            out['raw_messages_error'] = f'{type(e).__name__}: {e}'
    try:
        u = res.usage
        out['usage'] = {k: getattr(u, k) for k in dir(u) if not k.startswith('_') and isinstance(getattr(u, k, None), (int, float))}
    except Exception:
        out['usage'] = None
    return out


def transport_retries(agent):
    try:
        tr = agent.model._provider.client._client._transport
        return getattr(tr, 'retries', None)
    except Exception:
        return None


async def run_window(tag: str, *, limit_decisions: int = 0, max_attempts: int = 3):
    cfg = WINDOWS[tag]
    run_dir = RUNS / cfg['run']
    wd = OUT / tag.lower()
    wd.mkdir(parents=True, exist_ok=True)
    instr = PROMPT.read_text(encoding='utf-8')
    prompt_sha = sha256(instr)
    a = fx.load_a(run_dir)
    accounts = a['accounts']
    days = sorted(accounts)
    if not days:
        raise ValueError('no ACCOUNT days')
    start_day = days[0]
    any_ctx = a['rounds'].get(start_day) or next(iter(a['rounds'].values()))
    universe = list((any_ctx.get('mandate') or {}).get('universe') or [])
    closes = {sym: {d: float(accounts[d]['prices'][sym]) for d in days
                    if (accounts[d].get('prices') or {}).get(sym) is not None}
              for sym in universe}
    closes = {k: v for k, v in closes.items() if v}
    init_cash = float(a['summary'].get('init_cash') or 100000.0)
    old_rows, old_valid = load_old_d(run_dir)
    dec_days = sorted(old_valid)
    old_by_day = {r['day']: r for r in old_rows}

    dec_path = wd / 'decisions.jsonl'
    recorded = {}
    if dec_path.exists():
        for l in dec_path.read_text().splitlines():
            if l.strip():
                r = json.loads(l)
                recorded[r['day']] = r

    config = dict(window=tag, tag=tag.lower(), run_dir=str(run_dir), model=MODEL, base_url=BASE_URL,
                  prompt='weight_v1', prompt_sha256=prompt_sha, budget=400000,
                  scenario='scenarios/round2.json seed=11', fee_one_side=FEE,
                  min_notional=MIN_NOTIONAL, qty_step=QTY_STEP, init_cash=init_cash,
                  start_day=start_day, days=len(days), decision_days=len(dec_days),
                  decision_day_source='A run d_decisions.jsonl (valid publish rows)',
                  created_at=now(), runner='scripts/r5_fix_phase2.py')
    atomic_write(wd / 'config.json', json.dumps(config, ensure_ascii=False, indent=1))
    atomic_write(wd / 'prompt.txt', instr)

    # 只有存在未记录决策日且还有额度时才创建 agent
    need_agent = any(d not in recorded for d in dec_days)
    agent = make_agent(MODEL, base_url=BASE_URL, instructions=instr) if need_agent else None

    calls_path = wd / 'calls.jsonl'
    state = dict(cash=init_cash, pos={})
    pending = []
    fills_log, daily_log, decisions_log, orders_log = [], [], [], []
    new_count = 0
    halted = None
    stop_after = limit_decisions if limit_decisions else None

    def save_views():
        atomic_write(wd / 'daily.jsonl',
                     ''.join(json.dumps(dict(day=x['day'], date=x['date'], equity=x['equity'],
                                             cash=x['cash'], positions=x['positions']),
                                        ensure_ascii=False) + '\n' for x in daily_log))
        atomic_write(wd / 'fills.jsonl',
                     ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in fills_log))
        atomic_write(wd / 'orders.jsonl',
                     ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in orders_log))
        atomic_write(wd / 'progress.json',
                     json.dumps(dict(window=tag, updated_at=now(), day=days[len(daily_log) - 1] if daily_log else None,
                                     market_days_done=len(daily_log), market_days_total=len(days),
                                     decisions_done=len(recorded), decision_days_total=len(dec_days),
                                     equity=daily_log[-1]['equity'] if daily_log else init_cash,
                                     halted=halted), ensure_ascii=False, indent=1))

    cash = init_cash
    pos = {}
    for day in days:
        # 达到本次 limit 后：在进入下一个未记录决策日之前停止（不要先结算该天的挂单）
        if day in old_valid and day not in recorded and stop_after is not None and len(recorded) >= stop_after:
            break
        date = fx._date_of(day)
        prices = {k: float(v) for k, v in (accounts[day].get('prices') or {}).items()}

        # 1) 结算昨日到期挂单（当日收盘价，0.1% 单边费）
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
                        import math
                        q = math.floor(cash / (px * (1 + FEE)) * 1e6) / 1e6
                    if q <= 0:
                        continue
                    f = q * px * FEE
                    cash -= q * px + f
                    pos[s] = round(pos.get(s, 0.0) + q, 8)
                fills_log.append(dict(day=day, date=date, symbol=s, side=o['side'], qty=q, price=px,
                                      fee=round(f, 4), plan_day=ob.get('plan_day'),
                                      order_id=o.get('order_id'), due_day=ob['due_day']))
            pending.remove(ob)

        # 2) 收盘盯市 + D 账户快照
        equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
        acct = dict(cash=float(cash), positions=dict(pos), prices=prices, equity=equity,
                    open_orders=[dict(symbol=o['symbol'], side=o['side'], qty=o['qty'],
                                      due_day=x['due_day'], order_id=o.get('order_id'))
                                 for x in pending for o in x['orders']],
                    as_of=(day + 1) * 24)

        # 3) 决策日
        if day in old_valid:
            seq = dec_days.index(day) + 1
            row_old = old_valid[day]
            S, W = list(row_old['S']), float(row_old['W'])
            rec = recorded.get(day)
            if rec is None:
                if stop_after is not None and len(recorded) >= stop_after:
                    break
                base = a['rounds'].get(day)
                if base is None:
                    raise KeyError(f'missing A ROUND ctx for decision day {day}')
                nctx, st = fx.neutralize_context(base)
                mem = fx.build_memory(day=day, date=date, equity=equity, cash=cash, positions=pos,
                                      prices=prices, daily_log=daily_log, decisions_log=decisions_log,
                                      fills_log=fills_log, init_cash=init_cash, start_day=start_day,
                                      closes=closes,
                                      news_archive=(base.get('memory') or {}).get('news_archive') or [])
                ctx = fx.build_d_context(neutral_ctx=nctx, account=acct, memory=mem, revision=seq)
                ctx['weighting_assignment'] = assignment_block(S, W)
                payload = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
                live = {f['id'] for f in (ctx.get('evidence') or [])}
                call_id = f'{tag.lower()}-{day}'
                attempts = []
                result = None
                started_at = now()
                t0 = time.time()
                r0 = transport_retries(agent) if agent else None
                last_err = None
                for ai in range(1, max_attempts + 1):
                    a0 = time.time()
                    ta = now()
                    try:
                        result = await asyncio.wait_for(agent.run(payload), timeout=900)
                        r1 = transport_retries(agent) if agent else None
                        att = dict(call_id=call_id, day=day, attempt=ai, ok=True, started_at=ta,
                                   finished_at=now(), duration_s=round(time.time() - a0, 2),
                                   transport_retries_delta=(None if (r0 is None or r1 is None) else r1 - r0))
                        attempts.append(att)
                        append_line(calls_path, att)
                        break
                    except Exception as e:  # noqa: BLE001
                        last_err = e
                        r1 = transport_retries(agent) if agent else None
                        transient = any(k in f'{type(e).__name__} {e}'.lower()
                                        for k in ('timeout', 'connection', 'rate', '429', '500', '502', '503', '504'))
                        att = dict(call_id=call_id, day=day, attempt=ai, ok=False, started_at=ta,
                                   finished_at=now(), duration_s=round(time.time() - a0, 2),
                                   error=f'{type(e).__name__}: {str(e)[:1000]}', transient=transient,
                                   transport_retries_delta=(None if (r0 is None or r1 is None) else r1 - r0))
                        attempts.append(att)
                        append_line(calls_path, att)
                        if not transient or ai >= max_attempts:
                            break
                        await asyncio.sleep(15 * ai)

                if result is None:
                    # 传输层失败：该决策日不落为有效决策，立即停止本窗口等待人工检查
                    rec = dict(call_id=call_id, window=tag, day=day, date=date, decision_index=seq,
                               S=S, n=len(S), W=round(W, 6), valid=False, target=None,
                               errors=[f'exception:{type(last_err).__name__}:{str(last_err)[:500]}'],
                               failed=True, attempts=attempts, input_payload_sha256=sha256(payload),
                               input_payload=payload, started_at=started_at, finished_at=now(),
                               duration_s=round(time.time() - t0, 2), model=MODEL, base_url=BASE_URL,
                               prompt_sha256=prompt_sha, account_before=acct)
                    recorded[day] = rec
                    append_line(dec_path, rec)
                    halted = f'decision {day} failed after {len(attempts)} attempts: {last_err}'
                    atomic_write(wd / 'halt.json', json.dumps(dict(day=day, error=halted, at=now()), ensure_ascii=False))
                    break
                out = result.output
                v = validate_d(out, S, W)
                art = artifact(result)
                ev = list(getattr(out, 'evidence', []) or [])
                rec = dict(call_id=call_id, window=tag, day=day, date=date, decision_index=seq,
                           S=S, n=len(S), W=round(W, 6), valid=v['valid'], errors=v['errors'],
                           evidence_ids=ev,
                           evidence_dropped=sum(1 for x in ev if x not in live),
                           why_better=(getattr(out, 'why_better', '') or '')[:2000],
                           rejudge_if=(getattr(out, 'rejudge_if', '') or '')[:2000],
                           reason=(getattr(out, 'reason', '') or '')[:1000],
                           input_payload=payload, input_payload_sha256=sha256(payload),
                           raw_output=art.get('output'), raw_messages=art.get('raw_messages'),
                           raw_messages_raw=art.get('raw_messages_raw'),
                           usage=art.get('usage'), attempts=attempts,
                           started_at=started_at, finished_at=now(), duration_s=round(time.time() - t0, 2),
                           model=MODEL, base_url=BASE_URL, prompt_sha256=prompt_sha,
                           account_before=acct,
                           memory_summary=dict(equity=mem.get('equity'), cash_pct=mem.get('cash_pct'),
                                               positions=mem.get('positions'), peak_equity=mem.get('peak_equity'),
                                               drawdown_pct=mem.get('drawdown_pct'),
                                               revision=seq, n_recent_fills=len(mem.get('fills_recent') or []),
                                               n_recent_decisions=len(mem.get('decisions_recent') or []),
                                               sha256=sha256(json.dumps(mem, ensure_ascii=False, sort_keys=True))))
                if v['valid']:
                    tw = {t['symbol']: t['weight'] for t in v['target']}
                    eq = W / len(S)
                    rec.update(target=v['target'], scaled=v['scaled'],
                               max_dev_from_equal=round(max(abs(tw[s] - eq) for s in S), 6),
                               deviates_from_equal=round(max(abs(tw[s] - eq) for s in S), 6) >= DEV_TOL,
                               target_sum=round(sum(tw.values()), 6))
                else:
                    rec.update(target=None, raw_weights=v.get('raw'), target_sum=None,
                               max_dev_from_equal=None, deviates_from_equal=None)
                recorded[day] = rec
                append_line(dec_path, rec)
                new_count += 1
            # use record (new or recorded) for state/replay
            target = rec.get('target') if rec.get('valid') else None
            orders_created = []
            if target:
                res = compute_orders(target, dict(cash=cash, positions=dict(pos), prices=prices, equity=equity),
                                     fee=FEE, step=QTY_STEP, min_notional=MIN_NOTIONAL)
                if res['orders']:
                    for i, o in enumerate(res['orders']):
                        oo = dict(o)
                        oo['order_id'] = f"{rec.get('call_id', f'{tag.lower()}-{day}')}-{i}"
                        oo['plan_day'] = day
                        orders_created.append(oo)
                    pending.append(dict(due_day=day + 1, plan_day=day, orders=orders_created))
                    for o in orders_created:
                        orders_log.append(dict(day=day, date=date, call_id=rec.get('call_id'),
                                               order_id=o['order_id'], plan_day=day, due_day=day + 1,
                                               symbol=o['symbol'], side=o['side'], qty=o['qty'],
                                               est_price=o.get('est_price'), est_notional=o.get('est_notional'),
                                               est_fee=o.get('est_fee')))
                # record order linkage on decision (only if not already stored)
                if 'orders' not in rec:
                    rec['orders'] = [{k: o.get(k) for k in ('order_id', 'symbol', 'side', 'qty', 'est_price',
                                                             'est_notional', 'est_fee')} for o in orders_created]
                    rec['orders_result'] = {k: res.get(k) for k in ('cash_after', 'fee_total', 'equity', 'errors')}
                    atomic_write(dec_path, ''.join(json.dumps(recorded[d], ensure_ascii=False) + '\n'
                                                   for d in sorted(recorded)))
                decisions_log.append(dict(day=day, date=date, action='publish', target=target,
                                          why_better=rec.get('why_better') or '',
                                          reason=rec.get('reason') or '',
                                          rejudge_if=rec.get('rejudge_if') or '',
                                          equity=equity))
            else:
                if rec.get('orders') is None:
                    rec['orders'] = []
                    rec['orders_result'] = None
            if rec.get('failed'):
                atomic_write(wd / 'progress.json', json.dumps(dict(window=tag, updated_at=now(), day=day,
                                                                    halted=halted), ensure_ascii=False))
                break

        # 4) 日账
        daily_log.append(dict(day=day, date=date, equity=equity, cash=round(cash, 2), positions=dict(pos)))
        save_views()

    # 写回完整 decisions（按 day 排序），并写 summary
    ordered = [recorded[d] for d in sorted(recorded)]
    if ordered:
        atomic_write(dec_path, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in ordered))
    save_views()
    eqs = [x['equity'] for x in daily_log]
    summary = dict(window=tag, run_dir=str(run_dir), model=MODEL, base_url=BASE_URL,
                   prompt_sha256=prompt_sha, init_cash=init_cash,
                   market_days_done=len(daily_log), market_days_total=len(days),
                   decision_days_done=len(recorded), decision_days_total=len(dec_days),
                   final_equity=(eqs[-1] if eqs else init_cash),
                   total_pct=round((eqs[-1] / init_cash - 1) * 100, 2) if eqs else 0.0,
                   fees=round(sum(f['fee'] for f in fills_log), 4), trades=len(fills_log),
                   halted=halted, complete=(len(recorded) == len(dec_days) and halted is None),
                   updated_at=now(), new_model_calls_this_invocation=new_count,
                   calls_log=sum(1 for _ in open(calls_path)) if calls_path.exists() else 0)
    atomic_write(wd / 'summary.json', json.dumps(summary, ensure_ascii=False, indent=1))
    print(json.dumps(dict(window=tag, done=len(recorded), total=len(dec_days),
                          market_days=len(daily_log), new_calls=new_count,
                          final_equity=summary['final_equity'], halted=halted,
                          complete=summary['complete']), ensure_ascii=False), flush=True)
    return summary


async def main_async(args):
    tags = [x.strip().upper() for x in args.windows.split(',') if x.strip()]
    OUT.mkdir(parents=True, exist_ok=True)
    results = await asyncio.gather(*[run_window(t, limit_decisions=args.limit_decisions,
                                                max_attempts=args.max_attempts) for t in tags],
                                   return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            print('WINDOW FAILED:', type(r).__name__, r, flush=True)
    print(json.dumps([r if not isinstance(r, BaseException) else dict(error=f'{type(r).__name__}: {r}')
                      for r in results], ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--windows', default='W1,W2')
    ap.add_argument('--limit-decisions', type=int, default=0,
                    help='每个窗口总共最多运行多少个决策日（0=全部）；已记录的不会重复调用')
    ap.add_argument('--max-attempts', type=int, default=3)
    args = ap.parse_args()
    asyncio.run(main_async(args))


if __name__ == '__main__':
    main()
