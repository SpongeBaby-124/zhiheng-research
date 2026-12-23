"""FRED 宏观日度序列 → data/news/macro_fred.json
{series_key: {day_int: float}}
series: sp500, nasdaq, vix, us10y, dxy, oil
用法: python scripts/fetch_fred.py [--start 2024-01-01] [--end 2026-12-17]
"""
import argparse, json, urllib.request
from datetime import datetime
from pathlib import Path

SERIES = {'sp500': 'SP500', 'nasdaq': 'NASDAQCOM', 'vix': 'VIXCLS', 'us10y': 'DGS10',
          'dxy': 'DTWEXBGS', 'oil': 'DCOILWTICO'}
ROOT = Path(__file__).resolve().parent.parent


def get(series, start, end):
    url = f'https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}&coed={end}'
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36', 'Accept': 'text/csv,*/*;q=0.8', 'Accept-Language': 'en-US,en;q=0.9'})
    txt = urllib.request.urlopen(req, timeout=40).read().decode('utf-8', 'replace')
    out = {}
    for line in txt.splitlines()[1:]:
        parts = line.split(',')
        if len(parts) != 2:
            continue
        try:
            d = int(datetime.strptime(parts[0], '%Y-%m-%d').timestamp()) // 86400
            out[d] = float(parts[1])
        except Exception:
            continue
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2024-01-01'); ap.add_argument('--end', default='2026-12-17')
    ap.add_argument('--out', default=str(ROOT / 'data/news/macro_fred.json'))
    a = ap.parse_args()
    res = {}
    for k, s in SERIES.items():
        res[k] = get(s, a.start, a.end)
        print(k, s, len(res[k]), min(res[k]) if res[k] else None, max(res[k]) if res[k] else None, flush=True)
    Path(a.out).write_text(json.dumps(res), encoding='utf-8')
    print('DONE', a.out)


if __name__ == '__main__':
    main()
