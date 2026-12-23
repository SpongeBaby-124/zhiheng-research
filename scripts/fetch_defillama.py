"""DefiLlama：全链 TVL 与稳定币总市值 → data/news/chain.json
{"tvl": {day_int: usd}, "stablecoin": {day_int: usd}}
用法: python scripts/fetch_defillama.py
"""
import json, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def get(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    return json.loads(urllib.request.urlopen(req, timeout=60).read())


def main():
    tvl = {}
    for r in get('https://api.llama.fi/v2/historicalChainTvl'):
        tvl[int(r['date']) // 86400] = float(r['tvl'])
    stb = {}
    for r in get('https://stablecoins.llama.fi/stablecoincharts/all'):
        try:
            stb[int(r['date']) // 86400] = float(r['totalCirculatingUSD']['peggedUSD'])
        except Exception:
            continue
    out = dict(tvl=tvl, stablecoin=stb)
    p = ROOT / 'data/news/chain.json'
    p.write_text(json.dumps(out), encoding='utf-8')
    print('tvl', len(tvl), 'stablecoin', len(stb), '->', p)


if __name__ == '__main__':
    main()
