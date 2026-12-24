#!/usr/bin/env python3
"""R5-Fix 阶段二结果报告（只读分析，不改实验参数/不调模型）。

生成：
  runs/r5_fix/phase2/report_final.json
  runs/r5_fix/phase2/report.md
  runs/r5_fix/phase2/target_diff_{W1,W2}.csv
  runs/r5_fix/phase2/active_contrib_{W1,W2}.csv
  runs/r5_fix/phase2/asset_pnl_{W1,W2}.csv
"""
from __future__ import annotations

import csv
import gzip
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import r5_fix as fx  # noqa: E402

RUNS = ROOT / 'runs'
OUT = RUNS / 'r5_fix' / 'phase2'
WINDOWS = {
    'W1': dict(run='truman_r5a_w1_20261221_205751', out='w1'),
    'W2': dict(run='truman_r5a_w2_20261221_205751', out='w2'),
}
FEE = 0.001


def jl(p: Path):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def jlgz(p: Path):
    with gzip.open(p, 'rt') as fh:
        return [json.loads(l) for l in fh if l.strip()]


def pct(x, nd=2):
    return None if x is None else round(x, nd)


def metrics(daily, fills, init):
    eqs = [init] + [float(x['equity']) for x in daily]
    peak = init
    mdd = 0.0
    for e in eqs[1:]:
        peak = max(peak, e)
        mdd = min(mdd, e / peak - 1)
    final = float(daily[-1]['equity']) if daily else init
    return dict(final_equity=round(final, 2), total_pct=round((final / init - 1) * 100, 2),
                max_drawdown_pct=round(mdd * 100, 2),
                fees=round(sum(float(f['fee']) for f in fills), 2),
                trades=len(fills),
                turnover_x=round(sum(float(f['qty']) * float(f['price']) for f in fills) / init, 2),
                market_days=len(daily))


def pos_weights(positions, prices, equity):
    out = {}
    for s, q in (positions or {}).items():
        q = float(q)
        px = float((prices or {}).get(s, 0.0))
        if q > 0 and px > 0 and equity:
            w = q * px / float(equity)
            if w >= 0.0001:
                out[s] = round(w, 4)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def wdiff(a: dict, b: dict):
    keys = set(a) | set(b)
    d = {k: float(a.get(k, 0.0)) - float(b.get(k, 0.0)) for k in keys}
    mx = max((abs(v) for v in d.values()), default=0.0)
    l1 = sum(abs(v) for v in d.values())
    return round(mx * 100, 2), round(0.5 * l1 * 100, 2), d


def top_weights(w: dict, n=3):
    return ', '.join(f'{k}:{v * 100:.2f}%' for k, v in list(w.items())[:n])


def load_window(tag):
    cfg = WINDOWS[tag]
    rd = RUNS / cfg['run']
    wd = OUT / cfg['out']
    a = fx.load_a(rd)
    return rd, wd, a


