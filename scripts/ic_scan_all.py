"""在全市场（Binance USDT 现货）上做横截面预测力扫描：特征 vs 未来 7 日收益的 Spearman IC。
用法: python scripts/ic_scan_all.py [--dir ../data/eval_all] [--step 7] [--min-n 50]
输出: 每特征 mean IC / t 值 / 胜率 / 五分位多空差；并按季度拆开看稳定性。
"""
import argparse, json, math, statistics as st
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(d):
    out = {}
    for p in sorted(Path(d).glob('klines-*.json')):
        try:
            rows = json.loads(p.read_text(encoding='utf-8'))['rows']
        except Exception:
            continue
        sym = p.name[len('klines-'):-len('.json')]
        c, q = {}, {}
        for r in rows:
            day = int(r[0]) // 86400000
            c[day] = float(r[4]); q[day] = float(r[7])
        out[sym] = (c, q)
    return out


def spearman(x, y):
    def rank(v):
        # 并列值取平均秩（与 evaluate_real_data._spearman 一致），避免并列时按列表顺序随意排名
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r
    rx, ry = rank(x), rank(y)
    n = len(x); mx = sum(rx) / n; my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def features(c, q, d):
    if d not in c or (d - 1) not in c or (d - 7) not in c or (d - 30) not in c:
        return None
    px = c[d]
    if px <= 0 or c[d - 1] <= 0 or c[d - 7] <= 0 or c[d - 30] <= 0:
        return None
    rets = []
    for i in range(30):
        a, b = c.get(d - i), c.get(d - i - 1)
        if a and b and b > 0:
            rets.append(a / b - 1)
    if len(rets) < 20:
        return None
    hi = max(c[d - i] for i in range(30) if (d - i) in c)
    return dict(ret1=c[d] / c[d - 1] - 1, ret7=c[d] / c[d - 7] - 1, ret30=c[d] / c[d - 30] - 1,
                vol30=st.pstdev(rets) * math.sqrt(365), dd30=px / hi - 1,
                logqv=math.log1p(max(q.get(d, 0.0), 0.0)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', default=str(ROOT.parent / 'data/eval_all'))
    ap.add_argument('--step', type=int, default=7)
    ap.add_argument('--min-n', type=int, default=50)
    ap.add_argument('--horizon', type=int, default=7)
    a = ap.parse_args()
    data = load(a.dir)
    days = sorted({d for c, _ in data.values() for d in c})
    days = days[31:-a.horizon]
    names = ['ret1', 'ret7', 'ret30', 'vol30', 'dd30', 'logqv']
    ics = {k: [] for k in names}
    quint = {k: [] for k in names}
    byq = {}
    for d in days[::a.step]:
        feats, fwd = {k: [] for k in names}, []
        for sym, (c, q) in data.items():
            if (d + a.horizon) not in c or d not in c or c[d] <= 0 or c[d + a.horizon] <= 0:
                continue
            f = features(c, q, d)
            if not f:
                continue
            for k in names:
                feats[k].append(f[k])
            fwd.append(c[d + a.horizon] / c[d] - 1)
        n = len(fwd)
        if n < a.min_n:
            continue
        qtr = f'{d // 90}'
        for k in names:
            ic = spearman(feats[k], fwd)
            if ic is None:
                continue
            ics[k].append(ic); byq.setdefault(k, {}).setdefault(qtr, []).append(ic)
            order = sorted(range(n), key=lambda i: feats[k][i])
            m = max(1, n // 5)
            lo = sum(fwd[i] for i in order[:m]) / m
            hi = sum(fwd[i] for i in order[-m:]) / m
            quint[k].append(hi - lo)
    print(f'symbols={len(data)} days={len(days)} step={a.step} horizon={a.horizon}')
    print(f"{'feat':>8} {'n_days':>6} {'meanIC':>8} {'t':>6} {'win%':>6} {'Q5-Q1(7d)':>10}")
    for k in names:
        v = ics[k]
        if len(v) < 3:
            print(k, 'insufficient'); continue
        pos = sum(1 for x in v if x > 0) / len(v)
        sd_v = st.stdev(v)
        t = st.mean(v) / (sd_v / math.sqrt(len(v))) if sd_v else float("nan")
        print(f'{k:>8} {len(v):>6} {st.mean(v):>8.3f} {t:>6.2f} {pos*100:>5.1f}% {100*st.mean(quint[k]):>9.2f}%')
    print('\n-- 按季度 meanIC（稳定性）--')
    for k in names:
        qs = sorted(byq[k])
        line = ' '.join(f'{q}:{st.mean(byq[k][q]):+.3f}' for q in qs[-8:])
        print(f'{k:>8} {line}')


if __name__ == '__main__':
    main()
