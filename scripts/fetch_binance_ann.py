#!/usr/bin/env python3
"""Fetch Binance official announcements (listings / delistings / airdrops) since 2024-01-01.

Public CMS endpoint used by binance.com/support/announcement. Output: data/news/binance_ann.jsonl
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'data' / 'news' / 'binance_ann.jsonl'
CUTOFF = 1704067200000  # 2024-01-01T00:00:00Z
CATALOGS = {48: 'New Listing', 161: 'Delisting', 128: 'Airdrop'}
BASE = 'https://www.binance.com/bapi/composite/v1/public/cms/article/list/query'


def fetch(catalog, page, size=50):
    qs = urllib.parse.urlencode(dict(type=1, catalogId=catalog, pageNo=page, pageSize=size))
    last = None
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
            last = exc
            print(f'  retry c{catalog} p{page}: {str(exc)[:80]}', flush=True)
            time.sleep(2 * (attempt + 1))
    # 失败必须抛异常中止写盘，绝不返回 [] 伪装末页覆写已有完整文件
    raise RuntimeError(f'binance_ann fetch failed catalog={catalog} page={page}: {last}')


def main():
    rows_by_key: dict[str, dict] = {}
    for cat, name in CATALOGS.items():
        page = 1
        total_seen = 0
        while True:
            arts = fetch(cat, page)
            if not arts:
                break
            any_recent = False
            for a in arts:
                ts = a.get('releaseDate')
                if not ts:
                    continue
                if ts < CUTOFF:
                    continue
                any_recent = True
                code = a.get('code')
                key = str(code or a.get('id'))
                link = f'https://www.binance.com/en/support/announcement/detail/{code}' if code else ''
                if key in rows_by_key:
                    # 同公告归属多个类目时合并标签而不丢失
                    if name not in rows_by_key[key]['catalogs']:
                        rows_by_key[key]['catalogs'].append(name)
                    continue
                rows_by_key[key] = dict(
                    date=datetime.fromtimestamp(ts / 1000, timezone.utc).strftime('%Y-%m-%d'),
                    ts=ts, catalog=name, catalogs=[name], code=code, link=link,
                    title=(a.get('title') or '').strip(),
                )
                total_seen += 1
            page += 1
            time.sleep(0.25)
            # 仅当整页全部条目均早于 CUTOFF（排除首页置顶旧规则帖干扰）才停止翻页
            if not any_recent:
                break
            if page > 200:
                print(f'WARN {name}: reached page cap 200', flush=True)
                break
        print(f'{name}: {total_seen} rows (pages={page - 1})', flush=True)
    rows = sorted(rows_by_key.values(), key=lambda r: r['ts'])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_name(f'{OUT.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    tmp.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    os.replace(tmp, OUT)
    print('DONE rows=%d %s..%s' % (len(rows), rows[0]['date'] if rows else None, rows[-1]['date'] if rows else None), flush=True)


if __name__ == '__main__':
    main()
