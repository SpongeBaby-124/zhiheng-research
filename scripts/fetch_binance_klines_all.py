"""拉 Binance 全部 USDT 现货交易对日线 → data/eval_all/klines-<SYM>.json
（与 data/eval 同格式：{symbol, rows:[[open_time,o,h,l,c,vol,close_time,qvol,...]]}）
用法: python scripts/fetch_binance_klines_all.py [--start 2024-01-01] [--conc 4] [--out <dir>]
"""
import argparse, json, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = 'https://api.binance.com/api/v3/klines'


def get_json(url, tries=2):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except Exception as e:
            last = e; time.sleep(1)
    raise last


def universe():
    d = get_json('https://api.binance.com/api/v3/exchangeInfo?permissions=SPOT')
    return [s['symbol'] for s in d['symbols']
            if s['quoteAsset'] == 'USDT' and s['status'] == 'TRADING' and s.get('isSpotTradingAllowed')]


def fetch_symbol(sym, start_ms, out):
    p = out / f'klines-{sym}.json'
    if p.exists():
        try:
            if len(json.loads(p.read_text(encoding='utf-8'))['rows']) > 100:
                return sym, 0, 'skip'
        except Exception:
            pass
    rows, cur = [], start_ms
    now = int(time.time() * 1000)
    while cur < now:
        batch = get_json(f'{BASE}?symbol={sym}&interval=1d&startTime={cur}&limit=1000')
        if not isinstance(batch, list) or not batch:
            break
        rows.extend(batch)
        cur = int(batch[-1][0]) + 86400000
        if len(batch) < 1000:
            break
        time.sleep(0.15)
    if not rows:
        return sym, 0, 'empty'
    json.dump(dict(symbol=sym, rows=rows), p.open('w', encoding='utf-8'))
    return sym, len(rows), 'ok'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2024-01-01'); ap.add_argument('--conc', type=int, default=4)
    ap.add_argument('--out', default=str(ROOT.parent / 'data/eval_all'))
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    syms = universe()
    json.dump(syms, (out / 'universe.json').open('w', encoding='utf-8'))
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
