"""Score LLM picks on the Zhiheng weekly benchmark.

Reads bench/labels.jsonl + bench/results.jsonl; writes bench/leaderboard.json + prints
markdown tables. All strategies use the same convention: signal at date d close, entry at
d+1 close, exit at d+8 close; fee 0.1% per side charged on switches (0.1% initial).

Add a new agent by appending JSONL rows {model, id, pick} (or run scripts/run_bench_llm.py).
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
STRICT_FROM = '2026-07-01'  # after the latest stated model knowledge cutoff (2026-06)


def switch_cost(prev_pos, cur_pos, fee=FEE):
    """换仓费用：空仓(None/CASH/无效选股) <-> 持币只发生单边交易，币 A -> 币 B 才是双边。"""
    if prev_pos == cur_pos:
        return 0.0
    if prev_pos is None or cur_pos is None:
        return fee
    return 2 * fee


def load_jsonl(p):
    return [json.loads(l) for l in Path(p).read_text(encoding='utf-8').splitlines() if l.strip()]


def series_metrics(rows):
    """rows: list of dict(date, ret, pick, hit, excess, cash). Returns stats."""
    if not rows:
        return {}
    eq = 1.0; peak = 1.0; mdd = 0.0; rets = []
    for r in rows:
        x = r['ret']
        rets.append(x)
        eq *= 1 + x
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    n = len(rets)
    mean = sum(rets) / n
    sd = st.stdev(rets) if n > 1 else 0.0
    total = eq - 1
    return dict(weeks=n, total=round(total, 4),
                cagr=round((1 + total) ** (52 / n) - 1, 4) if total > -1 else -1.0,
                vol=round(sd * math.sqrt(52), 4),
                sharpe=round(mean / sd * math.sqrt(52), 2) if sd else None,
                max_drawdown=round(mdd, 4),
                win_rate=round(sum(1 for r in rows if not r['cash'] and r['ret'] > 0) / max(1, sum(1 for r in rows if not r['cash'])), 3),
                mean_week_pct=round(100 * mean, 3),
                hit_rate=round(sum(1 for r in rows if r['hit']) / max(1, sum(1 for r in rows if not r['cash'])), 3),
                invested=sum(1 for r in rows if not r['cash']),
                mean_excess_pct=round(100 * sum(r['excess'] for r in rows) / n, 3),
                excess_t=(round((sum(r['excess'] for r in rows) / n) /
                                (st.stdev([r['excess'] for r in rows]) / math.sqrt(n)), 2)
                          if n > 1 and st.stdev([r['excess'] for r in rows]) else None),
                cash_rate=round(sum(1 for r in rows if r['cash']) / n, 3))


def run_strategy(labels, pick_fn):
    rows = []
    prev = None
    for lb in labels:
        pick = pick_fn(lb)
        fwd = lb['fwd7']
        valid = pick in fwd
        if pick == 'CASH':
            raw = 0.0; cash = True; hit = False; excess = -sum(v for v in fwd.values() if v is not None) / max(1, len(fwd)) / 100
        elif valid and fwd[pick] is not None:
            raw = fwd[pick] / 100; cash = False
            vals = [v for v in fwd.values() if v is not None]
            med = st.median(vals)
            hit = fwd[pick] > med
            excess = (fwd[pick] - sum(vals) / len(vals)) / 100
        else:
            raw = 0.0; cash = True; hit = False; excess = 0.0
        cur_pos = None if cash else pick
        cost = switch_cost(prev, cur_pos)
        prev = cur_pos
        rows.append(dict(date=lb['id'], pick=pick, ret=raw - cost, hit=hit, excess=excess, cash=cash, valid=valid))
    return rows


def split_rows(rows, which):
    if which == 'all':
        return rows
    if which == 'blind':
        return [r for r in rows if r['date'] >= BLIND_FROM]
    if which == 'strict':
        return [r for r in rows if r['date'] >= STRICT_FROM]
    return [r for r in rows if r['date'] < BLIND_FROM]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--results', default=str(BENCH / 'results.jsonl'))
    ap.add_argument('--labels', default=str(BENCH / 'labels.jsonl'))
    ap.add_argument('--out', default=str(BENCH / 'leaderboard.json'))
    a = ap.parse_args()
    labels = sorted(load_jsonl(a.labels), key=lambda x: x['id'])
    results = load_jsonl(a.results)
    by_model = {}
    for r in results:
        if r.get('pick') is not None:
            by_model.setdefault(r['model'], {})[r['id']] = r
    errors = {}
    for r in results:
        if r.get('error') and r['id'] not in by_model.get(r['model'], {}):
            errors[r['model']] = errors.get(r['model'], 0) + 1

    def baseline_rows(name):
        if name == 'rule_top1_7d':
            return run_strategy(labels, lambda lb: lb['top1_by_ret7d'])
        if name == 'rule_bottom1_7d':
            return run_strategy(labels, lambda lb: lb['bottom1_by_ret7d'])
        if name == 'equal_weight':
            # 等权基线同样要付费：每周按期末漂移权重再平衡到新池等权，换手费 = FEE * sum|Δw|（首周即建仓单边费）
            rows, prev_w = [], {}
            for lb in labels:
                fwd = {k: v for k, v in lb['fwd7'].items() if v is not None}
                if not fwd:
                    continue
                n_ew = len(fwd)
                w_new = {k: 1.0 / n_ew for k in fwd}
                cost = FEE * sum(abs(w_new.get(k, 0.0) - prev_w.get(k, 0.0)) for k in set(w_new) | set(prev_w))
                gross = sum(fwd.values()) / n_ew / 100
                rows.append(dict(date=lb['id'], pick='EW', ret=gross - cost, hit=True,
                                 excess=0.0, cash=False, valid=True))
                grown = {k: w_new[k] * (1 + fwd[k] / 100) for k in fwd}
                tot = sum(grown.values())
                prev_w = {k: v / tot for k, v in grown.items()} if tot > 0 else {}
            return rows
        if name == 'btc_hold':
            return run_strategy(labels, lambda lb: 'BTCUSDT')
        raise ValueError(name)

    board = {}
    for name in ('rule_top1_7d', 'rule_bottom1_7d', 'equal_weight', 'btc_hold'):
        rows = baseline_rows(name)
        board[name] = {w: series_metrics(split_rows(rows, w)) for w in ('all', 'blind', 'open_book', 'strict')}
    for model, picks in by_model.items():
        rows = []
        prev = None
        invalid = 0
        for lb in labels:
            r = picks.get(lb['id'])
            if r is None:
                continue
            pick = r['pick']
            valid = pick in lb['fwd7'] or pick == 'CASH'
            if not valid:
                invalid += 1
            fwd = lb['fwd7']
            if pick == 'CASH':
                raw = 0.0; hit = False; cash = True
                vals = [v for v in fwd.values() if v is not None]
                excess = (0 - sum(vals) / len(vals)) / 100
            elif valid and fwd[pick] is not None:
                vals = [v for v in fwd.values() if v is not None]
                raw = fwd[pick] / 100; hit = fwd[pick] > st.median(vals)
                excess = (fwd[pick] - sum(vals) / len(vals)) / 100; cash = False
            else:
                raw = 0.0; hit = False; excess = 0.0; cash = True
            cur_pos = None if cash else pick
            cost = switch_cost(prev, cur_pos)
            prev = cur_pos
            rows.append(dict(date=lb['id'], pick=pick, ret=raw - cost, hit=hit, excess=excess, cash=cash, valid=valid))
        stats = {w: series_metrics(split_rows(rows, w)) for w in ('all', 'blind', 'open_book', 'strict')}
        confs = [r['confidence'] for r in picks.values() if r.get('confidence') is not None]
        stats['meta'] = dict(items_seen=len(rows), invalid_picks=invalid, errors=errors.get(model, 0),
                             mean_confidence=round(sum(confs) / len(confs), 1) if confs else None)
        board[model] = stats

    Path(a.out).write_text(json.dumps(board, ensure_ascii=False, indent=1), encoding='utf-8')

    def table(which):
        rows = [('model/strategy', 'total', 'cagr', 'vol', 'sharpe', 'maxDD', 'win', 'hit', 'excess%', 'excess_t', 'cash', 'n')]
        for name, s in board.items():
            m = s.get(which) or {}
            if not m:
                continue
            rows.append((name, f"{100*m['total']:.1f}%", f"{100*m['cagr']:.1f}%", f"{100*m['vol']:.0f}%",
                         f"{m['sharpe']:.2f}", f"{100*m['max_drawdown']:.1f}%", f"{100*m['win_rate']:.0f}%",
                         f"{100*m['hit_rate']:.0f}%", f"{m['mean_excess_pct']:+.2f}", f"{m['excess_t']}",
                         f"{100*m['cash_rate']:.0f}%", str(m['weeks'])))
        widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
        return '\n'.join(' | '.join(str(c).ljust(widths[i]) for i, c in enumerate(r)) for r in rows)

    print('=== BLIND (' + BLIND_FROM + ' .. end; model knowledge cutoff 2025-05) ===')
    print(table('blind'))
    print('\n=== OPEN BOOK (before ' + BLIND_FROM + ') ===')
    print(table('open_book'))
    print('\n=== STRICT BLIND (' + STRICT_FROM + ' .. end) ===')
    print(table('strict'))
    print('\n=== ALL ===')
    print(table('all'))
    print('\nmeta:', {k: v.get('meta') for k, v in board.items() if isinstance(v, dict) and 'meta' in v})


if __name__ == '__main__':
    main()
