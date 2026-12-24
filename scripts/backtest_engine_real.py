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
from datetime import datetime, timezone
import json, math, statistics as st
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT.parent / 'data' / 'eval'
CFG = json.loads((ROOT / 'configs' / 'binance-spot-7d.json').read_text(encoding='utf-8'))
FEE = 0.001
WINDOW = 7


def load_series():
    ser = {}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    boundary = (now_ms // 86400000) * 86400000
    for sym in CFG['universe']:
        p = EVAL / f'klines-{sym}.json'
        if not p.exists():
            continue
        rows = json.loads(p.read_text(encoding='utf-8'))['rows']
        # 过滤未收盘当日 K 线
        ser[sym] = {int(r[0]) // 86400000: float(r[4]) for r in rows if len(r) <= 6 or int(r[6]) < boundary}
    return ser


def metric_at(ser, sym, d):
    c = ser.get(sym) or {}
    if d not in c or d - WINDOW not in c or c[d - WINDOW] <= 0:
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


def _summary_from_rets(rets, periods_per_year: float, extra: dict | None = None):
    if not rets:
        out = dict(total=0.0, cagr=None, vol=0.0, sharpe=None, mdd=0.0, n=0)
        if extra:
            out.update(extra)
        return out
    eq = 1.0; peak = 1.0; mdd = 0.0
    for r in rets:
        eq = max(0.0, eq * (1 + r))
        peak = max(peak, eq)
        if peak > 0:
            mdd = min(mdd, eq / peak - 1)
    sd = st.stdev(rets) if len(rets) > 1 else 0.0
    mean = sum(rets) / len(rets)
    yrs = len(rets) / periods_per_year
    cagr = round(eq ** (1 / yrs) - 1, 4) if (yrs > 0 and eq > 0) else (-1.0 if eq <= 0 else None)
    out = dict(total=round(eq - 1, 4), cagr=cagr, vol=round(sd * math.sqrt(periods_per_year), 4),
               sharpe=round(mean / sd * math.sqrt(periods_per_year), 2) if sd else None,
               mdd=round(mdd, 4))
    if extra:
        out.update(extra)
    return out


def weekly_d1(ser, rebal, universe=None):
    """Strict convention used by the bench: signal at Wed close d -> buy at d+1 close -> sell at d+8 close."""
    universe = universe or list(ser)
    prev = None; switches = 0; rets = []
    for d in rebal:
        cand = [(metric_at(ser, s, d), s) for s in universe if metric_at(ser, s, d) is not None]
        if not cand:
            continue
        cand.sort(key=lambda x: x[1]); cand.sort(key=lambda x: x[0], reverse=True)
        sym = cand[0][1]
        if d + 1 not in ser.get(sym, {}) or d + 8 not in ser.get(sym, {}) or ser[sym][d + 1] <= 0:
            # 不可交易时清仓转现金并扣平仓费，不免手续费跨周
            cost = FEE if prev else 0.0
            if prev:
                switches += 1
            prev = None
            rets.append(-cost)
            continue
        r = ser[sym][d + 8] / ser[sym][d + 1] - 1
        if sym != prev:
            r -= FEE * (2 if prev else 1); switches += 1
        prev = sym; rets.append(r)
    return _summary_from_rets(rets, 52.0, dict(switches=switches, weeks=len(rets)))


def run(ser, days, mode):
    """信号在 days[0] 起收盘算出，次日 d+1 收盘成交，收益区间严格对齐基线 days[1:-1]。"""
    if len(days) < 2:
        return _summary_from_rets([], 365.0, dict(switches=0, fee_pct=0.0))
    rets = []; switches = 0; fee_sum = 0.0
    held = None
    # 用 days[0] 生成首日建仓信号，避免首日硬插 0 收益与基线错位 1 天
    sig = top1(ser, days[0])
    for i, d in enumerate(days[1:-1], 1):
        target = sig
        r = 0.0
        can_trade = bool(target and d in ser.get(target, {}) and d + 1 in ser.get(target, {}) and ser[target][d] > 0)
        if can_trade:
            r = ser[target][d + 1] / ser[target][d] - 1
            if target != held:
                cost = FEE * (2 if held else 1)
                r -= cost; fee_sum += cost; switches += 1
                held = target
        else:
            # 目标不可交易：若有旧仓则按单边费平仓转现金，绝不免费换仓
            if held is not None:
                r -= FEE; fee_sum += FEE; switches += 1
                held = None
        rets.append(r)
        if mode == 'daily' or i % 7 == 0:
            s = top1(ser, d)
            if s:
                sig = s
    return _summary_from_rets(rets, 365.0, dict(switches=switches, fee_pct=round(fee_sum * 100, 2)))


def bench_btc(ser, days):
    if len(days) < 2 or 'BTCUSDT' not in ser:
        return _summary_from_rets([], 365.0)
    btc = ser['BTCUSDT']
    rets = []
    for d in days[1:-1]:
        r = (btc[d + 1] / btc[d] - 1) if (d in btc and d + 1 in btc and btc[d] > 0) else 0.0
        rets.append(r)
    return _summary_from_rets(rets, 365.0)


def bench_ew(ser, days):
    """等权基线：调仓日仅基于当日已收盘可得标的建仓（无 1 日前视），期间漂移并扣真实换手费。"""
    if len(days) < 2:
        return _summary_from_rets([], 365.0)
    rets = []
    held = {}
    for i, d in enumerate(days[1:-1]):
        # 调仓仅看当日 d 收盘数据（绝不偷看 d+1）
        avail = [s for s in ser if d in ser[s] and ser[s][d] > 0]
        if not avail:
            rets.append(0.0)
            continue
        cost = 0.0
        if i % 7 == 0 or not held:
            w_new = {s: 1.0 / len(avail) for s in avail}
            cost = FEE * sum(abs(w_new.get(s, 0.0) - held.get(s, 0.0)) for s in set(w_new) | set(held))
            held = w_new
        r_by = {s: (ser[s][d + 1] / ser[s][d] - 1 if d in ser[s] and d + 1 in ser[s] and ser[s][d] > 0 else None)
                for s in held}
        gross = sum(w * r_by[s] for s, w in held.items() if r_by[s] is not None)
        grown = {s: w * (1 + (r_by[s] if r_by[s] is not None else 0.0)) for s, w in held.items()}
        tot = sum(grown.values())
        held = {s: v / tot for s, v in grown.items()} if tot > 0 else {}
        rets.append(gross - cost)
    return _summary_from_rets(rets, 365.0)


def main():
    ser = load_series()
    if not ser:
        raise SystemExit('no series found in ' + str(EVAL))
    first = min(min(v) for v in ser.values())
    last = max(max(v) for v in ser.values())
    # range(..., last + 1) 包含最后一日，使 days[:-1] 完整覆盖 (last-1, last]
    days = list(range(first + WINDOW, last + 1))
    out = {
        'universe': list(ser), 'days': len(days),
        'range': (days[0], days[-1]) if days else None, 'fee_per_side': FEE, 'window_days': WINDOW,
        'engine_weekly': run(ser, days, 'weekly'),
        'engine_daily': run(ser, days, 'daily'),
        'btc_hold': bench_btc(ser, days),
        'equal_weight': bench_ew(ser, days),
    }
    blind_start = int(datetime(2025, 6, 1, tzinfo=timezone.utc).timestamp()) // 86400
    bdays = [d for d in days if d >= blind_start]
    out['blind_weekly'] = run(ser, bdays, 'weekly')
    out['blind_daily'] = run(ser, bdays, 'daily')
    out['blind_btc'] = bench_btc(ser, bdays)
    out['blind_ew'] = bench_ew(ser, bdays)
    rebal = [d for d in days if datetime.fromtimestamp(d * 86400, timezone.utc).weekday() == 2 and d + 8 <= last]
    brebal = [d for d in rebal if d >= blind_start]
    out['weekly_d1'] = weekly_d1(ser, rebal)
    out['weekly_d1_no_zec'] = weekly_d1(ser, rebal, [s for s in ser if s != 'ZECUSDT'])
    out['weekly_d1_blind'] = weekly_d1(ser, brebal)
    out['weekly_d1_blind_no_zec'] = weekly_d1(ser, brebal, [s for s in ser if s != 'ZECUSDT'])
    for y in (2024, 2025, 2026):
        ry = [d for d in rebal if datetime.fromtimestamp(d * 86400, timezone.utc).year == y]
        out[f'weekly_d1_{y}'] = weekly_d1(ser, ry)
    out_p = ROOT / 'docs' / 'engine-real-backtest.json'
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(out, indent=1), encoding='utf-8')
    for k, v in out.items():
        if isinstance(v, dict):
            print(k, v)
    return out


if __name__ == '__main__':
    main()
