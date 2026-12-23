"""Download Binance public monthly 1d klines for every USDT spot symbol (survivorship-free set).

Uses data.binance.vision (S3 listing + zips) so symbols that were later delisted are included.
Caches zips under data/sf/monthly/<SYM>/ and parsed series under data/sf/series/<SYM>.json.
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import io
import json
from pathlib import Path
import sys
import time
from urllib.parse import quote
import urllib.request
import zipfile

BASE = 'https://data.binance.vision'
ROOT = Path(__file__).resolve().parent.parent
SF = ROOT.parent / 'data' / 'sf'
MONTHLY = SF / 'monthly'
SERIES = SF / 'series'


def fetch(url, timeout=40, attempts=4):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(quote(url, safe=':/'), headers={'User-Agent': 'zhiheng-research/0.3'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:  # retry transient errors
            last = exc
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f'fetch failed {url}: {last}')


def parse_month(raw: bytes):
    """Return list of [date, close, quote_volume] for complete UTC days."""
    rows = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = z.namelist()[0]
        text = z.read(name).decode('utf-8')
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0].isdigit():
            continue
        open_ms = int(row[0]); close_ms = int(row[6])
        if open_ms > 10**14:  # 2025+ monthly dumps use microseconds
            open_ms //= 1000; close_ms //= 1000
        if close_ms - open_ms != 86_400_000 - 1:
            continue
        # date of the kline day in UTC
        day = time.strftime('%Y-%m-%d', time.gmtime(open_ms / 1000))
        rows.append([day, float(row[4]), float(row[7])])
    return rows


def process_symbol(args):
    sym, months = args
    out_dir = MONTHLY / sym
    out_dir.mkdir(parents=True, exist_ok=True)
    series = {}
    for m in months:
        zpath = out_dir / f'{sym}-1d-{m}.zip'
        try:
            if zpath.exists():
                raw = zpath.read_bytes()
            else:
                raw = fetch(f'{BASE}/data/spot/monthly/klines/{sym}/1d/{sym}-1d-{m}.zip')
                zpath.write_bytes(raw)
            for day, close, qvol in parse_month(raw):
                series[day] = [close, qvol]
        except Exception as exc:
            print(f'WARN {sym} {m}: {exc}', file=sys.stderr)
    spath = SERIES / f'{sym}.json'
    spath.parent.mkdir(parents=True, exist_ok=True)
    spath.write_text(json.dumps(series, separators=(',', ':')), encoding='utf-8')
    return sym, len(series)


def main():
    keys = json.loads((SF / 'month_keys.json').read_text(encoding='utf-8'))
    tasks = sorted(keys.items())
    t0 = time.time(); done = 0; total_rows = 0
    with cf.ThreadPoolExecutor(24) as ex:
        for sym, n in ex.map(process_symbol, tasks):
            done += 1; total_rows += n
            if done % 100 == 0 or done == len(tasks):
                print(f'{done}/{len(tasks)} symbols, {total_rows} day-rows, {time.time()-t0:.0f}s', flush=True)
    print('DONE', len(tasks), 'symbols', total_rows, 'rows', f'{time.time()-t0:.0f}s')


if __name__ == '__main__':
    main()
