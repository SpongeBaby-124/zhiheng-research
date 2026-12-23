"""Real-data backtest of the engine AS CONFIGURED (configs/binance-spot-7d.json).

Inputs given to the engine in production:
  * universe: the 15 spot symbols in the config
  * per symbol daily klines (close) -> ret7d_closed = close[d]/close[d-7]-1, available at d close
  * deterministic ranking (context.compare): highest metric wins; tie -> alphabetical
Execution (engine does not trade; this is the backtest assumption):
  * signal computed at close of day d, filled at close of day d+1 (one-day lag); 0.1% fee per side on every switch
  * weekly mode: re-rank every 7 days; daily mode: re-rank every day, switch only when top1 changes
Benchmarks: BTC hold, equal-weight (weekly rebalanced, same fees).
"""
from __future__ import annotations
import json, math, statistics as st
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT.parent / 'data' / 'eval'
CFG = json.loads((ROOT / 'configs' / 'binance-spot-7d.json').read_text(encoding='utf-8'))
FEE = 0.001
WINDOW = 7


def load_series():
    ser = {}
    for sym in CFG['universe']:
        p = EVAL / f'klines-{sym}.json'
        if not p.exists():
            continue
        rows = json.loads(p.read_text(encoding='utf-8'))['rows']
        ser[sym] = {int(r[0]) // 86400000: float(r[4]) for r in rows}
    return ser


def metric_at(ser, sym, d):
    c = ser[sym]
    if d not in c or d - WINDOW not in c:
        return None
    return round(c[d] / c[d - WINDOW] - 1, 8)


def top1(ser, d):
    cand = []
    for s in ser:
        v = metric_at(ser, s, d)
        if v is not None:
            cand.append((v, s))
    if not cand:
        return None
    cand.sort(key=lambda x: x[1])
    cand.sort(key=lambda x: x[0], reverse=True)
    return cand[0][1]


def weekly_d1(ser, rebal, universe=None):
    """Strict convention used by the bench: signal at Wed close d -> buy at d+1 close -> sell at d+8 close."""
    import datetime
    universe = universe or list(ser)
    eq = 1.0; peak = 1.0; mdd = 0.0; prev = None; switches = 0; rets = []
    for d in rebal:
        cand = [(metric_at(ser, s, d), s) for s in universe if metric_at(ser, s, d) is not None]
        if not cand:
            continue
        cand.sort(key=lambda x: x[1]); cand.sort(key=lambda x: x[0], reverse=True)
        sym = cand[0][1]
        if d + 1 not in ser[sym] or d + 8 not in ser[sym]:
            continue
        r = ser[sym][d + 8] / ser[sym][d + 1] - 1
        if sym != prev:
            r -= FEE * (2 if prev else 1); switches += 1
        prev = sym; rets.append(r); eq *= 1 + r
        peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
    sd = st.stdev(rets) if len(rets) > 1 else 0.0; mean = sum(rets) / len(rets); yrs = len(rets) / 52
    return dict(total=round(eq - 1, 4), cagr=round(eq ** (1 / yrs) - 1, 4) if eq > 0 else -1,
                sharpe=round(mean / sd * math.sqrt(52), 2) if sd else None,
                mdd=round(mdd, 4), switches=switches, weeks=len(rets))


def run(ser, days, mode):
    """Return dict with series of daily returns, switch count, holdings.

    信号在 d 收盘算出，次日 d+1 收盘才成交，吃下 (d+1, d+2] 的收益（与 weekly_d1 / simworld 口径一致）。
    """
    eq = 1.0; peak = 1.0; mdd = 0.0; rets = []; switches = 0
    held = None; sig = None; prev_sig = None
    for i, d in enumerate(days[:-1]):
        new = prev_sig            # 昨天收盘算出的信号，今天收盘成交
        if new and new != held:
            switches += 1
        r = 0.0
        if new and d in ser[new] and d + 1 in ser[new]:
            r = ser[new][d + 1] / ser[new][d] - 1
            if new != held:
                r -= FEE * (2 if held else 1)
        if new != held:
            held = new
        rets.append(r)
        eq *= 1 + r
        peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
        if mode == 'daily' or i % 7 == 0:
            s = top1(ser, d)
            if s:
                sig = s
        prev_sig = sig
    sd = st.stdev(rets) if len(rets) > 1 else 0.0; mean = sum(rets) / len(rets)
    yrs = len(rets) / 365
    return dict(total=round(eq - 1, 4), cagr=round((eq ** (1 / yrs) - 1), 4) if eq > 0 else -1,
                vol=round(sd * math.sqrt(365), 4),
                sharpe=round(mean / sd * math.sqrt(365), 2) if sd else None,
                mdd=round(mdd, 4), switches=switches,
                fee_pct=round(switches * FEE * 2 * 100, 1))


def bench_btc(ser, days):
    eq = 1.0; peak = 1.0; mdd = 0.0; rets = []
    for d in days[:-1]:
        r = 0.0
        if d in ser['BTCUSDT'] and d + 1 in ser['BTCUSDT']:
            r = ser['BTCUSDT'][d + 1] / ser['BTCUSDT'][d] - 1
        rets.append(r); eq *= 1 + r; peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
    sd = st.stdev(rets) if len(rets) > 1 else 0.0; mean = sum(rets) / len(rets); yrs = len(rets) / 365
    return dict(total=round(eq - 1, 4), cagr=round(eq ** (1 / yrs) - 1, 4), vol=round(sd * math.sqrt(365), 4),
                sharpe=round(mean / sd * math.sqrt(365), 2), mdd=round(mdd, 4))


def bench_ew(ser, days):
    """等权基线：每周再平衡到等权，期间权重漂移，并按真实换手扣费（含首次建仓）。"""
    eq = 1.0; peak = 1.0; mdd = 0.0; rets = []
    held = {}
    for i, d in enumerate(days[:-1]):
        avail = [s for s in ser if d in ser[s] and d + 1 in ser[s]]
        if not avail:
            rets.append(0.0)
            continue
        cost = 0.0
        if i % 7 == 0 or not held:
            w_new = {s: 1.0 / len(avail) for s in avail}
            cost = FEE * sum(abs(w_new.get(s, 0.0) - held.get(s, 0.0)) for s in set(w_new) | set(held))
            held = w_new
        r_by = {s: (ser[s][d + 1] / ser[s][d] - 1 if d in ser[s] and d + 1 in ser[s] else None) for s in held}
        gross = sum(w * r_by[s] for s, w in held.items() if r_by[s] is not None)
        grown = {s: w * (1 + (r_by[s] if r_by[s] is not None else 0.0)) for s, w in held.items()}
        tot = sum(grown.values())
        held = {s: v / tot for s, v in grown.items()} if tot > 0 else {}
        r = gross - cost
        rets.append(r); eq *= 1 + r; peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
    sd = st.stdev(rets) if len(rets) > 1 else 0.0; mean = sum(rets) / len(rets); yrs = len(rets) / 365
    return dict(total=round(eq - 1, 4), cagr=round(eq ** (1 / yrs) - 1, 4), vol=round(sd * math.sqrt(365), 4),
                sharpe=round(mean / sd * math.sqrt(365), 2) if sd else None, mdd=round(mdd, 4))


def main():
    ser = load_series()
    # common day range: start when at least 8 days of BTC data exist (metric window)
    first = min(min(v) for v in ser.values())
    last = max(max(v) for v in ser.values())
    days = list(range(first + WINDOW, last))
    out = {
        'universe': list(ser), 'days': len(days),
        'range': (days[0], days[-1]), 'fee_per_side': FEE, 'window_days': WINDOW,
        'engine_weekly': run(ser, days, 'weekly'),
        'engine_daily': run(ser, days, 'daily'),
        'btc_hold': bench_btc(ser, days),
        'equal_weight': bench_ew(ser, days),
    }
    # blind sub-period (2025-06-01 ..)
    import datetime
    blind_start = int(datetime.datetime(2025, 6, 1, tzinfo=datetime.timezone.utc).timestamp()) // 86400
    bdays = [d for d in days if d >= blind_start]
    out['blind_weekly'] = run(ser, bdays, 'weekly')
    out['blind_daily'] = run(ser, bdays, 'daily')
    out['blind_btc'] = bench_btc(ser, bdays)
    out['blind_ew'] = bench_ew(ser, bdays)
    # strict convention + concentration check (drop ZEC)
    import datetime
    rebal = [d for d in days if datetime.datetime.fromtimestamp(d * 86400, datetime.UTC).weekday() == 2 and d + 8 < last]
    brebal = [d for d in rebal if d >= blind_start]
    out['weekly_d1'] = weekly_d1(ser, rebal)
    out['weekly_d1_no_zec'] = weekly_d1(ser, rebal, [s for s in ser if s != 'ZECUSDT'])
    out['weekly_d1_blind'] = weekly_d1(ser, brebal)
    out['weekly_d1_blind_no_zec'] = weekly_d1(ser, brebal, [s for s in ser if s != 'ZECUSDT'])
    for y in (2024, 2025, 2026):
        ry = [d for d in rebal if datetime.datetime.fromtimestamp(d * 86400, datetime.UTC).year == y]
        out[f'weekly_d1_{y}'] = weekly_d1(ser, ry)
    (ROOT / 'docs' / 'engine-real-backtest.json').write_text(json.dumps(out, indent=1), encoding='utf-8')
    for k, v in out.items():
        if isinstance(v, dict):
            print(k, v)
    return out


if __name__ == '__main__':
    main()
