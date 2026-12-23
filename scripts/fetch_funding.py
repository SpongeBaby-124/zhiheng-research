#!/usr/bin/env python3
"""Fetch Binance USDⓈ-M perp funding-rate history for BTCUSDT & ETHUSDT (2024-01-01..2026-11-30).

Output: data/news/funding.json  { symbol: [[fundingTime_ms, fundingRate], ...] }
Public endpoint, no key needed (/fapi/v1/fundingRate).
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'data' / 'news' / 'funding.json'
START = 1704067200000  # 2024-01-01T00:00:00Z
END = 1796000000000    # well past 2026-11


def fetch_symbol(sym):
    rows, start = [], START
    while True:
        qs = urllib.parse.urlencode(dict(symbol=sym, startTime=start, endTime=END, limit=1000))
        url = 'https://fapi.binance.com/fapi/v1/fundingRate?' + qs
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=30) as r:
                    page = json.loads(r.read())
                break
            except Exception as exc:  # noqa: BLE001
                print(f'  retry {sym}: {str(exc)[:80]}', flush=True)
                time.sleep(3 * (attempt + 1))
        else:
            raise RuntimeError(f'funding failed {sym}')
        if not page:
            break
        rows += [[int(x['fundingTime']), float(x['fundingRate'])] for x in page]
        if len(page) < 1000:
            break
        start = int(page[-1]['fundingTime']) + 1
        time.sleep(0.5)
    return rows


def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    out = {}
    for sym in ('BTCUSDT', 'ETHUSDT'):
        rows = fetch_symbol(sym)
        out[sym] = rows
        print(sym, len(rows), rows[0] if rows else None, rows[-1] if rows else None, flush=True)
    OUT.write_text(json.dumps(out), encoding='utf-8')
    print('DONE', OUT, flush=True)


if __name__ == '__main__':
    main()
