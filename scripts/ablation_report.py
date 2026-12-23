"""Two controlled ablations on a finished truman run (no model calls, ledger-only).

W-test (固定持仓 → 权重能力): same coins as the AI picked, same total exposure W,
    only weights change: AI weights vs equal weights.
S-test (固定七日 → 选股能力): equal weights + same total exposure W both sides;
    AI's coin list vs the 7-day-closed-return top-n list from the same universe.

Usage: python scripts/ablation_report.py runs/truman_<tag>_<ts> [--write]
Writes <run_dir>/ablation.json with --write.
"""
from __future__ import annotations
import argparse, json, math, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from zhiheng.broker import compute_orders

FEE = 0.001


def load_run(run_dir: Path):
    universe = None
    acct = {}
    ret7d = {}
    for line in open(run_dir / 'ledger.jsonl'):
        e = json.loads(line)
        k = e['kind']; d = e['data']
        if k == 'OPEN':
            universe = list(d['cfg']['universe'])
        elif k == 'ACCOUNT':
            day = d['as_of'] // 24 - 1
            acct[day] = d
        elif k == 'FACT' and d.get('metric') == 'ret7d_closed':
            ret7d.setdefault(d['available'], {})[d['subject']] = float(d['value'])
    dec = {}
    for line in open(run_dir / 'decisions.jsonl'):
        r = json.loads(line)
        if r['action'] == 'publish' and r.get('target') is not None:
            dec[r['day']] = r['target']
    return universe, acct, ret7d, dec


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


def replay(mode, universe, acct, ret7d, dec):
    days = sorted(acct)
    cash, pos, pending = 1000.0, {}, []
    fees = 0.0; trades = 0; equity = 1000.0
    for d in days:
        prices = {k: float(v) for k, v in (acct[d].get('prices') or {}).items()}
        for ob in [x for x in pending if x['due_day'] == d]:
            for o in ob['orders']:
                s = o['symbol']
                if s not in prices: continue
                px = prices[s]; q = o['qty']
                if q <= 0: continue
                if o['side'] == 'sell':
                    q = min(q, pos.get(s, 0.0))
                    if q <= 0: continue
                    f = q * px * FEE; fees += f; trades += 1
                    cash += q * px - f
                    pos[s] = round(pos.get(s, 0.0) - q, 8)
                    if pos[s] <= 1e-9: pos.pop(s, None)
                else:
                    if q * px * (1 + FEE) > cash:
                        q = math.floor(cash / (px * (1 + FEE)) * 1e6) / 1e6
                    if q <= 0: continue
                    f = q * px * FEE; fees += f; trades += 1
                    cash -= q * px + f
                    pos[s] = round(pos.get(s, 0.0) + q, 8)
            pending.remove(ob)
        equity = round(cash + sum(q * prices.get(s, 0.0) for s, q in pos.items()), 6)
        if d in dec:
            tgt = transform(mode, universe, ret7d, d, dec[d])
            res = compute_orders(tgt, dict(cash=cash, positions=dict(pos), prices=prices, equity=equity), fee=FEE)
            if res['orders']:
                pending.append(dict(due_day=d + 1, orders=res['orders']))
    return dict(final=round(equity, 2), total_pct=round((equity / 1000 - 1) * 100, 2),
                fees=round(fees, 2), trades=trades)


def build_report(run_dir):
    universe, acct, ret7d, dec = load_run(Path(run_dir))
    out = {m: replay(m, universe, acct, ret7d, dec) for m in ('ai', 'ai_eq', 'rank_eq')}
    return dict(run=str(run_dir),
                weight_ability=dict(ai_weights=out['ai']['final'], equal_weights=out['ai_eq']['final'],
                                    diff=round(out['ai_eq']['final'] - out['ai']['final'], 2)),
                selection_ability=dict(ai_picks=out['ai_eq']['final'], rank7_picks=out['rank_eq']['final'],
                                       diff=round(out['ai_eq']['final'] - out['rank_eq']['final'], 2)),
                portfolios=out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('run_dir')
    ap.add_argument('--write', action='store_true')
    a = ap.parse_args()
    run_dir = Path(a.run_dir)
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    report = build_report(run_dir)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if a.write:
        (run_dir / 'ablation.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
        print('wrote', run_dir / 'ablation.json')


if __name__ == '__main__':
    main()
