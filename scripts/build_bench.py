"""Build the Zhiheng AI-selection benchmark (weekly, point-in-time, survivorship-free).

Each item = one weekly rebalance date:
  prompt   : point-in-time snapshot (top-15 USDT pairs by trailing 30d quote volume) + task
  features : the same numbers in structured form
Labels (kept in labels.jsonl, never sent to models):
  fwd7 per symbol = close[d+8]/close[d+1] - 1  (entry next-day close, exit 7 days later)

Data source: Binance public monthly 1d klines (data.binance.vision), see
scripts/download_sf_monthly.py. Window 2024-01-09 .. 2026-11-17 (last date with a
complete 7-day forward window in the monthly dumps). Models' knowledge cutoff for the
catalog snapshot is 2025-05, so items with date >= 2025-06 are "blind".
"""
from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import math
from pathlib import Path
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_survivorship_free import load_series, build_pit  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / 'bench'
START = date(2024, 1, 9)
END = date(2026, 11, 22)  # last weekly date whose entry+7d exit is <= 2026-11-30
BLIND_FROM = '2025-06-01'
TOP_N = 15
LOOKBACK = 30


def pct(x):
    return None if x is None else round(100 * x, 2)


def build_item(d, pit, data):
    ds = d.isoformat()
    elig = [s for s, m in pit.items() if ds in m]
    if len(elig) < 20:
        return None, None
    U = sorted(elig, key=lambda s: (-pit[s][ds][0], s))[:TOP_N]
    e, x = (d + timedelta(days=1)).isoformat(), (d + timedelta(days=8)).isoformat()
    feats = {}
    labels = {}
    for s in U:
        sc = data[s]
        i = sc['idx'][ds]
        c = sc['close']
        if i < 7:
            continue
        L = min(30, i)
        ret1 = c[i] / c[i - 1] - 1
        ret7 = c[i] / c[i - 7] - 1
        ret30 = c[i] / c[i - L] - 1
        lr = [math.log(c[j] / c[j - 1]) for j in range(max(1, i - L + 1), i + 1)]
        vol30 = st.pstdev(lr) * 100 if len(lr) > 1 else 0.0
        q30 = pit[s][ds][0]
        q7 = sum(sc['qvol'][i - 6:i + 1])
        hi30 = max(c[i - L + 1:i + 1])
        lo30 = min(c[i - L + 1:i + 1])
        feats[s] = dict(
            ret_1d_pct=pct(ret1), ret_7d_pct=pct(ret7), ret_30d_pct=pct(ret30),
            vol_30d_pct=round(vol30, 2),
            qvol30_musd=round(q30 / 1e6, 1),
            qvol_7d_vs_30d_avg=round((q7 / 7) / (q30 / 30), 2) if q30 else None,
            dd_from_30d_high_pct=pct(c[i] / hi30 - 1),
            up_from_30d_low_pct=pct(c[i] / lo30 - 1),
            last_close=round(c[i], 6),
        )
        if e in sc['idx'] and x in sc['idx']:
            labels[s] = dict(fwd7_pct=pct(c[sc['idx'][x]] / c[sc['idx'][e]] - 1), truncated=False)
        elif e in sc['idx']:
            # delisted/suspended within the hold: freeze at last known close
            idxs = [j for dd, j in sc['idx'].items() if e <= dd <= x]
            last_i = max(idxs)
            labels[s] = dict(fwd7_pct=pct(c[last_i] / c[sc['idx'][e]] - 1), truncated=True)
        else:
            labels[s] = dict(fwd7_pct=None, truncated=True)
    if len(feats) < TOP_N:
        return None, None
    btc = data.get('BTCUSDT')
    btc_ctx = None
    if btc and ds in btc['idx'] and btc['idx'][ds] >= 30:
        i = btc['idx'][ds]; c = btc['close']
        lr = [math.log(c[j] / c[j - 1]) for j in range(i - 29, i + 1)]
        btc_ctx = dict(ret_7d_pct=pct(c[i] / c[i - 7] - 1), ret_30d_pct=pct(c[i] / c[i - 30] - 1),
                       vol_30d_pct=round(st.pstdev(lr) * 100, 2))
    # prompt
    lines = [
        "You are a crypto spot portfolio analyst.",
        f"At the close of {ds} UTC you must choose exactly ONE of the candidate USDT spot pairs to hold "
        "for the next 7 days (buy at the next day's close, sell at the close 7 days after that), "
        "or CASH to stay out of the market.",
        "Use ONLY the point-in-time information below. Do not rely on what happened after this date.",
        (f"Market context: BTC 7d return {btc_ctx['ret_7d_pct']:+.2f}%, 30d return {btc_ctx['ret_30d_pct']:+.2f}%, "
         f"30d daily volatility {btc_ctx['vol_30d_pct']:.2f}%." if btc_ctx else "Market context: unavailable."),
        "Candidates (top 15 USDT pairs by trailing 30-day quote volume; all numbers from data up to the close):",
        "symbol | ret_1d% | ret_7d% | ret_30d% | vol_30d%(daily) | qvol30($M) | qvol7d/30d-avg | dd_from_30d_high% | up_from_30d_low% | last_close",
    ]
    for s in U:
        f = feats[s]
        lines.append(
            f"{s} | {f['ret_1d_pct']:+.2f} | {f['ret_7d_pct']:+.2f} | {f['ret_30d_pct']:+.2f} | "
            f"{f['vol_30d_pct']:.2f} | {f['qvol30_musd']:.1f} | {f['qvol_7d_vs_30d_avg']:.2f} | "
            f"{f['dd_from_30d_high_pct']:+.2f} | {f['up_from_30d_low_pct']:+.2f} | {f['last_close']}")
    lines += [
        "",
        "Answer with a single JSON object and nothing else, exactly this shape:",
        '{"pick": "<SYMBOL or CASH>", "confidence": <integer 0-100>, "reason": "<one sentence, <=30 words>"}',
    ]
    prompt = "\n".join(lines)
    item = dict(id=ds, as_of=ds, split='blind' if ds >= BLIND_FROM else 'open_book',
                prompt=prompt, universe=U, features=feats, context=btc_ctx,
                labels_file='labels.jsonl')
    label = dict(id=ds, entry=e, exit=x, fwd7={s: labels[s]['fwd7_pct'] for s in U},
                 truncated=[s for s in U if labels[s]['truncated']], top1_by_ret7d=max(U, key=lambda s: feats[s]['ret_7d_pct']),
                 bottom1_by_ret7d=min(U, key=lambda s: feats[s]['ret_7d_pct']))
    return item, label


