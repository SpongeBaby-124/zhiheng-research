"""抓 Google News RSS 的历史加密新闻标题（按周切片，pubDate 落在窗口内才收）。

用法：python scripts/fetch_gnews.py --start 2025-06-01 --end 2026-12-17 --mode all
支持 --mode: kws（泛加密 5 词）/ names（15 成分币）/ macro（宏观监管）/ all（全部）。
输出 jsonl: {"date": "YYYY-MM-DD", "ts": ms, "title": ..., "source": ..., "query": ..., "link": ...}
"""
import argparse, json, time, urllib.parse, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = ["bitcoin", "ethereum", "solana", "xrp", "dogecoin", "cardano", "chainlink", "avalanche",
         "litecoin", "tron", "near protocol", "hyperliquid", "sui", "zcash", "bnb"]
MACRO = ["crypto federal reserve", "crypto cpi inflation", "crypto etf sec", "crypto hack exploit",
         "crypto regulation"]
KWS = ["bitcoin", "ethereum", "solana", "crypto market", "altcoin"]


def query(q, hl="en-US", gl="US", ceid="US:en"):
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + f"&hl={hl}&gl={gl}&ceid={ceid}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    return ET.fromstring(raw).findall(".//item")


def build_queries(mode: str, d1: str, d2: str) -> list[tuple[str, str]]:
    qs: list[tuple[str, str]] = []
    if mode in ("kws", "all"):
        qs += [(f"kw:{k}", f"{k} after:{d1} before:{d2}") for k in KWS]
    if mode in ("names", "all"):
        qs += [(f"name:{k}", f"{k} after:{d1} before:{d2}") for k in NAMES]
    if mode in ("macro", "all"):
        qs += [(f"macro:{k}", f"{k} after:{d1} before:{d2}") for k in MACRO]
    return qs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-06-01")
    ap.add_argument("--end", default="2026-12-17")
    ap.add_argument("--mode", choices=["kws", "names", "macro", "all"], default="all")
    ap.add_argument("--out", default=str(ROOT / "data/news/gnews.jsonl"))
    ap.add_argument("--sleep", type=float, default=10.0)
    a = ap.parse_args()
    start = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(a.end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if out.exists():
        for l in out.read_text(encoding='utf-8').splitlines():
            if not l.strip():
                continue
            try:
                obj = json.loads(l)
                seen.add(obj["title"].lower()[:80] + obj["date"])
            except Exception:
                pass
    n_new = 0; wk = start
    with out.open("a", encoding="utf-8") as f:
        while wk < end:
            nxt = min(wk + timedelta(days=7), end)
            d1, d2 = wk.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
            for tag, q in build_queries(a.mode, d1, d2):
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
                        dt = parsedate_to_datetime(it.findtext("pubDate"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        ts = dt.timestamp()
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
            wk = nxt
    print("DONE new=", n_new, "file=", out, flush=True)


if __name__ == "__main__":
    main()
