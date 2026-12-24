#!/usr/bin/env python3
"""Compare v1 vs v2 (enhanced) benchmark results per model on the same labels.

Reads two results.jsonl files (same ids/labels), recomputes weekly strategy returns
with the same convention as score_bench.py, and prints paired comparisons plus
a markdown table. Also writes --out JSON with detailed stats.

Usage:
  python scripts/compare_v1_v2.py --v1 bench/results.jsonl --v2 bench_v2/results.jsonl \
      --out bench_v2/compare.json
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import statistics as st

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / 'bench'
FEE = 0.001
BLIND_FROM = '2025-06-01'
STRICT_FROM = '2026-07-01'


def switch_cost(prev_pos, cur_pos, fee=FEE):
    """换仓费用：空仓(None/CASH/无效选股) <-> 持币只发生单边交易，币 A -> 币 B 才是双边。"""
    if prev_pos == cur_pos:
        return 0.0
    if prev_pos is None or cur_pos is None:
        return fee
    return 2 * fee


def load_jsonl(p):
    return [json.loads(l) for l in Path(p).read_text(encoding='utf-8').splitlines() if l.strip()]


def picks_by_model(results):
    """保留每个 (model, id) 最新一条无 API 报错的评估记录（含 valid=False/pick=None），避免静默蒸发失败周。"""
    out = {}
    for r in results:
        if not r.get('error'):
            out.setdefault(r['model'], {})[r['id']] = r
    return out


def weekly_rows(picks, labels):
    rows, prev = [], None
    for lb in labels:
        r = picks.get(lb['id'])
        if r is None:
            continue
        pick = r.get('pick')
        fwd = lb['fwd7']
        vals = [v for v in fwd.values() if v is not None]
        mean_val = (sum(vals) / len(vals)) if vals else 0.0
        valid = bool(r.get('valid', True)) and (pick in fwd or pick == 'CASH')
        if pick == 'CASH':
            raw, cash, hit = 0.0, True, False
            excess = -mean_val / 100
        elif valid and fwd.get(pick) is not None:
            raw, cash = fwd[pick] / 100, False
            hit = fwd[pick] > (st.median(vals) if vals else 0.0)
            excess = (fwd[pick] - mean_val) / 100
        else:
            raw, cash, hit, excess = 0.0, True, False, -mean_val / 100
        cur_pos = None if cash else pick
        cost = switch_cost(prev, cur_pos)
        prev = cur_pos
        rows.append(dict(date=lb['id'], pick=pick, ret=raw - cost, hit=hit, excess=excess, cash=cash, valid=valid))
    return rows


def metrics(rows):
    if not rows:
        return {}
    eq = peak = 1.0
    mdd = 0.0
    rets = []
    for r in rows:
        rets.append(r['ret'])
        eq *= 1 + r['ret']
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    n = len(rets)
    mean = sum(rets) / n
    sd = st.stdev(rets) if n > 1 else 0.0
    total = eq - 1
    ex = [r['excess'] for r in rows]
    return dict(weeks=n, total=round(total, 4), sharpe=round(mean / sd * math.sqrt(52), 2) if sd else None,
                max_drawdown=round(mdd, 4), mean_excess_pct=round(100 * sum(ex) / n, 3),
                excess_t=(round((sum(ex) / n) / (st.stdev(ex) / math.sqrt(n)), 2)
                          if n > 1 and st.stdev(ex) else None),
                cash_rate=round(sum(1 for r in rows if r['cash']) / n, 3),
                hit_rate=round(sum(1 for r in rows if r['hit']) / max(1, sum(1 for r in rows if not r['cash'])), 3))


def split(rows, which):
    if which == 'all':
        return rows
    if which == 'blind':
        return [r for r in rows if r['date'] >= BLIND_FROM]
    if which == 'strict':
        return [r for r in rows if r['date'] >= STRICT_FROM]
    return [r for r in rows if r['date'] < BLIND_FROM]


def paired_t(a, b):
    """a, b aligned weekly returns; returns (mean_diff, t, win_share_b)."""
    if not a or len(a) != len(b):
        return None
    d = [y - x for x, y in zip(a, b)]
    n = len(d)
    mean = sum(d) / n
    sd = st.stdev(d) if n > 1 else 0.0
    t = round(mean / (sd / math.sqrt(n)), 2) if sd else None
    return dict(mean_diff_pct=round(100 * mean, 3), t=t,
                b_better_share=round(sum(1 for x in d if x > 0) / n, 3), n=n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--v1', default=str(BENCH / 'results.jsonl'))
    ap.add_argument('--v2', default=str(ROOT / 'bench_v2' / 'results.jsonl'))
    ap.add_argument('--labels', default=str(BENCH / 'labels.jsonl'))
    ap.add_argument('--out', default=str(ROOT / 'bench_v2' / 'compare.json'))
    a = ap.parse_args()
    labels = sorted(load_jsonl(a.labels), key=lambda x: x['id'])
    p1 = picks_by_model(load_jsonl(a.v1))
    p2 = picks_by_model(load_jsonl(a.v2))
    models = [m for m in p2 if m in p1]
    out = {}
    for m in models:
        r1, r2 = weekly_rows(p1[m], labels), weekly_rows(p2[m], labels)
        rec = {}
        for which in ('blind', 'open_book', 'strict', 'all'):
            s1, s2 = split(r1, which), split(r2, which)
            m1 = {r['date']: r for r in s1}
            m2 = {r['date']: r for r in s2}
            common = sorted(set(m1) & set(m2))
            # 跨版本对比严格在同一对齐日期集 common 上统计，杜绝不同日期集合直接相减
            a1 = [m1[k] for k in common]
            a2 = [m2[k] for k in common]
            rec[which] = dict(v1=metrics(a1), v2=metrics(a2),
                              v1_unaligned_weeks=len(s1), v2_unaligned_weeks=len(s2),
                              paired=paired_t([x['ret'] for x in a1], [x['ret'] for x in a2]))
        out[m] = rec
    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    print('model | split | n | v1 total | v2 total | Δtotal | v1 Sharpe | v2 Sharpe | v1 exc% | v2 exc% | paired t | v2 better share')
    for m, rec in out.items():
        for which in ('blind', 'strict', 'all'):
            r = rec[which]
            v1, v2, pr = r['v1'], r['v2'], r['paired']
            if not v1 or not v2:
                continue
            dt = (v2['total'] - v1['total']) * 100
            print(f"{m} | {which} | {v1['weeks']} | {100*v1['total']:+.1f}% | {100*v2['total']:+.1f}% | {dt:+.1f}pt | "
                  f"{v1['sharpe']} | {v2['sharpe']} | {v1['mean_excess_pct']:+.2f} | {v2['mean_excess_pct']:+.2f} | "
                  f"{pr['t'] if pr else None} | {pr['b_better_share'] if pr else None}")
    print('\nwritten', a.out)


if __name__ == '__main__':
    main()
