#!/usr/bin/env python3
"""Build the enhanced (v2) Zhiheng AI-selection benchmark.

Same 150 weekly items and labels as v1, but the prompt adds what a real desk sees:
  - a wider feature table (1/3/7/14/30/60d returns, 7d/30d vol, 30d max drawdown,
    volume trend, listing age, new-in-pool flag)
  - cross-sectional ranks within the 15-coin pool (1 = highest)
  - pool breadth stats (median 7d return, share positive, total volume pace, churn)
  - BTC & ETH backdrop incl. distance from 30d high/low, plus perp funding rates
    (latest / 7d avg / 30d avg) from Binance USDⓈ-M public funding history
  - trailing-7-day English news headlines (GDELT DOC API) capped at 12, with
    candidate-name mention tags

Outputs: bench_v2/items.jsonl, bench_v2/labels.jsonl (copied from v1), bench_v2/manifest.json
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_survivorship_free import load_series, build_pit  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / 'bench'
OUT = ROOT / 'bench_v2'
NEWS_DIR = ROOT / 'data' / 'news'
START = date(2024, 1, 9)
END = date(2026, 11, 22)
BLIND_FROM = '2025-06-01'
TOP_N = 15

ALIASES = {
    'BTC': ['bitcoin', 'btc'], 'ETH': ['ethereum', 'ether'], 'BNB': ['bnb', 'binance coin'],
    'SOL': ['solana'], 'XRP': ['xrp', 'ripple'], 'DOGE': ['dogecoin'], 'ADA': ['cardano'],
    'TRX': ['tron'], 'AVAX': ['avalanche'], 'LINK': ['chainlink'], 'DOT': ['polkadot'],
    'LTC': ['litecoin'], 'BCH': ['bitcoin cash'], 'SHIB': ['shiba inu', 'shib'], 'PEPE': ['pepe'],
    'UNI': ['uniswap'], 'NEAR': ['near protocol'], 'ZEC': ['zcash'], 'HYPE': ['hyperliquid'],
    'PAXG': ['pax gold', 'paxg'], 'SUI': ['sui'], 'TON': ['toncoin', 'ton blockchain'],
    'ORDI': ['ordinals'], 'ARB': ['arbitrum'], 'OP': ['optimism'], 'TIA': ['celestia'],
    'INJ': ['injective'], 'SEI': ['sei network'], 'MATIC': ['polygon'], 'TRB': ['tellor'],
    'SATS': ['sats', 'ordinals'], 'WIF': ['dogwifhat'], 'BONK': ['bonk'], 'FLOKI': ['floki'],
    'JUP': ['jupiter'], 'ONDO': ['ondo'], 'ENA': ['ethena'], 'TAO': ['bittensor'],
    'AAVE': ['aave'], 'FIL': ['filecoin'], 'APT': ['aptos'], 'AR': ['arweave'], 'VET': ['vechain'],
    'ICP': ['internet computer'], 'HBAR': ['hedera'], 'ALGO': ['algorand'], 'XLM': ['stellar'],
    'ETC': ['ethereum classic'], 'ATOM': ['cosmos'], 'RUNE': ['thorchain'], 'STX': ['stacks'],
    'IMX': ['immutable'], 'WLD': ['worldcoin'], 'FET': ['fetch.ai'], 'RENDER': ['render'],
    'GRT': ['the graph'], 'MKR': ['makerdao', 'maker'], 'SNX': ['synthetix'], 'CRV': ['curve'],
    'LDO': ['lido'], 'EIGEN': ['eigenlayer'], 'PYTH': ['pyth'], 'W': ['wormhole'],
    'JTO': ['jito'], 'TNSR': ['tensor'], 'PENGU': ['pudgy'], 'FARTCOIN': ['fartcoin'],
    'VIRTUAL': ['virtuals'], 'TRUMP': ['trump coin', 'trump'], 'NVDAB': ['nvidia'],
    'SNDKB': ['sandisk'], 'SOXL': ['soxl'], 'USD1': ['usd1'], 'RLUSD': ['rlusd'],
}


def pct(x):
    return None if x is None else round(100 * x, 2)


def base_of(sym):
    b = sym[:-4] if sym.endswith('USDT') else sym
    if b.startswith('1000'):
        b = b[4:]
    return b


def load_news():
    arts = []
    files = sorted(NEWS_DIR.glob('gdelt_q*.json')) or sorted(NEWS_DIR.glob('gdelt_month_*.json'))
    for p in files:
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            continue
        for a in d.get('articles', []):
            if (a.get('language') or 'English') != 'English':
                continue
            sd_full = (a.get('seendate') or '').strip()
            sd = sd_full[:8]
            if len(sd) != 8:
                continue
            ds = f'{sd[:4]}-{sd[4:6]}-{sd[6:8]}'
            title = re.sub(r'\s+([,.:;?!])', r'\1', (a.get('title') or '').strip())
            title = re.sub(r'\s+', ' ', title)
            if len(title) < 20:
                continue
            arts.append(dict(date=ds, seendate=sd_full, title=title, domain=a.get('domain') or '', url=a.get('url') or ''))
    return arts


def match_mentions(title, universe):
    low = title.lower()
    hits = []
    for s in universe:
        b = base_of(s)
        # 显式白名单 ALIASES（含 btc/bnb/xrp/sui 等 3 字母词）必须直接参与匹配，不再被 len<4 误杀
        if b in ALIASES:
            names = ALIASES[b]
        else:
            names = [b.lower()] if len(b) >= 4 else []
        for n in names:
            if not n:
                continue
            if re.search(r'(?<![a-z0-9])' + re.escape(n.lower()) + r'(?![a-z0-9])', low):
                hits.append(b)
                break
    return hits


def headlines_for(d, arts, universe, limit=12):
    lo = (d - timedelta(days=6)).isoformat()
    hi = d.isoformat()
    # 按完整 seendate（含时分秒）倒序，消除同日按文件字母序偏向 bitcoin 的排序倾斜
    cand = sorted((a for a in arts if lo <= a['date'] <= hi),
                  key=lambda a: (a.get('seendate') or a['date'], a['title']), reverse=True)
    out, seen, per_dom = [], set(), {}
    for a in cand:
        key = a['title'].lower()[:90]
        if key in seen:
            continue
        if per_dom.get(a['domain'], 0) >= 2:
            continue
        seen.add(key)
        per_dom[a['domain']] = per_dom.get(a['domain'], 0) + 1
        title = a['title'][:150]
        ment = match_mentions(title, universe)
        out.append(dict(date=a['date'], domain=a['domain'], title=title, mentions=ment[:3]))
        if len(out) >= limit:
            break
    return out


def load_ann():
    p = NEWS_DIR / 'binance_ann.jsonl'
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding='utf-8').splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
    return out


def ann_for(d, anns, universe, limit=8):
    lo = (d - timedelta(days=6)).isoformat()
    hi = d.isoformat()
    picks = sorted((a for a in anns if lo <= a['date'] <= hi), key=lambda a: a['date'], reverse=True)
    out = []
    for a in picks[:limit]:
        ment = match_mentions(a['title'], universe)
        out.append(dict(date=a['date'], catalog=a['catalog'], title=a['title'][:150], mentions=ment[:3]))
    return out


def load_funding():
    p = NEWS_DIR / 'funding.json'
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding='utf-8'))
    return {k: sorted(v) for k, v in raw.items()}


def funding_stats(rows, end_ms):
    """rows: [[ms, rate], ...] sorted. Use rates with fundingTime <= end_of_day(d)."""
    if not rows:
        return None
    past = [r for r in rows if r[0] <= end_ms]
    if not past:
        return None
    last = past[-1][1]
    d7 = [r[1] for r in past if r[0] > end_ms - 7 * 86400000]
    d30 = [r[1] for r in past if r[0] > end_ms - 30 * 86400000]
    return dict(last_pct=round(last * 100, 4),
                avg7_pct=round(st.mean(d7) * 100, 4) if d7 else None,
                sum7_pct=round(sum(d7) * 100, 4) if d7 else None,
                avg30_pct=round(st.mean(d30) * 100, 4) if d30 else None)


def build_item(d, pit, data, prev_universe, arts, anns, funding):
    ds = d.isoformat()
    elig = [s for s, m in pit.items() if ds in m]
    if len(elig) < 20:
        return None
    U = sorted(elig, key=lambda s: (-pit[s][ds][0], s))[:TOP_N]
    feats, labels = {}, {}
    for s in U:
        sc = data[s]
        i = sc['idx'][ds]
        c = sc['close']
        if i < 7:
            continue
        L = min(30, i)
        def ret(n):
            if i < n:
                return None
            # 校验精确日历间隔，防止跨越停牌缺口错算收益率
            if (d - date.fromisoformat(sc['dates'][i - n])).days != n:
                return None
            return c[i] / c[i - n] - 1 if c[i - n] > 0 else None
        lr = [math.log(c[j] / c[j - 1]) for j in range(max(1, i - 29), i + 1)
              if (date.fromisoformat(sc['dates'][j]) - date.fromisoformat(sc['dates'][j - 1])).days == 1 and c[j - 1] > 0]
        lr7 = [math.log(c[j] / c[j - 1]) for j in range(max(1, i - 6), i + 1)
               if (date.fromisoformat(sc['dates'][j]) - date.fromisoformat(sc['dates'][j - 1])).days == 1 and c[j - 1] > 0]
        vol30 = st.pstdev(lr) * 100 if len(lr) > 1 else 0.0
        vol7 = st.pstdev(lr7) * 100 if len(lr7) > 1 else 0.0
        q30 = pit[s][ds][0]
        q7 = sum(sc['qvol'][i - 6:i + 1])
        qprev7 = sum(sc['qvol'][max(0, i - 13):max(0, i - 6)]) if i >= 13 else None
        win_start = max(0, i - 29)
        hi30, lo30 = max(c[win_start:i + 1]), min(c[win_start:i + 1])
        # max drawdown over the last 30 closes
        peak, mdd = -1e18, 0.0
        for v in c[win_start:i + 1]:
            peak = max(peak, v)
            mdd = min(mdd, v / peak - 1)
        age = (d - date.fromisoformat(sc['dates'][0])).days
        feats[s] = dict(
            last_close=round(c[i], 6),
            ret_1d_pct=pct(ret(1)), ret_3d_pct=pct(ret(3)), ret_7d_pct=pct(ret(7)),
            ret_14d_pct=pct(ret(14)), ret_30d_pct=pct(ret(30)), ret_60d_pct=pct(ret(60)),
            vol_7d_pct=round(vol7, 2), vol_30d_pct=round(vol30, 2), mdd_30d_pct=pct(mdd),
            dd_from_30d_high_pct=pct(c[i] / hi30 - 1), up_from_30d_low_pct=pct(c[i] / lo30 - 1),
            qvol30_musd=round(q30 / 1e6, 1),
            qvol_7d_vs_30d_avg=round((q7 / 7) / (q30 / 30), 2) if q30 else None,
            qvol_7d_vs_prev7d=round(q7 / qprev7, 2) if qprev7 else None,
            age_days=age, new_in_pool=bool(prev_universe) and s not in prev_universe,
        )
    if len(feats) < TOP_N:
        return None
    # cross-sectional ranks (1 = highest)
    def add_rank(name, key, field, reverse=True):
        vals = sorted(feats.items(), key=lambda kv: (kv[1][key] if kv[1][key] is not None else -1e18), reverse=reverse)
        for r, (s, _) in enumerate(vals, 1):
            feats[s][field] = r
    add_rank('ret7', 'ret_7d_pct', 'rk_ret7')
    add_rank('ret30', 'ret_30d_pct', 'rk_ret30')
    add_rank('vol30', 'vol_30d_pct', 'rk_vol30')
    add_rank('qvol30', 'qvol30_musd', 'rk_qvol30')
    add_rank('dd30', 'dd_from_30d_high_pct', 'rk_dd30')

    def ctx_for(sym):
        sc = data.get(sym)
        if not sc or ds not in sc['idx'] or sc['idx'][ds] < 30:
            return None
        i = sc['idx'][ds]; c = sc['close']; L = 30
        lr = [math.log(c[j] / c[j - 1]) for j in range(i - L + 1, i + 1)]
        lr7 = [math.log(c[j] / c[j - 1]) for j in range(i - 6, i + 1)]
        hi, lo = max(c[i - L + 1:i + 1]), min(c[i - L + 1:i + 1])
        return dict(ret_1d_pct=pct(c[i] / c[i - 1] - 1), ret_7d_pct=pct(c[i] / c[i - 7] - 1),
                    ret_30d_pct=pct(c[i] / c[i - 30] - 1),
                    vol_7d_pct=round(st.pstdev(lr7) * 100, 2),
                    vol_30d_pct=round(st.pstdev(lr) * 100, 2),
                    dd_from_30d_high_pct=pct(c[i] / hi - 1), up_from_30d_low_pct=pct(c[i] / lo - 1))
    btc_ctx, eth_ctx = ctx_for('BTCUSDT'), ctx_for('ETHUSDT')
    # 严格取 d 日 23:59:59.999 UTC 之前结算的资金费率，规避次日 00:00 整点毫秒抖动
    end_ms = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000) + 86400000 - 1
    fund = {k: funding_stats(funding.get(k, []), end_ms) for k in ('BTCUSDT', 'ETHUSDT')}

    ret7s = [f['ret_7d_pct'] for f in feats.values() if f['ret_7d_pct'] is not None]
    ret30s = [f['ret_30d_pct'] for f in feats.values() if f['ret_30d_pct'] is not None]
    vol30s = [f['vol_30d_pct'] for f in feats.values() if f['vol_30d_pct'] is not None]
    q30s = [f['qvol30_musd'] for f in feats.values() if f['qvol30_musd'] is not None]
    breadth = dict(
        median_ret_7d_pct=round(st.median(ret7s), 2) if ret7s else None,
        pos_share_7d_pct=round(100 * sum(1 for x in ret7s if x > 0) / len(ret7s), 1) if ret7s else None,
        median_ret_30d_pct=round(st.median(ret30s), 2) if ret30s else None,
        median_vol_30d_pct=round(st.median(vol30s), 2) if vol30s else None,
        pool_qvol30_musd=round(sum(q30s), 1),
        new_entrants=[s for s in U if feats[s]['new_in_pool']],
        exited=[s for s in prev_universe if s not in U] if prev_universe else [],
    )
    news = headlines_for(d, arts, U)
    ann = ann_for(d, anns, U)

    # ---------- prompt ----------
    def fctx(name, c):
        if not c:
            return f'- {name}: n/a'
        return (f"- {name}: 1d {c['ret_1d_pct']:+.2f}%, 7d {c['ret_7d_pct']:+.2f}%, 30d {c['ret_30d_pct']:+.2f}%; "
                f"daily vol 7d {c['vol_7d_pct']:.2f}% / 30d {c['vol_30d_pct']:.2f}%; "
                f"from 30d high {c['dd_from_30d_high_pct']:+.2f}%, above 30d low {c['up_from_30d_low_pct']:+.2f}%")
    def fmt_opt(v, n=4, sign=True):
        if v is None:
            return 'n/a'
        return f'{v:+.{n}f}%' if sign else f'{v:.{n}f}%'
    def ffund(k, nm):
        f = fund.get(k)
        if not f:
            return f'- {nm} perp funding (8h): n/a'
        return (f"- {nm} perp funding: latest {fmt_opt(f.get('last_pct'), 4)} per 8h, 7d avg {fmt_opt(f.get('avg7_pct'), 4)}"
                f" (7d sum {fmt_opt(f.get('sum7_pct'), 3)}), 30d avg {fmt_opt(f.get('avg30_pct'), 4)}")
    lines = [
        "You are a crypto spot portfolio analyst.",
        f"At the close of {ds} UTC you must choose exactly ONE of the 15 candidate USDT spot pairs to hold for the next 7 days "
        "(buy at the next day's close, sell at the close 7 days later), or CASH to stay out of the market for the week.",
        "Use ONLY the point-in-time information below (all data and headlines are from on/before this date). Do not rely on what happened after this date.",
        "",
        "=== MARKET BACKDROP ===",
        fctx('BTC', btc_ctx), fctx('ETH', eth_ctx),
        ffund('BTCUSDT', 'BTC'), ffund('ETHUSDT', 'ETH'),
        (f"- Candidate pool (15 coins): median 7d return {breadth['median_ret_7d_pct']:+.2f}%, "
         f"{breadth['pos_share_7d_pct']:.0f}% positive on 7d, median 30d daily vol {breadth['median_vol_30d_pct']:.2f}%, "
         f"pool 30d quote volume ${breadth['pool_qvol30_musd']:,.0f}M." if ret7s else "- Candidate pool: n/a"),
        ((f"- Pool churn vs last week: {len(breadth['new_entrants'])} new entrant(s)"
          + (f" ({', '.join(breadth['new_entrants'])})" if breadth['new_entrants'] else '')
          + f", {len(breadth['exited'])} exited.") if prev_universe else "- Pool churn: n/a (first week of sample)."),
        "",
        "=== CANDIDATES (top 15 USDT pairs by trailing 30-day quote volume) ===",
        "Columns: last_close; returns over 1/3/7/14/30/60d (%); realized daily vol over 7d/30d (%); max drawdown over last 30d (%); "
        "distance from 30d high (%) / above 30d low (%); 30d quote volume ($M); 7d volume pace vs 30d avg (x); 7d vs prior 7d volume (x); "
        "days observed since sample start 2023-11-01 (right-censored); NEW = entered pool this week; ranks among the 15 (1 = highest).",
        "symbol | close | r1 | r3 | r7 | r14 | r30 | r60 | v7 | v30 | mdd30 | off_hi30 | up_lo30 | q30M | pace7/30 | q7/q7prev | age_d | new | rk7 | rk30 | rkVol30 | rkQ30 | rkDD30",
    ]
    def fmt(v, n=2, sign=False):
        if v is None:
            return 'n/a'
        return f'{v:+.{n}f}' if sign else f'{v:.{n}f}'
    for s in U:
        f = feats[s]
        lines.append(
            f"{s} | {f['last_close']} | {fmt(f['ret_1d_pct'], sign=True)} | {fmt(f['ret_3d_pct'], sign=True)} | "
            f"{fmt(f['ret_7d_pct'], sign=True)} | {fmt(f['ret_14d_pct'], sign=True)} | {fmt(f['ret_30d_pct'], sign=True)} | "
            f"{fmt(f['ret_60d_pct'], sign=True)} | {fmt(f['vol_7d_pct'])} | {fmt(f['vol_30d_pct'])} | {fmt(f['mdd_30d_pct'], sign=True)} | "
            f"{fmt(f['dd_from_30d_high_pct'], sign=True)} | {fmt(f['up_from_30d_low_pct'], sign=True)} | "
            f"{f['qvol30_musd']:.1f} | {fmt(f['qvol_7d_vs_30d_avg'])} | {fmt(f['qvol_7d_vs_prev7d'])} | {f['age_days']} | "
            f"{'Y' if f['new_in_pool'] else 'N'} | {f['rk_ret7']} | {f['rk_ret30']} | {f['rk_vol30']} | {f['rk_qvol30']} | {f['rk_dd30']}")
    lines += ["", "=== EXCHANGE ANNOUNCEMENTS (Binance official, last 7 days) ==="]
    if ann:
        for n in ann:
            tag = f" [mentions: {', '.join(n['mentions'])}]" if n['mentions'] else ''
            lines.append(f"- {n['date']} [{n['catalog']}] {n['title']}{tag}")
    else:
        lines.append("- (no announcements)")
    if arts:
        lines += ["", "=== RECENT NEWS HEADLINES (last 7 days, GDELT English web coverage; may contain noise/duplicates) ==="]
        if news:
            for n in news:
                tag = f" [mentions: {', '.join(n['mentions'])}]" if n['mentions'] else ''
                lines.append(f"- {n['date']} {n['domain']}: {n['title']}{tag}")
        else:
            lines.append("- (no headlines available)")
    lines += [
        "",
        "=== YOUR TASK ===",
        "Pick the single candidate you expect to have the highest return over the next 7 days, or CASH if you expect the whole pool to fall.",
        "Weigh trend, volatility, liquidity, drawdown, funding sentiment, pool breadth, official announcements and the news. Then answer with a single JSON object and nothing else:",
        '{"pick": "<SYMBOL or CASH>", "confidence": <integer 0-100>, "reason": "<one sentence, <=30 words>"}',
    ]
    prompt = "\n".join(lines)
    item = dict(id=ds, as_of=ds, split='blind' if ds >= BLIND_FROM else 'open_book', prompt_version='v2',
                prompt=prompt, universe=U, features=feats, market=dict(btc=btc_ctx, eth=eth_ctx, funding=fund, breadth=breadth),
                news=news, announcements=ann, labels_file='labels.jsonl')
    return item, U


def main():
    data = load_series()
    pit, _ = build_pit(data)
    arts = load_news()
    anns = load_ann()
    funding = load_funding()
    OUT.mkdir(parents=True, exist_ok=True)
    items, prev = [], set()
    d = START
    while d <= END:
        res = build_item(d, pit, data, prev, arts, anns, funding)
        if res:
            it, U = res
            items.append(it)
            prev = set(U)
        d += timedelta(days=7)
    ip = OUT / 'items.jsonl'
    ip.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in items), encoding='utf-8')
    lp = OUT / 'labels.jsonl'
    src_labels = (BENCH / 'labels.jsonl').read_text(encoding='utf-8')
    label_rows = [json.loads(x) for x in src_labels.splitlines() if x.strip()]
    label_ids = [x['id'] for x in label_rows]
    item_ids = [x['id'] for x in items]
    if label_ids != item_ids:   # 标签与题目日期错位会让评分整体失真，宁可直接报错
        raise ValueError(f'labels 与 items 的日期不一致: labels={len(label_ids)} items={len(item_ids)}')
    for it, lb in zip(items, label_rows):
        if set(it['universe']) != set((lb.get('fwd7') or {}).keys()):
            raise ValueError(f"labels 与 items 在 {it['id']} 的标的池不一致")
    lp.write_text(src_labels, encoding='utf-8')
    lengths = [len(x['prompt']) for x in items]
    withnews = sum(1 for x in items if x['news'])
    manifest = dict(
        name='zhiheng-crypto-weekly-selection-v2-enhanced',
        description='v1 items + richer features, cross-sectional ranks, pool breadth, BTC/ETH funding and 7d GDELT headlines',
        items=len(items), blind_items=sum(1 for x in items if x['split'] == 'blind'),
        open_book_items=sum(1 for x in items if x['split'] == 'open_book'),
        with_news=withnews,
        with_announcements=sum(1 for x in items if x.get('announcements')),
        news_articles_loaded=len(arts),
        announcements_loaded=len(anns),
        prompt_chars=(dict(min=min(lengths), median=int(st.median(lengths)), max=max(lengths)) if lengths else {}),
        first=(items[0]['id'] if items else None), last=(items[-1]['id'] if items else None),
        blind_from=BLIND_FROM, prompt_version='v2',
        files={p.name: dict(sha256=hashlib.sha256(p.read_bytes()).hexdigest(), bytes=p.stat().st_size) for p in (ip, lp)},
    )
    (OUT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in manifest.items() if k != 'files'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