def main():
    data = load_series()
    pit, _ = build_pit(data)
    BENCH.mkdir(parents=True, exist_ok=True)
    items, labels = [], []
    d = START
    while d <= END:
        it, lb = build_item(d, pit, data)
        if it:
            items.append(it); labels.append(lb)
        d += timedelta(days=7)
    ip, lp = BENCH / 'items.jsonl', BENCH / 'labels.jsonl'
    ip.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in items), encoding='utf-8')
    lp.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in labels), encoding='utf-8')
    manifest = dict(
        name='zhiheng-crypto-weekly-selection-v1',
        description='Weekly top-15 (point-in-time by 30d quote volume) single-pick benchmark on Binance USDT spot daily closes',
        source='data.binance.vision monthly 1d klines (2023-11..2026-11), includes delisted pairs',
        items=len(items), blind_items=sum(1 for x in items if x['split'] == 'blind'),
        open_book_items=sum(1 for x in items if x['split'] == 'open_book'),
        first=items[0]['id'] if items else None, last=items[-1]['id'] if items else None,
        blind_from=BLIND_FROM,
        prompt_version='v1',
        files={p.name: dict(sha256=hashlib.sha256(p.read_bytes()).hexdigest(), bytes=p.stat().st_size)
               for p in (ip, lp)},
    )
    (BENCH / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in manifest.items() if k != 'files'}, ensure_ascii=False))
    print(ip.read_text(encoding='utf-8').splitlines()[0][:400])


if __name__ == '__main__':
    main()
