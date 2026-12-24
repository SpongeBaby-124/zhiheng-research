"""FRED 宏观日度序列 → data/news/macro_fred.json
{series_key: {day_int: float}}
series: sp500, nasdaq, vix, us10y, dxy, oil
用法: python scripts/fetch_fred.py [--start 2024-01-01] [--end 2026-12-17]
"""
import argparse, json, os, time, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path

SERIES = {'sp500': 'SP500', 'nasdaq': 'NASDAQCOM', 'vix': 'VIXCLS', 'us10y': 'DGS10',
          'dxy': 'DTWEXBGS', 'oil': 'DCOILWTICO'}
ROOT = Path(__file__).resolve().parent.parent


def parse_fred_csv(txt: str) -> dict[int, float]:
    """严格按 UTC 零点解析 FRED 日期，杜绝本地时区偏移导致的 -1 天前视偏差。"""
    lines = [l for l in txt.splitlines() if l.strip()]
    if not lines or ',' not in lines[0] or lines[0].lstrip().startswith('<'):
        raise ValueError('invalid FRED CSV response (possible HTML error/rate-limit page)')
    out = {}
    for line in lines[1:]:
        parts = line.split(',')
        if len(parts) != 2:
            continue
        try:
            dt = datetime.strptime(parts[0].strip(), '%Y-%m-%d').replace(tzinfo=timezone.utc)
            d = int(dt.timestamp()) // 86400
            out[d] = float(parts[1].strip())
        except Exception:
            continue
    return out


def get(series, start, end, retries=3):
    url = f'https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}&coed={end}'
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Accept': 'text/csv,*/*;q=0.8', 'Accept-Language': 'en-US,en;q=0.9',
    }
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            txt = urllib.request.urlopen(req, timeout=40).read().decode('utf-8', 'replace')
            parsed = parse_fred_csv(txt)
            if not parsed:
                raise ValueError(f'empty FRED series for {series}')
            return parsed
        except Exception as exc:
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f'FRED fetch failed for {series}: {last}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2024-01-01'); ap.add_argument('--end', default='2026-12-17')
    ap.add_argument('--out', default=str(ROOT / 'data/news/macro_fred.json'))
    a = ap.parse_args()
    res = {}
    for k, s in SERIES.items():
        res[k] = get(s, a.start, a.end)
        print(k, s, len(res[k]), min(res[k]) if res[k] else None, max(res[k]) if res[k] else None, flush=True)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f'{out.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    tmp.write_text(json.dumps(res), encoding='utf-8')
    os.replace(tmp, out)
    print('DONE', out)


if __name__ == '__main__':
    main()
