"""Arctic Shift 拉 Reddit 历史帖（支持完整 URL 去重、周内游标翻页与退避重试）。
按周、按 subreddit → data/news/reddit.jsonl
字段: {date, ts, sub, title, score, num_comments, link}
用法: python scripts/fetch_reddit.py --start 2025-06-01 --end 2026-12-17 --sleep 1.0
"""
import argparse, json, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUBS = ['CryptoCurrency', 'Bitcoin', 'ethereum']
API = 'https://arctic-shift.photon-reddit.com/api/posts/search'


def normalize_link(raw_link: str) -> str:
    """统一构造完整 Reddit URL，确保断点续抓查重与写盘格式完全一致。"""
    s = (raw_link or '').strip()
    if s.startswith('http://') or s.startswith('https://'):
        return s
    return 'https://reddit.com' + (s if s.startswith('/') else '/' + s)


def fetch(sub, after_ts, before_ts, limit=100, retries=3):
    q = urllib.parse.urlencode(dict(subreddit=sub, after=int(after_ts), before=int(before_ts),
                                    limit=limit, sort='asc'))
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(API + '?' + q, headers={'User-Agent': 'zhiheng-research/0.2'})
            return json.loads(urllib.request.urlopen(req, timeout=40).read()).get('data') or []
        except Exception as exc:
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2025-06-01'); ap.add_argument('--end', default='2026-12-17')
    ap.add_argument('--out', default=str(ROOT / 'data/news/reddit.jsonl'))
    ap.add_argument('--sleep', type=float, default=1.0)
    ap.add_argument('--max-pages', type=int, default=20, help='每周每版块最大翻页数')
    a = ap.parse_args()
    start = datetime.strptime(a.start, '%Y-%m-%d').replace(tzinfo=timezone.utc)
    end = datetime.strptime(a.end, '%Y-%m-%d').replace(tzinfo=timezone.utc) + timedelta(days=1)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if out.exists():
        for l in out.read_text(encoding='utf-8').splitlines():
            if not l.strip():
                continue
            try:
                seen.add(normalize_link(json.loads(l)['link']))
            except Exception:
                pass
    wk = start; n = 0
    with out.open('a', encoding='utf-8') as f:
        while wk < end:
            nxt = min(wk + timedelta(days=7), end)
            d1 = wk.strftime('%Y-%m-%d')
            lo_ts, hi_ts = int(wk.timestamp()), int(nxt.timestamp())
            for sub in SUBS:
                cur_after = lo_ts
                got_tot = kept = 0
                for _page in range(a.max_pages):
                    try:
                        rows = fetch(sub, cur_after, hi_ts, limit=100)
                    except Exception as e:
                        print(f'[{d1}] {sub} FAIL {type(e).__name__}: {e}', flush=True)
                        break
                    if not rows:
                        break
                    got_tot += len(rows)
                    max_ts = cur_after
                    for r in rows:
                        ts = int(r.get('created_utc') or 0)
                        if ts > max_ts:
                            max_ts = ts
                        if not ts or not (lo_ts <= ts < hi_ts):
                            continue
                        raw_link = r.get('permalink') or r.get('id') or ''
                        if not raw_link:
                            continue
                        full_link = normalize_link(raw_link)
                        if full_link in seen:
                            continue
                        seen.add(full_link)
                        rec = dict(date=datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%d'), ts=ts * 1000,
                                   sub=sub, title=(r.get('title') or '')[:400], score=int(r.get('score') or 0),
                                   num_comments=int(r.get('num_comments') or 0), link=full_link)
                        f.write(json.dumps(rec, ensure_ascii=False) + '\n'); kept += 1; n += 1
                    f.flush()
                    if len(rows) < 100 or max_ts <= cur_after:
                        break
                    cur_after = max_ts + 1
                    time.sleep(a.sleep)
                print(f'[{d1}] {sub} got={got_tot} kept={kept} total={n}', flush=True)
                time.sleep(a.sleep)
            wk = nxt
    print('DONE', n)


if __name__ == '__main__':
    main()
