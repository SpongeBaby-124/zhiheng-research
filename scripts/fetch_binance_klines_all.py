"""拉 Binance 全部 USDT 现货交易对已收盘日线 → data/eval_all/klines-<SYM>.json
（支持断点增量续抓、严格过滤盘中未收盘 K 线、429/418 退避与原子写盘）
用法: python scripts/fetch_binance_klines_all.py [--start 2024-01-01] [--conc 4] [--out <dir>]
"""
import argparse, json, os, time, urllib.error, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = 'https://api.binance.com/api/v3/klines'
DAY_MS = 86_400_000


def get_json(url, tries=4):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (418, 429, 500, 502, 503, 504):
                ra = e.headers.get('Retry-After') if e.headers else None
                wait_s = float(ra) if (ra and ra.replace('.', '', 1).isdigit()) else min(60.0, 2.0 * (2 ** attempt))
                time.sleep(wait_s)
                continue
            raise
        except Exception as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def universe():
    d = get_json('https://api.binance.com/api/v3/exchangeInfo?permissions=SPOT')
    return [s['symbol'] for s in d['symbols']
            if s['quoteAsset'] == 'USDT' and s['status'] == 'TRADING' and s.get('isSpotTradingAllowed')]


def _write_atomic(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(tmp, path)


def fetch_symbol(sym, start_ms, out):
    p = out / f'klines-{sym}.json'
    now_ms = int(time.time() * 1000)
    boundary = (now_ms // DAY_MS) * DAY_MS   # 今日盘中起点的 UTC 00:00；只收 close_time < boundary 的已收盘 K 线
    existing = {}
    if p.exists():
        try:
            for r in json.loads(p.read_text(encoding='utf-8')).get('rows') or []:
                if int(r[6]) < boundary:
                    existing[int(r[0])] = r
        except Exception:
            existing = {}

    cur = (max(existing) + DAY_MS) if existing else start_ms
    if cur >= boundary:
        return sym, len(existing), 'up_to_date'

    added = 0
    while cur < boundary:
        batch = get_json(f'{BASE}?symbol={sym}&interval=1d&startTime={cur}&endTime={boundary - 1}&limit=1000')
        if not isinstance(batch, list) or not batch:
            break
        for r in batch:
            if int(r[6]) < boundary:
                existing[int(r[0])] = r
                added += 1
        cur = int(batch[-1][0]) + DAY_MS
        if len(batch) < 1000:
            break
        time.sleep(0.15)
    if not existing:
        return sym, 0, 'empty'
    rows = [existing[k] for k in sorted(existing)]
    _write_atomic(p, dict(symbol=sym, rows=rows))
    return sym, len(rows), ('ok' if added else 'up_to_date')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2024-01-01'); ap.add_argument('--conc', type=int, default=4)
    ap.add_argument('--out', default=str(ROOT.parent / 'data/eval_all'))
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    syms = universe()
    _write_atomic(out / 'universe.json', syms)
    start_ms = int(datetime.strptime(a.start, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp() * 1000)
    print('universe', len(syms), '->', out, flush=True)
    ok = fail = 0; t0 = time.time()
    with ThreadPoolExecutor(a.conc) as ex:
        futs = {ex.submit(fetch_symbol, s, start_ms, out): s for s in syms}
        for i, f in enumerate(as_completed(futs), 1):
            s = futs[f]
            try:
                sym, n, st = f.result(); ok += 1
            except Exception as e:
                fail += 1; print('FAIL', s, type(e).__name__, e, flush=True)
            if i % 50 == 0 or i == len(syms):
                print(f'{i}/{len(syms)} ok={ok} fail={fail} {time.time()-t0:.0f}s', flush=True)
    print('DONE ok', ok, 'fail', fail, f'{time.time()-t0:.0f}s')


if __name__ == '__main__':
    main()
