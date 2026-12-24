"""DefiLlama：全链 TVL 与稳定币总市值 → data/news/chain.json
{"tvl": {day_int: usd}, "stablecoin": {day_int: usd}}
用法: python scripts/fetch_defillama.py
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def get(url: str, attempts: int = 4, timeout: int = 60):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as exc:
            last = exc
            time.sleep(2.0 * (i + 1))
    raise RuntimeError(f'DefiLlama 请求失败 {url}: {last}')


def main(now_sec: float | None = None):
    # 仅保留严格早于今日（已收盘完整 UTC 日）的数据，防止盘中未定型快照混入
    today_day = int(now_sec if now_sec is not None else time.time()) // 86400

    tvl_raw = get('https://api.llama.fi/v2/historicalChainTvl')
    if not isinstance(tvl_raw, list):
        raise RuntimeError(f'TVL 接口返回非列表: {type(tvl_raw).__name__}')
    tvl = {}
    for r in tvl_raw:
        try:
            day = int(r['date']) // 86400
            val = float(r['tvl'])
        except (KeyError, TypeError, ValueError):
            continue
        if day < today_day and math.isfinite(val):
            tvl[day] = val

    stb_raw = get('https://stablecoins.llama.fi/stablecoincharts/all')
    if not isinstance(stb_raw, list):
        raise RuntimeError(f'稳定币接口返回非列表: {type(stb_raw).__name__}')
    stb = {}
    for r in stb_raw:
        try:
            day = int(r['date']) // 86400
            val = float(r['totalCirculatingUSD']['peggedUSD'])
        except (KeyError, TypeError, ValueError):
            continue
        if day < today_day and math.isfinite(val):
            stb[day] = val

    if not tvl or not stb:
        raise RuntimeError(f'拉取结果为空，拒绝覆写: tvl={len(tvl)}, stablecoin={len(stb)}')

    out = dict(tvl=dict(sorted(tvl.items())), stablecoin=dict(sorted(stb.items())))
    p = ROOT / 'data/news/chain.json'
    _atomic_write_text(p, json.dumps(out))
    print('tvl', len(tvl), 'stablecoin', len(stb), '->', p)


if __name__ == '__main__':
    main()
