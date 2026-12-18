#!/usr/bin/env python3
"""Fetch Binance official announcements (listings / delistings / airdrops) since 2024-01-01.

Public CMS endpoint used by binance.com/support/announcement. Titles only (enough for a
point-in-time events feed). Output: data/news/binance_ann.jsonl
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'data' / 'news' / 'binance_ann.jsonl'
CUTOFF = 1704067200000  # 2024-01-01T00:00:00Z
CATALOGS = {48: 'New Listing', 161: 'Delisting', 128: 'Airdrop'}
BASE = 'https://www.binance.com/bapi/composite/v1/public/cms/article/list/query'


def fetch(catalog, page, size=50):
    qs = urllib.parse.urlencode(dict(type=1, catalogId=catalog, pageNo=page, pageSize=size))
    for attempt in range(4):
        try:
            req = urllib.request.Request(BASE + '?' + qs, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            cats = (d.get('data') or {}).get('catalogs') or []
            for c in cats:
                if c.get('catalogId') == catalog:
                    return c.get('articles') or []
            return []
        except Exception as exc:  # noqa: BLE001
            print(f'  retry c{catalog} p{page}: {str(exc)[:80]}', flush=True)
            time.sleep(2 * (attempt + 1))
    return []


def main():
    rows, seen = [], set()
    for cat, name in CATALOGS.items():
        page = 1
        total_seen = 0
        while True:
            arts = fetch(cat, page)
            if not arts:
                break
            stop = False
            for a in arts:
                ts = a.get('releaseDate')
                if not ts:
                    continue
                if ts < CUTOFF:
                    stop = True
                    continue
                key = a.get('code') or a.get('id')
                if key in seen:
                    continue
                seen.add(key)
                rows.append(dict(date=datetime.fromtimestamp(ts / 1000, timezone.utc).strftime('%Y-%m-%d'),
                                 ts=ts, catalog=name, title=(a.get('title') or '').strip()))
                total_seen += 1
            page += 1
            time.sleep(0.25)
            if stop or page > 200:
                break
        print(f'{name}: {total_seen} rows (pages={page - 1})', flush=True)
    rows.sort(key=lambda r: r['ts'])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    print('DONE rows=%d %s..%s' % (len(rows), rows[0]['date'] if rows else None, rows[-1]['date'] if rows else None), flush=True)


if __name__ == '__main__':
    main()
