"""抓 Google News RSS 的历史加密新闻标题（按周切片，pubDate 落在窗口内才收）。

用法：python scripts/fetch_gnews.py --start 2025-06-01 --end 2026-12-17 --out data/news/gnews.jsonl
两条查询轮换：① 15 个成分币名 ② 宏观/监管（fed/cpi/etf/sec/hack/regulation）。
输出 jsonl: {"date": "YYYY-MM-DD", "ts": ms, "title": ..., "source": ..., "query": "name|macro", "link": ...}
"""
import argparse, json, time, urllib.parse, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

NAMES = ["bitcoin", "ethereum", "solana", "xrp", "dogecoin", "cardano", "chainlink", "avalanche",
         "litecoin", "tron", "near protocol", "hyperliquid", "sui", "zcash", "bnb"]
MACRO = ["crypto federal reserve", "crypto cpi inflation", "crypto etf sec", "crypto hack exploit",
         "crypto regulation"]

def query(q, hl="en-US", gl="US", ceid="US:en"):
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + f"&hl={hl}&gl={gl}&ceid={ceid}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    return ET.fromstring(raw).findall(".//item")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-06-01")
    ap.add_argument("--end", default="2026-12-17")
    ap.add_argument("--out", default="data/news/gnews.jsonl")
    ap.add_argument("--sleep", type=float, default=10.0)
    a = ap.parse_args()
    start = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(a.end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if out.exists():
        for l in out.read_text(encoding='utf-8').splitlines():
            try: seen.add(json.loads(l)["title"].lower()[:80] + json.loads(l)["date"])
            except Exception: pass
    f = out.open("a", encoding="utf-8")
    n_new = 0; wk = start; i = 0
    while wk < end:
        nxt = min(wk + timedelta(days=7), end)
        d1, d2 = wk.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
        KWS = ["bitcoin", "ethereum", "solana", "crypto market", "altcoin"]
        qs = [(f"kw:{k}", f"{k} after:{d1} before:{d2}") for k in KWS]
        for tag, q in qs:
            items = None
            for attempt in range(3):
                try:
                    items = query(q); break
                except Exception as e:
                    print(f"[{d1}] {tag} FAIL#{attempt} {type(e).__name__}: {e}; backoff 75s", flush=True)
                    time.sleep(75)
            if items is None:
                continue
            cnt = 0
            for it in items:
                try:
                    ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
                except Exception:
                    continue
                if not (wk.timestamp() <= ts < nxt.timestamp()):
                    continue
                title = (it.findtext("title") or "").strip()
                if not title: continue
                date = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                key = title.lower()[:80] + date
                if key in seen: continue
                seen.add(key)
                rec = dict(date=date, ts=int(ts * 1000), title=title, source=it.findtext("source") or "",
                           query=tag, link=it.findtext("link") or "")
                f.write(json.dumps(rec, ensure_ascii=False) + "\n"); f.flush(); cnt += 1; n_new += 1
            print(f"[{d1}] {tag} items={len(items)} kept={cnt} total_new={n_new}", flush=True)
            time.sleep(a.sleep)
        wk = nxt; i += 1
    f.close()
    print("DONE new=", n_new, "file=", a.out, flush=True)

if __name__ == "__main__":
    main()
