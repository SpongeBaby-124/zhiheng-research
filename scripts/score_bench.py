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
        vals = [v for v in fwd.values() if v is not None]
        mean_val = (sum(vals) / len(vals)) if vals else 0.0
        valid = pick in fwd or pick == 'CASH'
        if pick == 'CASH':
            raw = 0.0; cash = True; hit = False; excess = -mean_val / 100
        elif valid and fwd.get(pick) is not None:
            raw = fwd[pick] / 100; cash = False
            med = st.median(vals) if vals else 0.0
            hit = fwd[pick] > med
            excess = (fwd[pick] - mean_val) / 100
        else:
            raw = 0.0; cash = True; hit = False; excess = -mean_val / 100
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


def format_table(board, which):
    rows = [('model/strategy', 'total', 'cagr', 'vol', 'sharpe', 'maxDD', 'win', 'hit', 'excess%', 'excess_t', 'cash', 'n')]
    for name, s in board.items():
        m = s.get(which) or {}
        if not m:
            continue
        sharpe_s = f"{m['sharpe']:.2f}" if m.get('sharpe') is not None else 'n/a'
        rows.append((name, f"{100*m['total']:.1f}%", f"{100*m['cagr']:.1f}%", f"{100*m['vol']:.0f}%",
                     sharpe_s, f"{100*m['max_drawdown']:.1f}%", f"{100*m['win_rate']:.0f}%",
                     f"{100*m['hit_rate']:.0f}%", f"{m['mean_excess_pct']:+.2f}", f"{m['excess_t']}",
                     f"{100*m['cash_rate']:.0f}%", str(m['weeks'])))
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    return '\n'.join(' | '.join(str(c).ljust(widths[i]) for i, c in enumerate(r)) for r in rows)


def score_results(labels, results):
    # 保留每个 (model, id) 最新一条无 API 报错记录（含 valid=False/pick=None 的非法选股），杜绝静默丢弃与免费续仓
    by_model = {}
    error_ids: dict[str, set[str]] = {}
    for r in results:
        m_name = r['model']
        rid = r['id']
        if r.get('error'):
            if rid not in by_model.get(m_name, {}):
                error_ids.setdefault(m_name, set()).add(rid)
        else:
            by_model.setdefault(m_name, {})[rid] = r
            if m_name in error_ids:
                error_ids[m_name].discard(rid)
    errors = {m: len(ids) for m, ids in error_ids.items()}

    def baseline_rows(name):
        if name == 'rule_top1_7d':
            return run_strategy(labels, lambda lb: lb['top1_by_ret7d'])
        if name == 'rule_bottom1_7d':
            return run_strategy(labels, lambda lb: lb['bottom1_by_ret7d'])
        if name == 'equal_weight':
            # 等权基线：按周初全池 universe 建仓（不提前剔除次日停牌币，消除 1 日前视），缺价项按 0% 处理
            rows, prev_w = [], {}
            for lb in labels:
                all_syms = list(lb['fwd7'].keys())
                if not all_syms:
                    continue
                n_ew = len(all_syms)
                w_new = {k: 1.0 / n_ew for k in all_syms}
                cost = FEE * sum(abs(w_new.get(k, 0.0) - prev_w.get(k, 0.0)) for k in set(w_new) | set(prev_w))
                eff_fwd = {k: (lb['fwd7'][k] if lb['fwd7'][k] is not None else 0.0) for k in all_syms}
                gross = sum(eff_fwd.values()) / n_ew / 100
                rows.append(dict(date=lb['id'], pick='EW', ret=gross - cost, hit=True,
                                 excess=0.0, cash=False, valid=True))
                grown = {k: w_new[k] * (1 + eff_fwd[k] / 100) for k in all_syms}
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
            pick = r.get('pick')
            fwd = lb['fwd7']
            vals = [v for v in fwd.values() if v is not None]
            mean_val = (sum(vals) / len(vals)) if vals else 0.0
            valid = bool(r.get('valid', True)) and (pick in fwd or pick == 'CASH')
            if not valid:
                invalid += 1
            if pick == 'CASH':
                raw = 0.0; hit = False; cash = True
                excess = -mean_val / 100
            elif valid and fwd.get(pick) is not None:
                raw = fwd[pick] / 100; hit = fwd[pick] > (st.median(vals) if vals else 0.0)
                excess = (fwd[pick] - mean_val) / 100; cash = False
            else:
                # 非法选股/解析失败按空仓结算并扣相应平仓费
                raw = 0.0; hit = False; excess = -mean_val / 100; cash = True
            cur_pos = None if cash else pick
            cost = switch_cost(prev, cur_pos)
            prev = cur_pos
            rows.append(dict(date=lb['id'], pick=pick, ret=raw - cost, hit=hit, excess=excess, cash=cash, valid=valid))
        stats = {w: series_metrics(split_rows(rows, w)) for w in ('all', 'blind', 'open_book', 'strict')}
        confs = [r['confidence'] for r in picks.values() if r.get('confidence') is not None]
        stats['meta'] = dict(items_seen=len(rows), invalid_picks=invalid, errors=errors.get(model, 0),
                             mean_confidence=round(sum(confs) / len(confs), 1) if confs else None)
        board[model] = stats
    return board


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--results', default=str(BENCH / 'results.jsonl'))
    ap.add_argument('--labels', default=str(BENCH / 'labels.jsonl'))
    ap.add_argument('--out', default=str(BENCH / 'leaderboard.json'))
    a = ap.parse_args()
    labels = sorted(load_jsonl(a.labels), key=lambda x: x['id'])
    results = load_jsonl(a.results)
    board = score_results(labels, results)

    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(board, ensure_ascii=False, indent=1), encoding='utf-8')

    print('=== BLIND (' + BLIND_FROM + ' .. end; model knowledge cutoff 2025-05) ===')
    print(format_table(board, 'blind'))
    print('\n=== OPEN BOOK (before ' + BLIND_FROM + ') ===')
    print(format_table(board, 'open_book'))
    print('\n=== STRICT (' + STRICT_FROM + ' .. end; after 2026-06) ===')
    print(format_table(board, 'strict'))
    print('\nwritten', a.out)


if __name__ == '__main__':
    main()
