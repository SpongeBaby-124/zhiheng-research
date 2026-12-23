"""Arctic Shift 拉 Reddit 历史帖（Reddit 官方历史接口已关，这是社区维护的 dump 索引）。
按周、按 subreddit（limit 最大 100）→ data/news/reddit.jsonl
字段: {date, ts, sub, title, score, num_comments, link}
用法: python scripts/fetch_reddit.py --start 2025-06-01 --end 2026-12-17 --sleep 1.0
"""
import argparse, json, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUBS = ['CryptoCurrency', 'Bitcoin', 'ethereum']
API = 'https://arctic-shift.photon-reddit.com/api/posts/search'


def fetch(sub, d1, d2, limit=100):
    q = urllib.parse.urlencode(dict(subreddit=sub, after=d1, before=d2, limit=limit))
    req = urllib.request.Request(API + '?' + q, headers={'User-Agent': 'zhiheng-research/0.1'})
    return json.loads(urllib.request.urlopen(req, timeout=40).read()).get('data') or []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2025-06-01'); ap.add_argument('--end', default='2026-12-17')
    ap.add_argument('--out', default=str(ROOT / 'data/news/reddit.jsonl'))
    ap.add_argument('--sleep', type=float, default=1.0)
    a = ap.parse_args()
    start = datetime.strptime(a.start, '%Y-%m-%d').replace(tzinfo=timezone.utc)
    end = datetime.strptime(a.end, '%Y-%m-%d').replace(tzinfo=timezone.utc) + timedelta(days=1)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if out.exists():
        for l in out.read_text(encoding='utf-8').splitlines():
            try: seen.add(json.loads(l)['link'])
            except Exception: pass
    f = out.open('a', encoding='utf-8')
    wk = start; n = 0
    while wk < end:
        nxt = min(wk + timedelta(days=7), end)
        d1, d2 = wk.strftime('%Y-%m-%d'), nxt.strftime('%Y-%m-%d')
        for sub in SUBS:
            try:
                rows = fetch(sub, d1, d2)
            except Exception as e:
                print(f'[{d1}] {sub} FAIL {type(e).__name__}: {e}', flush=True); time.sleep(3); continue
            kept = 0
            for r in rows:
                ts = int(r.get('created_utc') or 0)
                if not ts or not (wk.timestamp() <= ts < nxt.timestamp()):
                    continue
                link = r.get('permalink') or r.get('id') or ''
                if link in seen: continue
                seen.add(link)
                rec = dict(date=datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%d'), ts=ts * 1000,
                           sub=sub, title=(r.get('title') or '')[:400], score=int(r.get('score') or 0),
                           num_comments=int(r.get('num_comments') or 0), link='https://reddit.com' + (link if str(link).startswith('/') else '/' + str(link)))
                f.write(json.dumps(rec, ensure_ascii=False) + '\n'); kept += 1; n += 1
            f.flush()
            print(f'[{d1}] {sub} got={len(rows)} kept={kept} total={n}', flush=True)
            time.sleep(a.sleep)
        wk = nxt
    f.close(); print('DONE', n)


if __name__ == '__main__':
    main()