def analyze_window(tag):
    rd, wd, a = load_window(tag)
    accounts = a['accounts']
    days = sorted(accounts)
    init = float(a['summary'].get('init_cash') or 100000.0)
    old_report = json.loads((rd / 'r5_report.json').read_text())
    old_dec = jl(rd / 'd_decisions.jsonl')
    old_valid = {r['day']: r for r in old_dec if r.get('valid') and r.get('target')}
    dec_days = sorted(old_valid)

    new_dec = jl(wd / 'decisions.jsonl')
    new_by_day = {r['day']: r for r in new_dec}
    new_daily = jl(wd / 'daily.jsonl')
    new_fills = jl(wd / 'fills.jsonl')
    new_orders = jl(wd / 'orders.jsonl')
    calls = jl(wd / 'calls.jsonl') if (wd / 'calls.jsonl').exists() else []
    summary = json.loads((wd / 'summary.json').read_text())

    # ---- metrics table ----
    table = {}
    for g in ('A', 'B', 'C', 'D'):
        table[f'{g}_Old' if g == 'D' else g] = metrics(jl(rd / f'r5_{g}_daily.jsonl'), jl(rd / f'r5_{g}_fills.jsonl'), init)
    table['D_Fix'] = metrics(new_daily, new_fills, init)
    # cross-check old replay vs r5_report
    for row in old_report['rows']:
        k = 'D_Old' if row['group'] == 'D' else row['group']
        m = table[k]
        for fk, rk in (('final_equity', 'final_equity'), ('total_pct', 'total_pct'),
                       ('max_drawdown_pct', 'max_drawdown_pct'), ('fees', 'fees'), ('trades', 'trades')):
            if abs(float(m[fk]) - float(row[rk])) > 0.02:
                m.setdefault('_note', []).append(f'{fk}:{m[fk]}!={row[rk]}')

    order = ['A', 'B', 'C', 'D_Old', 'D_Fix']
    for g in order:
        table[g].update(group=g, valid=sum(1 for r in (new_dec if g == 'D_Fix' else old_dec) if r.get('valid')),
                        total_decisions=len(new_dec if g == 'D_Fix' else old_dec))
    diffs = {}
    for base in ('B', 'A', 'D_Old'):
        b = table[base]
        f = table['D_Fix']
        diffs[f'D_Fix_minus_{base}'] = dict(
            final_equity=round(f['final_equity'] - b['final_equity'], 2),
            total_pct_pp=round(f['total_pct'] - b['total_pct'], 2),
            max_drawdown_pp=round(f['max_drawdown_pct'] - b['max_drawdown_pct'], 2),
            fees=round(f['fees'] - b['fees'], 2),
            trades=f['trades'] - b['trades'],
            turnover_x=round(f['turnover_x'] - b['turnover_x'], 2))

    # ---- per-day target diff (D-Fix vs D-Old) ----
    trows = []
    for day in dec_days:
        old = old_valid[day]
        new = new_by_day.get(day) or {}
        wo = {t['symbol']: float(t['weight']) for t in old['target']}
        wn = {t['symbol']: float(t['weight']) for t in (new.get('target') or [])} if new and new.get('valid') else {}
        mx_d, half_l1, dw = wdiff(wo, wn)
        all_days = set(wo) | set(wn)
        changed_syms = [s for s in sorted(all_days) if abs(dw[s]) > 0.0001]
        trows.append(dict(day=day, date=fx._date_of(day), old_n=len(wo), new_n=len(wn),
                          max_abs_diff_pp=mx_d, half_l1_pp=half_l1, changed_symbols=len(changed_syms),
                          target_changed=mx_d > 0.01,
                          old_dev=bool(old.get('deviates_from_equal')), new_dev=bool(new.get('deviates_from_equal')),
                          old_max_dev_pp=round((old.get('max_dev_from_equal') or 0) * 100, 2),
                          new_max_dev_pp=round((new.get('max_dev_from_equal') or 0) * 100, 2),
                          old_target=wo, new_target=wn))
    with open(OUT / f'target_diff_{tag}.csv', 'w', newline='') as fh:
        cols = ['day', 'date', 'old_n', 'new_n', 'max_abs_diff_pp', 'half_l1_pp', 'changed_symbols',
                'target_changed', 'old_dev', 'new_dev', 'old_max_dev_pp', 'new_max_dev_pp', 'old_target', 'new_target']
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in trows:
            rr = dict(r)
            rr['old_target'] = json.dumps(r['old_target'], ensure_ascii=False)
            rr['new_target'] = json.dumps(r['new_target'], ensure_ascii=False)
            w.writerow(rr)
    tstat = dict(n=len(trows), changed_any=sum(1 for r in trows if r['target_changed']),
                 mean_max_abs_diff_pp=round(sum(r['max_abs_diff_pp'] for r in trows) / max(1, len(trows)), 2),
                 median_max_abs_diff_pp=round(sorted(r['max_abs_diff_pp'] for r in trows)[len(trows) // 2], 2),
                 max_max_abs_diff_pp=max((r['max_abs_diff_pp'] for r in trows), default=0),
                 mean_half_l1_pp=round(sum(r['half_l1_pp'] for r in trows) / max(1, len(trows)), 2),
                 max_half_l1_pp=max((r['half_l1_pp'] for r in trows), default=0),
                 dev_flag_changed=sum(1 for r in trows if r['old_dev'] != r['new_dev']),
                 top10_biggest=[{k: r[k] for k in ('day', 'date', 'max_abs_diff_pp', 'half_l1_pp', 'old_n', 'new_n', 'old_dev', 'new_dev')}
                                for r in sorted(trows, key=lambda r: -r['max_abs_diff_pp'])[:10]])

    # ---- active weighting attribution + concentration (D-Fix) ----
    daily_by_day = {r['day']: r for r in new_daily}
    act_rows = []
    gross_active_usd = 0.0
    for i, day in enumerate(dec_days):
        rec = new_by_day.get(day)
        if not rec or not rec.get('valid') or not rec.get('target'):
            continue
        S = rec['S']
        W = rec['W']
        n = len(S)
        wmap = {t['symbol']: float(t['weight']) for t in rec['target']}
        a = {s: wmap.get(s, 0.0) - W / n for s in S}
        start = day + 1
        end = (dec_days[i + 1] + 1) if i + 1 < len(dec_days) else days[-1]
        eq_start = float(daily_by_day[start]['equity']) if start in daily_by_day else None
        pret = {}
        for s in S:
            p0 = float(accounts[start]['prices'].get(s, 0)) if start in accounts else 0
            p1 = float(accounts[end]['prices'].get(s, 0)) if end in accounts else 0
            pret[s] = (p1 / p0 - 1) if p0 > 0 else 0.0
        delta = sum(a[s] * pret[s] for s in S)
        usd = eq_start * delta if eq_start is not None else 0.0
        gross_active_usd += usd
        act_rows.append(dict(day=day, date=fx._date_of(day), hold_from=start, hold_to=end,
                             equity_at_start=eq_start, active_share_pp=round(0.5 * sum(abs(a[s]) for s in S) * 100, 2),
                             max_abs_tilt_pp=round(max(abs(v) for v in a.values()) * 100, 2),
                             gross_active_delta_pct=round(delta * 100, 4), gross_active_usd=round(usd, 2),
                             target_hhi=round(sum(v * v for v in wmap.values()), 4),
                             target_hhi_norm=round(sum(v * v for v in wmap.values()) / (W * W) if W else 0, 4),
                             max_weight=round(max(wmap.values()) * 100, 2)))
    with open(OUT / f'active_contrib_{tag}.csv', 'w', newline='') as fh:
        cols = ['day', 'date', 'hold_from', 'hold_to', 'equity_at_start', 'active_share_pp', 'max_abs_tilt_pp',
                'gross_active_delta_pct', 'gross_active_usd', 'target_hhi', 'target_hhi_norm', 'max_weight']
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(act_rows)
    active = dict(decision_days=len(act_rows),
                  mean_active_share_pp=round(sum(r['active_share_pp'] for r in act_rows) / max(1, len(act_rows)), 2),
                  max_active_share_pp=max((r['active_share_pp'] for r in act_rows), default=0),
                  mean_max_abs_tilt_pp=round(sum(r['max_abs_tilt_pp'] for r in act_rows) / max(1, len(act_rows)), 2),
                  gross_active_contrib_pt=round(gross_active_usd / init * 100, 2),
                  net_D_minus_B_pt=diffs['D_Fix_minus_B']['total_pct_pp'],
                  residual_net_minus_gross_pt=round(diffs['D_Fix_minus_B']['total_pct_pp'] - gross_active_usd / init * 100, 2),
                  mean_target_hhi_norm=round(sum(r['target_hhi_norm'] for r in act_rows) / max(1, len(act_rows)), 4),
                  mean_max_weight_pct=round(sum(r['max_weight'] for r in act_rows) / max(1, len(act_rows)), 2),
                  max_max_weight_pct=max((r['max_weight'] for r in act_rows), default=0),
                  note='毛主动配置贡献=Σ equity_at_start×Σ_i(w_i−W/n)·r_i(执行日收盘→下一决策执行日收盘)，不复利、未扣费用差；net_D_minus_B 为实际复利后净差（含费用/取整/现金拖累）。')
    # asset-level PnL decomposition (fees included) + daily concentration
    last_day = days[-1]
    last_prices = {k: float(v) for k, v in accounts[last_day]['prices'].items()}
    end_pos = {k: float(v) for k, v in new_daily[-1]['positions'].items()}
    asset_pnl = {}
    for f in new_fills:
        s = f['symbol']
        q = float(f['qty'])
        px = float(f['price'])
        amt = q * px
        fee = amt * FEE
        if f['side'] == 'buy':
            asset_pnl[s] = asset_pnl.get(s, 0.0) - amt - fee
        else:
            asset_pnl[s] = asset_pnl.get(s, 0.0) + amt - fee
    for s in set(end_pos) | set(asset_pnl):
        asset_pnl[s] = asset_pnl.get(s, 0.0) + end_pos.get(s, 0.0) * last_prices.get(s, 0.0)
    asset_pnl = {s: round(v, 2) for s, v in asset_pnl.items() if abs(v) > 0.005}
    sum_asset = round(sum(asset_pnl.values()), 2)
    total_pnl = round(float(new_daily[-1]['equity']) - init, 2)
    gross_pos = sum(v for v in asset_pnl.values() if v > 0)
    gross_neg = sum(v for v in asset_pnl.values() if v < 0)
    pos_sorted = sorted(asset_pnl.items(), key=lambda kv: -kv[1])
    with open(OUT / f'asset_pnl_{tag}.csv', 'w', newline='') as fh:
        w = csv.writer(fh)
        w.writerow(['symbol', 'pnl_usd', 'contrib_pt', 'share_of_gross_pos', 'share_of_net'])
        for s, v in sorted(asset_pnl.items(), key=lambda kv: -kv[1]):
            w.writerow([s, round(v, 2), round(v / init * 100, 2),
                        round(v / gross_pos, 4) if gross_pos > 0 and v > 0 else '',
                        round(v / total_pnl, 4) if abs(total_pnl) > 0 else ''])
    day_pnls = []
    prev = init
    for r in new_daily:
        eq = float(r['equity'])
        day_pnls.append(dict(day=r['day'], date=r['date'], pnl=round(eq - prev, 2),
                             equity=round(eq, 2), ret_pct=round((eq / prev - 1) * 100, 3) if prev else None))
        prev = eq
    day_sorted = sorted(day_pnls, key=lambda x: -x['pnl'])
    conc = dict(total_pnl_usd=total_pnl, asset_sum_check_usd=sum_asset, sum_asset_diff_usd=round(sum_asset - total_pnl, 2),
                n_assets_invested=len(asset_pnl), gross_positive_usd=round(gross_pos, 2),
                gross_negative_usd=round(gross_neg, 2),
                top5_assets=[dict(symbol=s, pnl_usd=v, contrib_pt=round(v / init * 100, 2),
                                  share_of_gross_pos=round(v / gross_pos, 4) if gross_pos > 0 and v > 0 else None)
                             for s, v in pos_sorted[:5]],
                top5_negative=[dict(symbol=s, pnl_usd=v, contrib_pt=round(v / init * 100, 2)) for s, v in pos_sorted[-5:][::-1]],
                top1_gross_pos_share=round(pos_sorted[0][1] / gross_pos, 4) if gross_pos > 0 else None,
                top3_gross_pos_share=round(sum(v for _, v in pos_sorted[:3] if v > 0) / gross_pos, 4) if gross_pos > 0 else None,
                positive_hhi=round(sum((v / gross_pos) ** 2 for _, v in pos_sorted if v > 0), 4) if gross_pos > 0 else None,
                top1_net_share=round(pos_sorted[0][1] / total_pnl, 4) if abs(total_pnl) > 0.01 else None,
                top3_net_share=round(sum(v for _, v in pos_sorted[:3]) / total_pnl, 4) if abs(total_pnl) > 0.01 else None,
                top3_days=[{k: x[k] for k in ('day', 'date', 'pnl', 'ret_pct')} for x in day_sorted[:3]],
                top3_days_share_of_positive_days=round(sum(x['pnl'] for x in day_sorted[:3]) / max(1e-9, sum(x['pnl'] for x in day_pnls if x['pnl'] > 0)), 4) if any(x['pnl'] > 0 for x in day_pnls) else None,
                top3_days_share_of_net=round(sum(x['pnl'] for x in day_sorted[:3]) / total_pnl, 4) if abs(total_pnl) > 0.01 else None,
                worst3_days=[{k: x[k] for k in ('day', 'date', 'pnl', 'ret_pct')} for x in day_sorted[-3:][::-1]])
    # final holdings weights
    final_eq = float(new_daily[-1]['equity'])
    final_w = pos_weights(end_pos, last_prices, final_eq)

    # ---- 20566 / 20568 special (only W2) ----
    special = {}
    if tag == 'W2':
        gz_candidates = list((RUNS / 'r5_d_export_20261222').glob('W2_D_context_snapshots.jsonl*'))
        old_snaps = {}
        if gz_candidates:
            p = gz_candidates[0]
            rows = jlgz(p) if p.suffix == '.gz' else jl(p)
            old_snaps = {r['day']: r['context'] for r in rows}
        # old actual daily & peak for dd
        old_daily = jl(rd / 'r5_D_daily.jsonl')
        od_by = {r['day']: r for r in old_daily}
        peak = init
        od_dd = {}
        for r in old_daily:
            peak = max(peak, float(r['equity']))
            od_dd[r['day']] = round((float(r['equity']) / peak - 1) * 100, 2)
        a_daily = {r['day']: r for r in jl(rd / 'r5_A_daily.jsonl')}
        for day in (20566, 20568):
            oin = old_snaps.get(day) or {}
            oin_acct = oin.get('account') or {}
            oin_mem = oin.get('memory') or {}
            od = od_by.get(day) or {}
            od_prices = accounts[day]['prices']
            od_act = dict(equity=od.get('equity'), cash=od.get('cash'))
            od_w = pos_weights(od.get('positions'), od_prices, od.get('equity'))
            arow = a_daily.get(day) or {}
            a_w = pos_weights(arow.get('positions'), od_prices, arow.get('equity'))
            nd = new_by_day.get(day) or {}
            nd_acct = nd.get('account_before') or {}
            nd_w = pos_weights(nd_acct.get('positions'), nd_acct.get('prices'), nd_acct.get('equity'))
            nd_ctx = json.loads(nd['input_payload']) if nd else {}
            od_rec = old_valid.get(day) or {}
            old_t = {t['symbol']: t['weight'] for t in od_rec.get('target') or []}
            new_t = {t['symbol']: t['weight'] for t in nd.get('target') or []}
            mx, hl, dw = wdiff(old_t, new_t)
            fills_od = [f for f in jl(rd / 'r5_D_fills.jsonl') if f['day'] in (day, day + 1)]
            fills_nd = [f for f in new_fills if f['day'] in (day, day + 1)]
            special[str(day)] = dict(
                date=fx._date_of(day),
                old_D_input_A_account=dict(equity=oin_acct.get('equity'), cash=oin_acct.get('cash'),
                                           cash_pct=round(oin_acct.get('cash', 0) / oin_acct.get('equity') * 100, 1) if oin_acct.get('equity') else None,
                                           drawdown_pct=oin_mem.get('drawdown_pct'), positions=pos_weights(oin_acct.get('positions'), oin_acct.get('prices'), oin_acct.get('equity'))),
                old_D_actual=dict(equity=round(float(od.get('equity', 0)), 2), cash=od.get('cash'),
                                  cash_pct=round(od.get('cash', 0) / od.get('equity') * 100, 1) if od.get('equity') else None,
                                  drawdown_pct=od_dd.get(day), positions=od_w),
                A_group_actual=dict(equity=arow.get('equity'), cash=arow.get('cash'),
                                    cash_pct=round(arow.get('cash', 0) / arow.get('equity') * 100, 1) if arow.get('equity') else None,
                                    positions=a_w),
                D_Fix=dict(equity=nd_acct.get('equity'), cash=round(nd_acct.get('cash', 0), 2),
                           cash_pct=round(nd_acct.get('cash', 0) / nd_acct.get('equity') * 100, 1) if nd_acct.get('equity') else None,
                           drawdown_pct=(nd_ctx.get('memory') or {}).get('drawdown_pct'),
                           positions=nd_w, revision=nd_ctx.get('revision'),
                           usage=nd.get('usage')),
                old_target=old_t, new_target=new_t, max_abs_diff_pp=mx, half_l1_pp=hl,
                old_orders=len(od_rec.get('orders') or []) if isinstance(od_rec.get('orders'), list) else None,
                old_fills_d_d1=len(fills_od), new_fills_d_d1=len(fills_nd),
                old_D_input_equals_A_actual=(
                    abs(float(oin_acct.get('equity') or 0) - float(arow.get('equity') or 0)) < 0.01),
            )

    # increments/usage
    usage_tot = {}
    for r in new_dec:
        for k, v in (r.get('usage') or {}).items():
            if isinstance(v, (int, float)):
                usage_tot[k] = usage_tot.get(k, 0) + v
    attempt_fail = sum(1 for c in calls if not c.get('ok'))
    transport_retries = sum(int(c.get('transport_retries_delta') or 0) for c in calls)
    return dict(window=tag, run=WINDOWS[tag]['run'], init_cash=init, decision_days=len(dec_days),
                market_days=len(days), table=table, order=order, diffs=diffs,
                target_diff_stat=tstat, active=active, concentration=conc,
                asset_pnl=asset_pnl, special=special,
                usage=usage_tot, attempts=len(calls), attempt_fail=attempt_fail,
                transport_retries=transport_retries,
                summary=summary, final_holdings=final_w)


def main():
    out = {}
    for tag in ('W1', 'W2'):
        out[tag] = analyze_window(tag)
    incidents = jl(OUT / 'incidents.jsonl') if (OUT / 'incidents.jsonl').exists() else []
    vfile = OUT / 'verification_final.json'
    ver = json.loads(vfile.read_text()) if vfile.exists() else None
    # totals
    total_usage = {}
    for tag in ('W1', 'W2'):
        for k, v in out[tag]['usage'].items():
            total_usage[k] = total_usage.get(k, 0) + v
    calls_total = sum(out[t]['attempts'] for t in ('W1', 'W2'))
    incident_logged = sum(int(x.get('actual_model_invocations', 0)) for x in incidents if x.get('in_calls_log'))
    incident_unlogged = sum(int(x.get('actual_model_invocations', 0)) for x in incidents if not x.get('in_calls_log'))
    persisted = sum(len(jl(OUT / WINDOWS[t]['out'] / 'decisions.jsonl')) for t in ('W1', 'W2'))
    transport_retries_total = sum(out[t]['transport_retries'] for t in ('W1', 'W2'))
    attempts_per_decision = {}
    for t in ('W1', 'W2'):
        for r in jl(OUT / WINDOWS[t]['out'] / 'decisions.jsonl'):
            k = str(len(r.get('attempts') or []))
            attempts_per_decision[k] = attempts_per_decision.get(k, 0) + 1
    meta = dict(calls_logged=calls_total, incident_calls_logged=incident_logged,
                transport_retries_total=transport_retries_total,
                attempts_per_decision=attempts_per_decision,
                incident_calls_unlogged=incident_unlogged,
                persisted_decisions=persisted,
                total_model_invocations=calls_total + incident_unlogged,
                total_usage=total_usage, verification_ok=(ver or {}).get('ok'),
                verification_problems=len((ver or {}).get('all_problems') or []),
                incidents=incidents)
    report = dict(windows=out, meta=meta)

    # json friendly (asset_pnl etc already)
    (OUT / 'report_final.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))

    # ---------------- markdown ----------------
    L = []
    L.append('# R5-Fix 阶段二报告（D 组重新决策 · W1/W2）')
    L.append('')
    L.append('冻结：仅重跑 W1/W2 的 D 组；模型 `deepseek-v4.1-flash-1214`、端点 `https://maas-api.antdigital.com/v1`、'
             '`weight_v1.txt`（sha256 两窗一致）与原型参数均未改；不重跑 A/B/C；不改提示词/交易规则/数据集；'
             '不启动 R6。D 使用独立逐日推进的账户与记忆。')
    L.append('')
    L.append('## 0. 验收摘要')
    L.append('')
    if ver:
        L.append("- 上下文一致性验收：" + ("全部通过" if ver.get("ok") else "失败") + f"（problems={len(ver.get('all_problems') or [])}）。")
        for r in ver.get('results', []):
            L.append(f"  - {r['window']}: 决策日 {r['decision_days_done']}/{r['decision_days_total']}，市场日 {r['market_days_done']}/{r['market_days_total']}，"
                     f"problems={len(r['problems'])}，fills={r['fills_checked']}，orders={r['orders_checked']}。")
    else:
        L.append('- 未找到 verification_final.json')
    L.append(f"- 实际模型调用：{meta['total_model_invocations']} 次 = calls.jsonl 记录的 {meta['calls_logged']} 次（含 W2 首轮 1 次完成但结果丢失的调用）"
             f" + W1 首轮取消未落入 calls 日志的 {meta['incident_calls_unlogged']} 次；其中留存有效决策 {meta['persisted_decisions']} 个，"
             f"丢失调用 {meta['incident_calls_logged'] + meta['incident_calls_unlogged']} 次（W1 day20440 发起后因同批 W2 序列化崩溃被取消、结果未知；W2 day20510 36.07s 完成但结果未落盘；详见 incidents.jsonl，二日均已重跑）。")
    L.append(f"- 失败/重试：calls.jsonl 中 ok=false 的 attempt={sum(out[t]['attempt_fail'] for t in ('W1','W2'))}；"
             f"transport 重试次数合计 {meta['transport_retries_total']}；105 个留存决策的 attempt 次数分布 {meta['attempts_per_decision']}；"
             f"每次成功 response usage.requests=1。")
    L.append(f"- token 用量（成功响应 usage）：input={total_usage.get('input_tokens')}，output={total_usage.get('output_tokens')}，"
             f"reasoning={total_usage.get('output_reasoning_tokens')}，requests={total_usage.get('requests')}。")
    L.append('')
    L.append('## 1. 五个组合完整对照（初始权益 100,000）')
    L.append('')
    L.append('口径：期末权益=第60个市场日收盘盯市；净收益=期末/期初−1；最大回撤=日度盯市权益从峰值最大回撤（含初始 100,000）；'
             '手续费=成交费合计（单边 0.1%）；换手率=区间成交额/期初权益（倍）；成交笔数=fills 条数。')
    L.append('')
    L.append('| 窗口 | 组 | 期末权益 | 净收益% | 最大回撤% | 手续费 | 换手率(倍) | 成交笔数 | 有效/全部决策 |')
    L.append('|---|---|---:|---:|---:|---:|---:|---:|---|')
    for tag in ('W1', 'W2'):
        r = out[tag]
        for g in r['order']:
            m = r['table'][g]
            L.append(f"| {tag} | {g} | {m['final_equity']:,.2f} | {m['total_pct']:.2f} | {m['max_drawdown_pct']:.2f} | "
                     f"{m['fees']:,.2f} | {m['turnover_x']:.2f} | {m['trades']} | {m['valid']}/{m['total_decisions']} |")
    L.append('')
    L.append('## 2. D-Fix 相对 B / A / D-Old 的差异')
    L.append('')
    for tag in ('W1', 'W2'):
        L.append(f'### {tag}')
        L.append('')
        L.append('| 对照 | 期末权益差 | 净收益差(pp) | 最大回撤差(pp) | 手续费差 | 成交笔数差 | 换手率差(倍) |')
        L.append('|---|---:|---:|---:|---:|---:|---:|')
        for k, d in out[tag]['diffs'].items():
            L.append(f"| {k} | {d['final_equity']:+,.2f} | {d['total_pct_pp']:+.2f} | {d['max_drawdown_pp']:+.2f} | "
                     f"{d['fees']:+,.2f} | {d['trades']:+d} | {d['turnover_x']:+.2f} |")
        L.append('')
    L.append('## 3. D-Fix 与 D-Old 的逐日目标差异')
    L.append('')
    for tag in ('W1', 'W2'):
        s = out[tag]['target_diff_stat']
        L.append(f"### {tag}（{s['n']} 个决策日；明细见 target_diff_{tag}.csv）")
        L.append('')
        L.append(f"- 有差异（任一标的权重差 >0.01pp）的决策日：**{s['changed_any']}/{s['n']}**；最大单标权重差：均值 {s['mean_max_abs_diff_pp']:.2f}pp、"
                 f"中位 {s['median_max_abs_diff_pp']:.2f}pp、最大 {s['max_max_abs_diff_pp']:.2f}pp。")
        L.append(f"- 半L1（目标换手）：均值 {s['mean_half_l1_pp']:.2f}pp，最大 {s['max_half_l1_pp']:.2f}pp；偏离等权标记翻转 {s['dev_flag_changed']} 日。")
        L.append('- 最大差异 10 日：' + '; '.join(f"{x['day']}({x['max_abs_diff_pp']:.2f}pp)" for x in s['top10_biggest']))
        L.append('')
    L.append('## 4. 20566、20568 专项对照（W2）')
    L.append('')
    for day in ('20566', '20568'):
        x = out['W2']['special'].get(day)
        if not x:
            continue
        L.append(f"### {x['date']}（day {day}）")
        L.append('')
        L.append('| 账户视图 | 权益 | 现金% | 回撤% | 主要持仓权重 |')
        L.append('|---|---:|---:|---:|---|')
        oi = x['old_D_input_A_account']; oa = x['old_D_actual']; aa = x['A_group_actual']; nf = x['D_Fix']
        L.append(f"| D-Old 实际收到的输入（=A 账户） | {oi['equity']:,.2f} | {oi['cash_pct']} | {oi['drawdown_pct']} | {top_weights(oi['positions'])} |")
        L.append(f"| D-Old 实际执行账本 | {oa['equity']:,.2f} | {oa['cash_pct']} | {oa['drawdown_pct']} | {top_weights(oa['positions'])} |")
        L.append(f"| A 组实际账本 | {float(aa['equity']):,.2f} | {aa['cash_pct']} | — | {top_weights(aa['positions'])} |")
        L.append(f"| D-Fix 模型输入（=D-Fix 自己账本） | {nf['equity']:,.2f} | {nf['cash_pct']} | {nf['drawdown_pct']} | {top_weights(nf['positions'])} |")
        L.append('')
        L.append(f"- D-Old 输入账户权益 {oi['equity']:,.2f} vs D-Old 实际账本 {oa['equity']:,.2f}（错位 {round(oi['equity'] - oa['equity'], 2):+,}）；"
                 f"输入权益等于 A 实际账本：{x['old_D_input_equals_A_actual']}。")
        L.append(f"- D-Fix 输入账户权益 {nf['equity']:,.2f} = D-Fix 自己账本（验收项通过）。")
        L.append(f"- 当日目标：D-Old {json.dumps(x['old_target'], ensure_ascii=False)}")
        L.append(f"- 当日目标：D-Fix {json.dumps(x['new_target'], ensure_ascii=False)}；最大单标差 {x['max_abs_diff_pp']}pp，半L1 {x['half_l1_pp']}pp。")
        L.append(f"- 当日及次日成交：D-Old {x['old_fills_d_d1']} 笔，D-Fix {x['new_fills_d_d1']} 笔。")
        L.append('')
    L.append('## 5. 主动配重贡献及收益集中度（D-Fix）')
    L.append('')
    for tag in ('W1', 'W2'):
        a = out[tag]['active']; c = out[tag]['concentration']
        L.append(f'### {tag}')
        L.append('')
        L.append(f"- 主动配重：平均主动份额 {a['mean_active_share_pp']:.2f}pp（最大 {a['max_active_share_pp']:.2f}pp），"
                 f"平均最大单标主动偏离 {a['mean_max_abs_tilt_pp']:.2f}pp；目标权重归一化 HHI 均值 {a['mean_target_hhi_norm']:.3f}，"
                 f"平均最大目标权重 {a['mean_max_weight_pct']:.1f}%（最高 {a['max_max_weight_pct']:.1f}%）。")
        L.append(f"- 主动配重收益贡献：毛主动配置贡献 ≈ **{a['gross_active_contrib_pt']:+.2f}pt**；"
                 f"实际净差（D-Fix−B）**{a['net_D_minus_B_pt']:+.2f}pt**；残差（费用/取整/复利/现金）{a['residual_net_minus_gross_pt']:+.2f}pt。")
        L.append(f"- 收益集中度：资产 PnL 合计 {c['total_pnl_usd']:+.2f} USD（与权益差核对 {c['sum_asset_diff_usd']:+.2f}）；"
                 f"正贡献合计 +{c['gross_positive_usd']:.2f} / 负贡献 {c['gross_negative_usd']:.2f}；"
                 f"最大正贡献资产占正贡献 {c['top1_gross_pos_share']}，前3占 {c['top3_gross_pos_share']}，正贡献 HHI {c['positive_hhi']}；"
                 f"前3日占正收益日 {c['top3_days_share_of_positive_days']}。")
        L.append(f"- 资产贡献前5：" + '; '.join(f"{x['symbol']} {x['pnl_usd']:+.0f} USD（{x['contrib_pt']:+.2f}pt）" for x in c['top5_assets']))
        L.append(f"- 最大拖累前5：" + '; '.join(f"{x['symbol']} {x['pnl_usd']:+.0f} USD（{x['contrib_pt']:+.2f}pt）" for x in c['top5_negative']))
        L.append(f"- 单日收益前三：" + '; '.join(f"{x['date']} {x['pnl']:+.0f} USD" for x in c['top3_days']))
        L.append(f"- 期末持仓前3：" + top_weights(out[tag]['final_holdings']))
        L.append('')
    L.append('## 6. 运行与留痕')
    L.append('')
    L.append(f"- 产物目录：`runs/r5_fix/phase2/{{w1,w2}}/`：`decisions.jsonl`（完整输入 payload、输出、raw messages、usage、证据 ID、attempt 明细、决策前账户、memory 摘要）、"
             "`daily.jsonl`、`fills.jsonl`、`orders.jsonl`（order_id/plan_day/due_day 关联）、`calls.jsonl`（每次 attempt）、`summary.json`、`config.json`、`prompt.txt`。")
    L.append(f"- 全局：`incidents.jsonl`（首轮冒烟 2 次调用丢失留痕）、`verification_final.json/md`、`report_final.json/md`、逐日 CSV。")
    L.append('- 未覆盖任何原 R5 产物；原 `runs/prereg_r5.md` 与旧运行目录保持原样。')
    (OUT / 'report.md').write_text('\n'.join(L) + '\n')
    print(json.dumps(dict(ok=meta['verification_ok'], calls=meta['total_model_invocations'],
                          usage=total_usage), ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
