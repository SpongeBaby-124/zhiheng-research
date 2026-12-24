"""R5 four-group experiment: replay B/C/D on a finished A run (prereg_r5.md).

A = original AI run (ledger). B = same S/W, equal weights. C = 7d-return top-n, equal weights.
D = same S/W, weights re-decided by the weighting prompt (one call per valid rebalance day).

D 组是「逐日串行闭环」：每天先结算 D 组自己的挂单，再把 D 组自己的账户/记忆喂给模型，
模型的决策立刻在 D 组账户里生成次日订单。因此「决策看到的持仓」与「实际执行的持仓」始终是同一份，
也不会读到 A 组的账户、成交或决策历史。

Usage:
  python scripts/r5_experiment.py report runs/truman_r5a_w1_<ts>   # B/C/D replay + table
  python scripts/r5_experiment.py d runs/truman_r5a_w1_<ts>        # calls model for D (writes d_decisions.jsonl)
  python scripts/r5_experiment.py report runs/truman_r5a_w1_<ts> --d-file runs/.../d_decisions.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from zhiheng.broker import compute_orders  # noqa: E402

FEE = 0.001
MIN_WEIGHT = 1e-4
SUM_TOL = 0.002
DEV_TOL = 1e-3  # |w - W/n| >= 0.001 counts as an active deviation from equal weight


def _date_of(d):
    return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')


def live_ret7d(facts, tick):
    """tick 时刻有效的 ret7d：已可用、未被更正覆盖、未过期，按标的取最新一条。"""
    known = [f for f in facts if f['available'] <= tick]
    replaced = {f['replaces'] for f in known if f.get('replaces')}
    out = {}
    for f in sorted(known, key=lambda f: (f['available'], f['id'])):
        if f['id'] in replaced:
            continue
        if f.get('expires') is not None and tick >= f['expires']:
            continue
        out[f['subject']] = float(f['value'])
    return out


def load_run(run_dir: Path):
    universe, acct, ret7d, contexts = None, {}, [], {}
    summary_p = run_dir / 'summary.json'
    summary = json.loads(summary_p.read_text(encoding='utf-8')) if summary_p.exists() else {}
    init_cash = float(summary.get('init_cash') or 1000.0)
    with open(run_dir / 'ledger.jsonl', encoding='utf-8') as fh:
        for line in fh:
            e = json.loads(line)
            k, d = e['kind'], e['data']
            if k == 'OPEN':
                universe = list(d['cfg']['universe'])
            elif k == 'UNIVERSE':
                universe = list(d['universe'])
            elif k == 'ACCOUNT':
                acct[d['as_of'] // 24 - 1] = d
            elif k == 'FACT' and d.get('metric') == 'ret7d_closed':
                ret7d.append(dict(id=d['id'], subject=d['subject'], value=d['value'],
                                  available=d['available'], expires=d.get('expires'),
                                  replaces=d.get('replaces')))
            elif k == 'ROUND':
                dec = d.get('decision') or {}
                ctx = d.get('context') or {}
                if (dec.get('action') == 'publish' and dec.get('target') is not None
                        and not dec.get('rejected') and ctx.get('as_of')):
                    contexts[ctx['as_of'] // 24 - 1] = dict(decision=dec, context=ctx)
    targets = {}
    with open(run_dir / 'decisions.jsonl', encoding='utf-8') as fh:
        for line in fh:
            r = json.loads(line)
            if r.get('rejected'):
                continue   # 被引擎拒收的决策没有执行过，不能进对照
            if r.get('action') == 'publish' and r.get('target') is not None:
                targets[r['day']] = r['target']
    return dict(universe=universe, acct=acct, ret7d=ret7d, targets=targets, contexts=contexts,
                init_cash=init_cash, summary=summary)


def rank_top(universe, r7, n):
    cand = sorted(((s, r7[s]) for s in universe if s in r7), key=lambda x: (-x[1], x[0]))
    return [s for s, _ in cand[:n]]


def transform(mode, universe, ret7d, day, tg):
    n = len(tg)
    if n == 0:
        return []
    W = sum(float(t['weight']) for t in tg)
    if mode == 'ai':
        return [dict(symbol=t['symbol'], weight=float(t['weight'])) for t in tg]
    if mode == 'ai_eq':
        return [dict(symbol=t['symbol'], weight=W / n) for t in tg]
    if mode == 'rank_eq':
        tick = (day + 1) * 24
        syms = rank_top(universe, live_ret7d(ret7d, tick), n)
        if not syms:
            return []
        # 当可用标的数 m < n 时按 len(syms) 均分，保持 C 组总仓位严格等于 W
        return [dict(symbol=s, weight=min(1.0, W / len(syms))) for s in syms]
    raise ValueError(mode)


# ---------------- 单账户状态机（replay 与 run_d 共用，保证决策账户 === 执行账户） ----------------

class SimAccount:
    def __init__(self, init_cash):
        self.init_cash = float(init_cash)
        self.cash = float(init_cash)
        self.pos = {}
        self.pending = []
        self.fees = 0.0
        self.trades = 0
        self.fills = []
        self.daily = []
        self.peak = float(init_cash)

    def settle(self, d, prices):
        """结算今天到期的挂单（按当日收盘价成交，缺价日顺延挂单，计 0.1% 手续费）。"""
        for ob in [x for x in self.pending if x['due_day'] == d]:
            carry = []
            for o in ob['orders']:
                s = o['symbol']
                if s not in prices or prices[s] <= 0:
                    carry.append(dict(o))
                    continue
                px = prices[s]
                q = o['qty']
                if q <= 0:
                    continue
                if o['side'] == 'sell':
                    q = min(q, self.pos.get(s, 0.0))
                    if q <= 0:
                        continue
                    f = q * px * FEE
                    self.fees += f
                    self.trades += 1
                    self.cash += q * px - f
                    self.pos[s] = round(self.pos.get(s, 0.0) - q, 8)
                    if self.pos[s] <= 1e-9:
                        self.pos.pop(s, None)
                else:
                    if q * px * (1 + FEE) > self.cash:
                        q = math.floor(self.cash / (px * (1 + FEE)) * 1e6) / 1e6
                    if q <= 0:
                        continue
                    f = q * px * FEE
                    self.fees += f
                    self.trades += 1
                    self.cash -= q * px + f
                    self.pos[s] = round(self.pos.get(s, 0.0) + q, 8)
                self.fills.append(dict(day=d, date=_date_of(d), symbol=s, side=o['side'], qty=q,
                                       price=px, fee=round(f, 4)))
            self.pending.remove(ob)
            if carry:
                self.pending.append(dict(due_day=d + 1, orders=carry))

    def equity(self, prices):
        return round(self.cash + sum(q * prices.get(s, 0.0) for s, q in self.pos.items()), 6)

    def snapshot(self, prices, as_of=None, equity=None):
        eq = self.equity(prices) if equity is None else equity
        opens = [dict(symbol=o['symbol'], side=o['side'], qty=o['qty'], due_day=x['due_day'])
                 for x in self.pending for o in x['orders']]
        return dict(cash=self.cash, positions=dict(self.pos), prices=dict(prices), equity=eq,
                    open_orders=opens, as_of=as_of)

    def queue_orders(self, d, orders):
        if orders:
            self.pending.append(dict(due_day=d + 1, orders=orders))

    def queue(self, d, target, prices, equity):
        res = compute_orders(target, self.snapshot(prices, equity=equity), fee=FEE)
        if not res.get('errors'):
            self.pending.clear()
            self.queue_orders(d, res['orders'])
        return res

    def mark(self, d, prices, equity):
        self.peak = max(self.peak, equity)
        self.daily.append(dict(day=d, date=_date_of(d), equity=equity, cash=round(self.cash, 2),
                               positions=dict(self.pos)))


def _write_jsonl_atomic(path: Path, rows: list[dict]) -> None:
    """原子写入 JSONL，防止长跑写盘中断导致文件半截损坏。"""
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    os.replace(tmp, path)


def replay(acct, targets, init_cash, observer=None):
    """按 A 组账本里的逐日行情回放一个目标序列。observer(day, snap, target, orders) 仅用于统计。"""
    acc = SimAccount(init_cash)
    broker_errors = []
    for d in sorted(acct):
        prices = {k: float(v) for k, v in (acct[d].get('prices') or {}).items()}
        acc.settle(d, prices)
        equity = acc.equity(prices)
        if d in targets:
            snap = acc.snapshot(prices, equity=equity)
            ord_res = acc.queue(d, targets[d], prices, equity)
            if ord_res.get('errors'):
                broker_errors.append(dict(day=d, errors=list(ord_res['errors'])))
            elif observer:
                observer(d, snap, targets[d], ord_res['orders'])
        acc.mark(d, prices, equity)
    peak, mdd = init_cash, 0.0
    for x in acc.daily:
        peak = max(peak, x['equity'])
        if peak > 0:
            mdd = min(mdd, x['equity'] / peak - 1)
    final = acc.daily[-1]['equity'] if acc.daily else init_cash
    return dict(final=round(final, 2), total_pct=round((final / init_cash - 1) * 100, 2),
                mdd_pct=round(mdd * 100, 2), fees=round(acc.fees, 2), trades=acc.trades,
                broker_errors=broker_errors, daily=acc.daily, fills=acc.fills)


def build_targets(ld, mode):
    return {d: transform(mode, ld['universe'], ld['ret7d'], d, tg) for d, tg in ld['targets'].items()}


# ---------------- D: weighting model calls ----------------

def assignment_block(S, W):
    return dict(symbols=list(S), n=len(S), total_weight=round(float(W), 6),
                constraints=('target 的标的集合必须与 symbols 完全一致（不新增、不删除、不用 0 或极小权重变相删除）；'
                             '每只权重 >= 0.0001 且 <= 1；权重之和 = total_weight（允许 ±0.002 舍入）；'
                             'action=publish；不派工单；evidence 只引用本轮已有 id。'))


def validate_d(out, S, W, *, live_evidence: set[str] | None = None):
    errs = []
    action = getattr(out, 'action', None)
    tg = getattr(out, 'target', None) or []
    if action != 'publish':
        errs.append(f'action={action}')
    if getattr(out, 'add', None) or getattr(out, 'cancel', None):
        errs.append('work_batch_not_allowed')
    why = getattr(out, 'why_better', None)
    if tg and (not isinstance(why, str) or not why.strip() or len(why) > 2000):
        errs.append('missing_why_better')
    if live_evidence is not None:
        ev = list(getattr(out, 'evidence', []) or [])
        if any(not isinstance(x, str) or x not in live_evidence for x in ev):
            errs.append('evidence_not_live_facts')
    pairs = []
    for t in tg:
        sym = getattr(t, 'symbol', None)
        w_raw = getattr(t, 'weight', None)
        if isinstance(w_raw, bool) or not isinstance(w_raw, (int, float)) or not math.isfinite(float(w_raw)):
            errs.append(f'non_finite_weight:{sym}')
            continue
        pairs.append((sym, float(w_raw)))
    syms = [s for s, _ in pairs]
    if len(set(syms)) != len(syms):
        errs.append('duplicate_symbol')
    if set(syms) != set(S):
        errs.append(f'symbol_mismatch extra={sorted(set(syms) - set(S))} missing={sorted(set(S) - set(syms))}')
    for s, w in pairs:
        if w < MIN_WEIGHT:
            errs.append(f'weight_below_{MIN_WEIGHT}:{s}={w:.6f}')
        if w > 1.0 + 1e-9:
            errs.append(f'weight_above_1:{s}={w:.6f}')
    total = sum(w for _, w in pairs)
    if not math.isfinite(total) or abs(total - W) > SUM_TOL:
        errs.append(f'sum_mismatch:{total:.4f}_vs_{W:.4f}')
    if errs:
        return dict(valid=False, errors=errs, raw=pairs)
    k = W / total if total > 0 else 1.0
    weights = [dict(symbol=s, weight=w * k) for s, w in pairs]
    if any(x['weight'] < MIN_WEIGHT - 1e-9 or x['weight'] > 1.0 + 1e-9 for x in weights):
        return dict(valid=False, errors=['scaled_weight_out_of_bounds'], raw=pairs)
    return dict(valid=True, errors=[], target=weights, scaled=abs(k - 1) > 1e-12)


def build_d_ctx(base_ctx, acc, prices, equity, hist, dec_recent):
    """用 D 组自己的账户与记忆覆盖 A 组的，并剥离 A 组 worker_report 与 jobs 防持仓/思路泄题。"""
    ctx = copy.deepcopy(base_ctx)
    ctx['account'] = acc.snapshot(prices, as_of=base_ctx.get('as_of'), equity=equity)
    ctx['previous'] = None
    ctx['jobs'] = []
    ctx['archived_jobs'] = 0
    if isinstance(ctx.get('evidence'), list):
        ctx['evidence'] = [f for f in ctx['evidence'] if f.get('metric') != 'worker_report']
        ctx['evidence_count'] = len(ctx['evidence'])
    mem = base_ctx.get('memory') or {}
    weights = {s: round(float(q) * prices.get(s, 0.0) / equity, 4)
               for s, q in acc.pos.items() if float(q) > 0 and prices.get(s, 0.0) > 0 and equity > 0}
    old_bench = dict(mem.get('bench') or {})
    bench = {}
    if 'ew_pct' in old_bench:
        your = round((equity / acc.init_cash - 1) * 100, 2)
        bench = dict(ew_pct=old_bench['ew_pct'], your_pct=your,
                     excess_vs_ew_pct=round(your - float(old_bench['ew_pct']), 2))
    # 不透出 btc_pct（匿名化后能反推出哪个代号是 BTC）
    peak = max(acc.peak, equity)
    ctx['memory'] = dict(
        day=mem.get('day'), date=mem.get('date'), equity=round(equity, 2), bench=bench,
        positions=weights,
        cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
        peak_equity=round(peak, 2),
        drawdown_pct=round(100.0 * (equity / peak - 1), 2) if peak else None,
        history=hist[-30:], decisions_recent=dec_recent[-8:],
        fills_recent=[dict(day=x['day'], symbol=x['symbol'], side=x['side'], qty=x['qty'], price=x['price'])
                      for x in acc.fills[-12:]],
        news_archive=mem.get('news_archive'), note=mem.get('note'))
    return ctx


async def run_d(run_dir: Path, *, model: str, base_url: str, concurrency: int = 1, limit: int = 0,
                out_name: str = 'd_decisions.jsonl', resume: bool = True):
    from zhiheng.llm import make_agent
    instr = (ROOT / 'zhiheng' / 'prompts' / 'weight_v1.txt').read_text(encoding='utf-8')
    agent = make_agent(model, base_url=base_url, instructions=instr)
    ld = load_run(run_dir)
    if concurrency != 1:
        print(f'注意：D 组为逐日串行闭环（决策账户必须等于执行账户），忽略 --concurrency={concurrency}', flush=True)
    acc = SimAccount(ld['init_cash'])
    rows, hist, dec_recent = [], [], []
    out_path = run_dir / out_name
    existing_by_day: dict[int, dict] = {}
    if resume and out_path.exists():
        for line in out_path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(r, dict) and isinstance(r.get('day'), int):
                existing_by_day[r['day']] = r
        if existing_by_day:
            print(f'断点续跑：从 {out_path.name} 载入 {len(existing_by_day)} 个已完成决策日', flush=True)
    done = 0
    for day in sorted(ld['acct']):
        if limit and done >= limit:
            break
        prices = {k: float(v) for k, v in (ld['acct'][day].get('prices') or {}).items()}
        acc.settle(day, prices)
        equity = acc.equity(prices)
        acc.mark(day, prices, equity)
        tg = ld['targets'].get(day)
        if tg is None:
            hist.append(dict(day=day, date=_date_of(day), equity=round(equity, 2),
                             cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
                             n_pos=len(acc.pos)))
            continue   # A 当天没有发布组合（wait），各组都不动
        done += 1
        if day in existing_by_day:
            # 严格按已落盘决策重放至闭环账户与记忆，跳过重复模型调用
            prev = existing_by_day[day]
            if not tg:
                acc.queue(day, [], prices, equity)
                dec_recent.append(dict(day=day, action='publish', target=[], why_better='', reason='A 组清仓，D 组同步清仓'))
            elif prev.get('valid') and prev.get('target') is not None:
                acc.queue(day, prev['target'], prices, equity)
                dec_recent.append(dict(day=day, action='publish', target=prev['target'],
                                       why_better=(prev.get('why_better') or '')[:300],
                                       reason=(prev.get('reason') or '')[:200]))
            rows.append(prev)
            hist.append(dict(day=day, date=_date_of(day), equity=round(equity, 2),
                             cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
                             n_pos=len(acc.pos)))
            continue
        rec = dict(day=day, date=_date_of(day), d_equity=equity)
        if not tg:
            # A 清仓：D 组同样清仓（不调模型），必须落单，否则只有 D 组继续扛着旧仓位
            ord_res = acc.queue(day, [], prices, equity)
            rec.update(S=[], n=0, W=0.0, valid=True, cleared=True,
                       errors=list(ord_res.get('errors') or []), target=[],
                       deviates_from_equal=False)
            rows.append(rec)
            dec_recent.append(dict(day=day, action='publish', target=[], why_better='', reason='A 组清仓，D 组同步清仓'))
            hist.append(dict(day=day, date=_date_of(day), equity=round(equity, 2),
                             cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
                             n_pos=len(acc.pos)))
            _write_jsonl_atomic(out_path, rows)
            continue
        entry = ld['contexts'].get(day)
        if not entry:
            rec.update(valid=False, errors=['no_context'], target=None)
            rows.append(rec)
            hist.append(dict(day=day, date=_date_of(day), equity=round(equity, 2),
                             cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
                             n_pos=len(acc.pos)))
            _write_jsonl_atomic(out_path, rows)
            continue
        S = [t['symbol'] for t in tg]
        W = sum(float(t['weight']) for t in tg)
        # 与 simworld.py 同口径：决策时 memory.history 不包含当日（决策后再 append）
        ctx_d = build_d_ctx(entry['context'], acc, prices, equity, hist, dec_recent)
        live = {f['id'] for f in (ctx_d.get('evidence') or [])}
        ctx_d['weighting_assignment'] = assignment_block(S, W)
        payload = json.dumps(ctx_d, ensure_ascii=False, sort_keys=True)
        rec.update(S=S, n=len(S), W=round(W, 6))
        try:
            out = (await asyncio.wait_for(agent.run(payload), 900)).output
            v = validate_d(out, S, W, live_evidence=live)
            ev = list(getattr(out, 'evidence', []) or [])
            rec.update(valid=v['valid'], errors=v['errors'],
                       evidence_dropped=sum(1 for x in ev if x not in live),
                       why_better=(getattr(out, 'why_better', '') or '')[:2000],
                       rejudge_if=(getattr(out, 'rejudge_if', '') or '')[:2000],
                       reason=(getattr(out, 'reason', '') or '')[:1000])
            if v['valid']:
                w = {t['symbol']: t['weight'] for t in v['target']}
                rec['target'] = v['target']
                rec['scaled'] = v['scaled']
                eq_w = W / len(S)
                rec['max_dev_from_equal'] = round(max(abs(w[s] - eq_w) for s in S), 6)
                rec['deviates_from_equal'] = rec['max_dev_from_equal'] >= DEV_TOL
                ord_res = acc.queue(day, v['target'], prices, equity)
                if ord_res.get('errors'):
                    rec['broker_errors'] = ord_res['errors']
                dec_recent.append(dict(day=day, action='publish', target=v['target'],
                                       why_better=rec['why_better'][:300], reason=rec['reason'][:200]))
            else:
                rec['target'] = None
                rec['raw_weights'] = v.get('raw')
        except Exception as e:  # network / parse failure counts as an invalid D output
            rec.update(valid=False, errors=[f'exception:{type(e).__name__}:{str(e)[:200]}'], target=None)
        rows.append(rec)
        hist.append(dict(day=day, date=_date_of(day), equity=round(equity, 2),
                         cash_pct=round(100.0 * acc.cash / equity, 1) if equity else None,
                         n_pos=len(acc.pos)))
        # 逐日原子增量落盘，防止长跑中断丢失已完成调用或写坏文件
        _write_jsonl_atomic(out_path, rows)
        print(json.dumps(dict(day=rec['day'], valid=rec.get('valid'), dev=rec.get('deviates_from_equal'),
                              errors=(rec.get('errors') or [])[:2]), ensure_ascii=False), flush=True)
    rows.sort(key=lambda r: r['day'])
    _write_jsonl_atomic(out_path, rows)
    print('wrote', out_path, len(rows))
    return rows


# ---------------- report ----------------

def build_report(run_dir: Path, d_file: Path | None = None):
    ld = load_run(run_dir)
    init_cash = ld['init_cash']
    targets = {
        'A': build_targets(ld, 'ai'),
        'B': build_targets(ld, 'ai_eq'),
        'C': build_targets(ld, 'rank_eq'),
    }
    d_rows, d_valid, d_dev, d_dev_diff_orders = [], 0, 0, 0
    if d_file and d_file.exists():
        d_rows = [json.loads(x) for x in d_file.read_text(encoding='utf-8').splitlines() if x.strip()]
        # target == [] 是有效的清仓决策，不能用真假值过滤掉
        targets['D'] = {r['day']: r['target'] for r in d_rows if r.get('valid') and r.get('target') is not None}
    d_by_day = {r['day']: r for r in d_rows}

    def d_observer(day, snap, target, orders):
        nonlocal d_dev_diff_orders
        r = d_by_day.get(day)
        if r and r.get('valid') and r.get('deviates_from_equal') and r.get('S'):
            eq_t = [dict(symbol=s, weight=r['W'] / r['n']) for s in r['S']]
            o_eq = compute_orders(eq_t, snap, fee=FEE)['orders']
            if orders != o_eq:
                d_dev_diff_orders += 1

    res = {}
    for g, t in targets.items():
        res[g] = replay(ld['acct'], t, init_cash, observer=(d_observer if g == 'D' else None))
        res[g]['targets'] = {str(k): v for k, v in t.items()}
    if 'D' in targets:
        d_valid = sum(1 for r in d_rows if r.get('valid'))
        d_dev = sum(1 for r in d_rows if r.get('valid') and r.get('deviates_from_equal'))

    # 一致性校验：run_d 逐日记录的 D 组权益必须与重放结果完全一致，且覆盖全部 A 组发布日
    d_replay_check = None
    if 'D' in res:
        replay_eq = {x['day']: x['equity'] for x in res['D']['daily']}
        diffs = [abs(float(r['d_equity']) - replay_eq[r['day']]) for r in d_rows
                 if r.get('d_equity') is not None and r['day'] in replay_eq]
        max_diff = max(diffs) if diffs else None
        expected_days = set(ld['targets'].keys())
        covered_days = {r['day'] for r in d_rows}
        missing_days = sorted(expected_days - covered_days)
        d_replay_check = dict(checked=len(diffs), max_abs_diff=max_diff,
                              missing_days=missing_days,
                              ok=(max_diff is not None and max_diff < 1e-4 and not missing_days))

    rows = []
    for g in ('A', 'B', 'C', 'D'):
        if g not in res:
            continue
        r = res[g]
        rows.append(dict(group=g, final_equity=r['final'], total_pct=r['total_pct'],
                         max_drawdown_pct=r['mdd_pct'], fees=r['fees'], trades=r['trades'],
                         illegal=(sum(1 for x in d_rows if not x.get('valid')) if g == 'D' else 0)))
    by = {r['group']: r['final_equity'] for r in rows}
    diffs_out = {}
    if {'D', 'B'} <= set(by):
        diffs_out['D_minus_B'] = round(by['D'] - by['B'], 2)
    if {'D', 'A'} <= set(by):
        diffs_out['D_minus_A'] = round(by['D'] - by['A'], 2)
    if {'B', 'C'} <= set(by):
        diffs_out['B_minus_C'] = round(by['B'] - by['C'], 2)
    rep = dict(run=str(run_dir), init_cash=init_cash, rows=rows, diffs=diffs_out,
               d_stats=dict(valid=d_valid, invalid=sum(1 for x in d_rows if not x.get('valid')),
                            deviates_from_equal=d_dev, deviates_with_different_orders=d_dev_diff_orders),
               d_replay_check=d_replay_check,
               replay_check=dict(summary_final=ld['summary'].get('final_equity'), a_replay_final=res['A']['final']),
               a_targets={str(k): v for k, v in targets['A'].items()})
    return rep, res, d_rows


def main():
    from zhiheng.llm import BASE_URL, DEFAULT_MODEL
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['d', 'report'])
    ap.add_argument('run_dir')
    ap.add_argument('--model', default=DEFAULT_MODEL)
    ap.add_argument('--base-url', default=BASE_URL)
    ap.add_argument('--concurrency', type=int, default=1, help='D 组已改为串行闭环，此参数被忽略（保留以兼容旧命令）')
    ap.add_argument('--d-file', default=None)
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--out-name', default='d_decisions.jsonl')
    ap.add_argument('--no-resume', action='store_true', help='忽略已有 d_decisions.jsonl 从头重跑')
    a = ap.parse_args()
    rd = Path(a.run_dir)
    if not rd.is_absolute() and not rd.exists():
        rd = ROOT / rd
    if a.cmd == 'd':
        asyncio.run(run_d(rd, model=a.model, base_url=a.base_url, concurrency=a.concurrency,
                          limit=a.limit, out_name=a.out_name, resume=not a.no_resume))
        return
    if a.d_file:
        df = Path(a.d_file)
        if not df.is_absolute() and not df.exists():
            df = ROOT / df
    else:
        df = rd / 'd_decisions.jsonl'
    rep, res, d_rows = build_report(rd, df)
    (rd / 'r5_report.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    for g, r in res.items():
        (rd / f'r5_{g}_daily.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in r['daily']), encoding='utf-8')
        (rd / f'r5_{g}_fills.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in r['fills']), encoding='utf-8')
        (rd / f'r5_{g}_targets.jsonl').write_text(''.join(json.dumps(dict(day=int(k), target=v), ensure_ascii=False) + '\n' for k, v in r['targets'].items()), encoding='utf-8')
    print(json.dumps({k: v for k, v in rep.items() if k != 'a_targets'}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
