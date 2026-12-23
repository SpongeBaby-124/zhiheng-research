"""R5 four-group experiment: replay B/C/D on a finished A run (prereg_r5.md).

A = original AI run (ledger). B = same S/W, equal weights. C = 7d-return top-n, equal weights.
D = same S/W, weights re-decided by the weighting prompt (one call per valid rebalance day).

Usage:
  python scripts/r5_experiment.py report runs/truman_r5a_w1_<ts>   # B/C/D replay + table
  python scripts/r5_experiment.py d runs/truman_r5a_w1_<ts> --concurrency 2   # calls model for D (writes d_decisions.jsonl)
  python scripts/r5_experiment.py report runs/truman_r5a_w1_<ts> --d-file runs/.../d_decisions.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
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


def load_run(run_dir: Path):
    universe, acct, ret7d, contexts = None, {}, {}, {}
    summary = json.loads((run_dir / 'summary.json').read_text()) if (run_dir / 'summary.json').exists() else {}
    init_cash = float(summary.get('init_cash') or 1000.0)
    for line in open(run_dir / 'ledger.jsonl'):
        e = json.loads(line)
        k, d = e['kind'], e['data']
        if k == 'OPEN':
            universe = list(d['cfg']['universe'])
        elif k == 'ACCOUNT':
            acct[d['as_of'] // 24 - 1] = d
        elif k == 'FACT' and d.get('metric') == 'ret7d_closed':
            ret7d.setdefault(d['available'], {})[d['subject']] = float(d['value'])
        elif k == 'ROUND':
            dec = d.get('decision') or {}
            ctx = d.get('context') or {}
            if (dec.get('action') == 'publish' and dec.get('target') is not None
                    and not dec.get('rejected') and ctx.get('as_of')):
                contexts[ctx['as_of'] // 24 - 1] = dict(decision=dec, context=ctx)
    targets = {}
    for line in open(run_dir / 'decisions.jsonl'):
        r = json.loads(line)
        if r.get('action') == 'publish' and r.get('target') is not None:
            targets[r['day']] = r['target']
    return dict(universe=universe, acct=acct, ret7d=ret7d, targets=targets, contexts=contexts,
                init_cash=init_cash, summary=summary)


def _date_of(d):
    return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')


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
        r7 = None
        for av in sorted(ret7d):
            if av <= tick:
                r7 = ret7d[av]
        syms = rank_top(universe, r7 or {}, n)
        return [dict(symbol=s, weight=W / n) for s in syms]
    raise ValueError(mode)


def replay(acct, targets, init_cash):
    days = sorted(acct)
    cash, pos, pending = init_cash, {}, []
    fees = 0.0
    trades = 0
    daily, fills = [], []
    for d in days:
        prices = {k: float(v) for k, v in (acct[d].get('prices') or {}).items()}
        for ob in [x for x in pending if x['due_day'] == d]:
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
                    fees += f
                    trades += 1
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
                    fees += f
                    trades += 1
                    cash -= q * px + f
                    pos[s] = round(pos.get(s, 0.0) + q, 8)
                fills.append(dict(day=d, date=_date_of(d), symbol=s, side=o['side'], qty=q,
                                  price=px, fee=round(f, 4)))
            pending.remove(ob)
        equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
        if d in targets:
            res = compute_orders(targets[d], dict(cash=cash, positions=dict(pos), prices=prices, equity=equity),
                                 fee=FEE)
            if res['orders']:
                pending.append(dict(due_day=d + 1, orders=res['orders']))
        daily.append(dict(day=d, date=_date_of(d), equity=equity, cash=round(cash, 2), positions=dict(pos)))
    peak, mdd = init_cash, 0.0
    for x in daily:
        peak = max(peak, x['equity'])
        if peak > 0:
            mdd = min(mdd, x['equity'] / peak - 1)
    final = daily[-1]['equity'] if daily else init_cash
    return dict(final=round(final, 2), total_pct=round((final / init_cash - 1) * 100, 2),
                mdd_pct=round(mdd * 100, 2), fees=round(fees, 2), trades=trades,
                daily=daily, fills=fills)


def build_targets(ld, mode):
    return {d: transform(mode, ld['universe'], ld['ret7d'], d, tg) for d, tg in ld['targets'].items()}


# ---------------- D: weighting model calls ----------------

def assignment_block(S, W):
    return dict(symbols=list(S), n=len(S), total_weight=round(float(W), 6),
                constraints=('target 的标的集合必须与 symbols 完全一致（不新增、不删除、不用 0 或极小权重变相删除）；'
                             '每只权重 >= 0.0001 且 <= 1；权重之和 = total_weight（允许 ±0.002 舍入）；'
                             'action=publish；不派工单；evidence 只引用本轮已有 id。'))


def validate_d(out, S, W):
    errs = []
    action = getattr(out, 'action', None)
    tg = getattr(out, 'target', None) or []
    if action != 'publish':
        errs.append(f'action={action}')
    pairs = [(getattr(t, 'symbol', None), float(getattr(t, 'weight', 0) or 0)) for t in tg]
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
    if abs(total - W) > SUM_TOL:
        errs.append(f'sum_mismatch:{total:.4f}_vs_{W:.4f}')
    if errs:
        return dict(valid=False, errors=errs, raw=pairs)
    k = W / total if total > 0 else 1.0
    weights = [dict(symbol=s, weight=w * k) for s, w in pairs]
    return dict(valid=True, errors=[], target=weights, scaled=abs(k - 1) > 1e-12)


async def run_d(run_dir: Path, *, model: str, base_url: str, concurrency: int = 2, limit: int = 0, out_name: str = 'd_decisions.jsonl'):
    from zhiheng.llm import make_agent
    instr = (ROOT / 'zhiheng' / 'prompts' / 'weight_v1.txt').read_text(encoding='utf-8')
    agent = make_agent(model, base_url=base_url, instructions=instr)
    ld = load_run(run_dir)
    sem = asyncio.Semaphore(concurrency)
    rows = []

    async def one(day, tg, ctx):
        S = [t['symbol'] for t in tg]
        W = sum(float(t['weight']) for t in tg)
        live = {f['id'] for f in (ctx.get('evidence') or [])}
        ctx_d = dict(ctx)
        ctx_d['weighting_assignment'] = assignment_block(S, W)
        payload = json.dumps(ctx_d, ensure_ascii=False, sort_keys=True)
        rec = dict(day=day, date=_date_of(day), S=S, n=len(S), W=round(W, 6))
        try:
            async with sem:
                out = (await asyncio.wait_for(agent.run(payload), 900)).output
            v = validate_d(out, S, W)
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
                eq = W / len(S)
                rec['max_dev_from_equal'] = round(max(abs(w[s] - eq) for s in S), 6)
                rec['deviates_from_equal'] = rec['max_dev_from_equal'] >= DEV_TOL
            else:
                rec['target'] = None
                rec['raw_weights'] = v.get('raw')
        except Exception as e:  # network / parse failure counts as an invalid D output
            rec.update(valid=False, errors=[f'exception:{type(e).__name__}:{str(e)[:200]}'], target=None)
        return rec

    tasks = []
    days_sorted = sorted(ld['targets'])
    if limit:
        days_sorted = days_sorted[:limit]
    for day in days_sorted:
        tg = ld['targets'][day]
        if not tg:
            continue  # A cleared: all groups clear, no weighting call
        entry = ld['contexts'].get(day)
        if not entry:
            rows.append(dict(day=day, date=_date_of(day), valid=False,
                             errors=['no_context'], target=None))
            continue
        tasks.append(one(day, tg, entry['context']))
    for fut in asyncio.as_completed(tasks):
        rec = await fut
        rows.append(rec)
        print(json.dumps(dict(day=rec['day'], valid=rec.get('valid'), dev=rec.get('deviates_from_equal'),
                              errors=(rec.get('errors') or [])[:2]), ensure_ascii=False), flush=True)
    rows.sort(key=lambda r: r['day'])
    out = run_dir / out_name
    out.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))
    print('wrote', out, len(rows))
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
        d_rows = [json.loads(x) for x in d_file.read_text().splitlines() if x.strip()]
        targets['D'] = {r['day']: r['target'] for r in d_rows if r.get('valid') and r.get('target')}
    res = {g: replay(ld['acct'], t, init_cash) for g, t in targets.items()}
    for g, t in targets.items():
        res[g]['targets'] = {str(k): v for k, v in t.items()}

    # D stats + "does the deviation actually change orders" (vs equal weight on D's own account)
    if 'D' in targets:
        d_valid = sum(1 for r in d_rows if r.get('valid'))
        d_dev = sum(1 for r in d_rows if r.get('valid') and r.get('deviates_from_equal'))
        # recompute D's account state day by day to compare order sets
        cash, pos, pending = init_cash, {}, []
        d_by_day = {r['day']: r for r in d_rows}
        for day in sorted(ld['acct']):
            prices = {k: float(v) for k, v in (ld['acct'][day].get('prices') or {}).items()}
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
                        cash += q * px - q * px * FEE
                        pos[s] = round(pos.get(s, 0.0) - q, 8)
                        if pos[s] <= 1e-9:
                            pos.pop(s, None)
                    else:
                        if q * px * (1 + FEE) > cash:
                            q = math.floor(cash / (px * (1 + FEE)) * 1e6) / 1e6
                        if q <= 0:
                            continue
                        cash -= q * px * (1 + FEE)
                        pos[s] = round(pos.get(s, 0.0) + q, 8)
                pending.remove(ob)
            equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
            acct_snap = dict(cash=cash, positions=dict(pos), prices=prices, equity=equity)
            r = d_by_day.get(day)
            if r and r.get('valid') and r.get('target'):
                o_d = compute_orders(r['target'], acct_snap, fee=FEE)['orders']
                if r.get('deviates_from_equal'):
                    eq_t = [dict(symbol=s, weight=r['W'] / r['n']) for s in r['S']]
                    o_eq = compute_orders(eq_t, acct_snap, fee=FEE)['orders']
                    if o_d != o_eq:
                        d_dev_diff_orders += 1
                if o_d:
                    pending.append(dict(due_day=day + 1, orders=o_d))

    rows = []
    for g in ('A', 'B', 'C', 'D'):
        if g not in res:
            continue
        r = res[g]
        rows.append(dict(group=g, final_equity=r['final'], total_pct=r['total_pct'],
                         max_drawdown_pct=r['mdd_pct'], fees=r['fees'], trades=r['trades'],
                         illegal=(sum(1 for x in d_rows if not x.get('valid')) if g == 'D' else 0)))
    by = {r['group']: r['final_equity'] for r in rows}
    diffs = {}
    if {'D', 'B'} <= set(by):
        diffs['D_minus_B'] = round(by['D'] - by['B'], 2)
    if {'D', 'A'} <= set(by):
        diffs['D_minus_A'] = round(by['D'] - by['A'], 2)
    if {'B', 'C'} <= set(by):
        diffs['B_minus_C'] = round(by['B'] - by['C'], 2)
    rep = dict(run=str(run_dir), init_cash=init_cash, rows=rows, diffs=diffs,
               d_stats=dict(valid=d_valid, invalid=sum(1 for x in d_rows if not x.get('valid')),
                            deviates_from_equal=d_dev, deviates_with_different_orders=d_dev_diff_orders),
               replay_check=dict(summary_final=ld['summary'].get('final_equity'), a_replay_final=res['A']['final']),
               a_targets={str(k): v for k, v in targets['A'].items()})
    return rep, res, d_rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['d', 'report'])
    ap.add_argument('run_dir')
    ap.add_argument('--model', default='deepseek-v4.1-flash-1214')
    ap.add_argument('--base-url', default='https://maas-api.antdigital.com/v1')
    ap.add_argument('--concurrency', type=int, default=2)
    ap.add_argument('--d-file', default=None)
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--out-name', default='d_decisions.jsonl')
    a = ap.parse_args()
    rd = Path(a.run_dir)
    if not rd.is_absolute():
        rd = ROOT / rd
    if a.cmd == 'd':
        asyncio.run(run_d(rd, model=a.model, base_url=a.base_url, concurrency=a.concurrency, limit=a.limit, out_name=a.out_name))
        return
    df = Path(a.d_file) if a.d_file else rd / 'd_decisions.jsonl'
    rep, res, d_rows = build_report(rd, df)
    (rd / 'r5_report.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1))
    for g, r in res.items():
        (rd / f'r5_{g}_daily.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in r['daily']))
        (rd / f'r5_{g}_fills.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in r['fills']))
        (rd / f'r5_{g}_targets.jsonl').write_text(''.join(json.dumps(dict(day=int(k), target=v), ensure_ascii=False) + '\n' for k, v in r['targets'].items()))
    print(json.dumps({k: v for k, v in rep.items() if k != 'a_targets'}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
