#!/usr/bin/env python3
"""拉取 Binance USDⓈ-M 永续合约资金费率历史（BTCUSDT & ETHUSDT，自 2024-01-01 至当前）。

输出: data/news/funding.json  { symbol: [[fundingTime_ms, fundingRate], ...] }
公开接口，无需 API Key (/fapi/v1/fundingRate)。
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'data' / 'news' / 'funding.json'
START = 1704067200000  # 2024-01-01T00:00:00Z


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def fetch_symbol(sym: str, start_ms: int = START, end_ms: int | None = None):
    end = int(end_ms if end_ms is not None else time.time() * 1000)
    by_ts: dict[int, float] = {}
    start = int(start_ms)
    while start <= end:
        qs = urllib.parse.urlencode(dict(symbol=sym, startTime=start, endTime=end, limit=1000))
        url = 'https://fapi.binance.com/fapi/v1/fundingRate?' + qs
        page = None
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=30) as r:
                    parsed = json.loads(r.read())
                if not isinstance(parsed, list):
                    raise ValueError(f'非列表响应: {str(parsed)[:120]}')
                page = parsed
                break
            except Exception as exc:  # noqa: BLE001
                print(f'  retry {sym}: {str(exc)[:80]}', flush=True)
                time.sleep(3 * (attempt + 1))
        else:
            raise RuntimeError(f'funding failed {sym}')
        if not page:
            break
        last_ts = start - 1
        for x in page:
            ts = int(x['fundingTime'])
            rate = float(x['fundingRate'])
            if math.isfinite(rate) and ts <= end:
                by_ts[ts] = rate
            if ts > last_ts:
                last_ts = ts
        if len(page) < 1000 or last_ts < start:
            break
        start = last_ts + 1
        time.sleep(0.5)
    return [[ts, rate] for ts, rate in sorted(by_ts.items())]


def main():
    end_ms = int(time.time() * 1000)
    out = {}
    for sym in ('BTCUSDT', 'ETHUSDT'):
        rows = fetch_symbol(sym, end_ms=end_ms)
        if not rows:
            raise RuntimeError(f'{sym} 资金费率拉取为空，拒绝覆写')
        out[sym] = rows
        print(sym, len(rows), rows[0], rows[-1], flush=True)
    _atomic_write_text(OUT, json.dumps(out))
    print('DONE', OUT, flush=True)


if __name__ == '__main__':
    main()
