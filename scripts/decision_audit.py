"""Per-symbol decision audit: previous weight -> AI target weight -> cited facts -> rejudge_if.

Reads decisions.jsonl + ledger.jsonl (ACCOUNT / FACT / PLAN) of a finished run. No model calls.

Usage: python scripts/decision_audit.py <run_dir> [--day D] [--limit N] [--write]
Writes <run_dir>/decision_audit.jsonl when --write is given.
"""
from __future__ import annotations
import argparse, json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(run_dir: Path):
    acct = {}   # day -> ACCOUNT data
    facts = {}  # id -> FACT data
    plans = {}  # day -> PLAN data
    last_day = None   # 最近一次 ACCOUNT 的模拟日；PLAN 缺 account_as_of 时用它回退归属
    with open(run_dir / 'ledger.jsonl', encoding='utf-8') as fh:
        for line in fh:
            e = json.loads(line)
            k = e['kind']; d = e['data']
            if k == 'ACCOUNT':
                last_day = d['as_of'] // 24 - 1
                acct[last_day] = d
            elif k == 'FACT':
                facts[d['id']] = d
            elif k == 'PLAN':
                ao = d.get('account_as_of')
                pday = ao // 24 - 1 if ao is not None else last_day
                if pday is not None:
                    plans[pday] = d
    with open(run_dir / 'decisions.jsonl', encoding='utf-8') as fh:
        dec = [r for r in (json.loads(l) for l in fh if l.strip()) if not r.get('rejected')]   # 跳过被拒收的决策
    return acct, facts, plans, dec


def audit(run_dir: Path, eps=0.005):
    acct, facts, plans, dec = load(run_dir)
    rows = []
    for r in dec:
        if r['action'] != 'publish' or r.get('target') is None:
            continue
        d = r['day']
        a = acct.get(d)
        if not a:
            continue
        prices = a.get('prices') or {}
        eq = float(a.get('equity') or 0)
        prev = {s: (float(q) * float(prices.get(s, 0) or 0) / eq if eq else 0.0)
                for s, q in (a.get('positions') or {}).items()}
        tgt = {t['symbol']: float(t['weight']) for t in r['target']}
        ev = [facts.get(i) for i in (r.get('evidence') or [])]
        ev = [x for x in ev if x]
        plan = plans.get(d) or {}
        order_by_sym = {}
        for o in ((plan.get('orders') or {}).get('orders') or []):
            order_by_sym[o['symbol']] = dict(side=o['side'], qty=o['qty'], est_price=o.get('est_price'),
                                             est_notional=o.get('est_notional'), est_fee=o.get('est_fee'))
        review_at = r.get('review_at')
        for s in sorted(set(prev) | set(tgt)):
            p = prev.get(s, 0.0); t = tgt.get(s, 0.0)
            if abs(t - p) <= eps:
                continue
            own = [dict(metric=x['metric'], value=x['value'], id=x['id']) for x in ev if x.get('subject') == s]
            glob = [dict(metric=x['metric'], subject=x.get('subject'), value=x['value'], id=x['id'])
                    for x in ev if x.get('subject') != s]
            rows.append(dict(day=d, symbol=s, prev_weight=round(p, 4), target_weight=round(t, 4),
                             delta=round(t - p, 4), delta_usd=round((t - p) * eq, 2),
                             own_facts=own, global_facts_n=len(glob),
                             evidence_ids=list(r.get('evidence') or []),
                             order=order_by_sym.get(s),
                             why_better=r.get('why_better') or '',
                             rejudge_if=r.get('rejudge_if') or '',
                             review_at=review_at,
                             review_day=(review_at // 24 - 1) if review_at else None,
                             reason=r.get('reason') or '',
                             decision_evidence_n=len(r.get('evidence') or []),
                             n_coins=len(tgt), target_W=round(sum(tgt.values()), 4),
                             cash_before=round(float(a.get('cash') or 0), 2),
                             equity=round(eq, 2),
                             plan_status=plan.get('status'), plan_selected=plan.get('selected')))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('run_dir')
    ap.add_argument('--day', type=int)
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--write', action='store_true')
    a = ap.parse_args()
    run_dir = Path(a.run_dir)
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    rows = audit(run_dir)
    if a.day:
        rows = [x for x in rows if x['day'] == a.day]
    if a.limit:
        rows = rows[:a.limit]
    for x in rows:
        print(json.dumps(x, ensure_ascii=False))
    if a.write:
        out = run_dir / 'decision_audit.jsonl'
        out.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in rows), encoding='utf-8')
        print('wrote', out, len(rows))


if __name__ == '__main__':
    main()
