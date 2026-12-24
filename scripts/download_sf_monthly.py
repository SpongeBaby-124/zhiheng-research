"""下载 Binance 公开月度 1d K 线（无幸存者偏差全量 USDT 现货集合）。

使用 data.binance.vision（S3 列表与月度 zip），包含后续已退市标的。
月度 zip 缓存在 data/sf/monthly/<SYM>/，解析后日线序列写入 data/sf/series/<SYM>.json。
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import io
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
from urllib.parse import quote
import urllib.request
import uuid
import zipfile

BASE = 'https://data.binance.vision'
ROOT = Path(__file__).resolve().parent.parent
SF = ROOT.parent / 'data' / 'sf'
MONTHLY = SF / 'monthly'
SERIES = SF / 'series'


class NotFoundError(RuntimeError):
    """远端月度归档不存在（HTTP 404），无需重试。"""


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}')
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode('utf-8'))


def fetch(url, timeout=40, attempts=4):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(quote(url, safe=':/'), headers={'User-Agent': 'zhiheng-research/0.3'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFoundError(f'404 not found: {url}') from exc
            last = exc
            retry_after = exc.headers.get('Retry-After') if exc.headers else None
            delay = float(retry_after) if (retry_after and retry_after.isdigit()) else 1.5 * (i + 1)
            time.sleep(min(delay, 30.0))
        except Exception as exc:  # 重试瞬时网络错误
            last = exc
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f'fetch failed {url}: {last}')


def parse_month(raw: bytes):
    """解析完整 UTC 日线，返回 [[date, close, quote_volume], ...]。"""
    rows = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        if not names:
            raise zipfile.BadZipFile('empty zip archive')
        text = z.read(names[0]).decode('utf-8')
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0].isdigit():
            continue
        open_ms = int(row[0])
        close_ms = int(row[6])
        if open_ms > 10**14:  # 2025+ 月度归档采用微秒时间戳
            open_ms //= 1000
            close_ms //= 1000
        if close_ms - open_ms != 86_400_000 - 1:
            continue
        day = time.strftime('%Y-%m-%d', time.gmtime(open_ms / 1000))
        rows.append([day, float(row[4]), float(row[7])])
    return rows


def process_symbol(args):
    sym, months = args
    out_dir = MONTHLY / sym
    out_dir.mkdir(parents=True, exist_ok=True)
    series = {}
    failed_months = []
    for m in months:
        zpath = out_dir / f'{sym}-1d-{m}.zip'
        url = f'{BASE}/data/spot/monthly/klines/{sym}/1d/{sym}-1d-{m}.zip'
        try:
            if zpath.exists():
                raw = zpath.read_bytes()
                try:
                    parsed = parse_month(raw)
                except (zipfile.BadZipFile, EOFError, UnicodeDecodeError, ValueError):
                    # 本地缓存损坏，删除后自动重下一次
                    zpath.unlink(missing_ok=True)
                    raw = fetch(url)
                    parsed = parse_month(raw)
                    _atomic_write_bytes(zpath, raw)
            else:
                raw = fetch(url)
                parsed = parse_month(raw)
                _atomic_write_bytes(zpath, raw)
            for day, close, qvol in parsed:
                series[day] = [close, qvol]
        except NotFoundError:
            # 该月尚未上线或已下线无归档，正常跳过
            continue
        except Exception as exc:
            failed_months.append((m, str(exc)))
            print(f'WARN {sym} {m}: {exc}', file=sys.stderr)

    spath = SERIES / f'{sym}.json'
    if failed_months:
        # 存在拉取/解析失败的月份，禁止用不完整序列覆写已有完整文件
        print(f'SKIP WRITE {sym}: {len(failed_months)} failed month(s)', file=sys.stderr)
        return sym, len(series), failed_months

    ordered = dict(sorted(series.items()))
    _atomic_write_text(spath, json.dumps(ordered, separators=(',', ':')))
    return sym, len(ordered), failed_months


def main():
    keys = json.loads((SF / 'month_keys.json').read_text(encoding='utf-8'))
    tasks = sorted(keys.items())
    t0 = time.time()
    done = 0
    total_rows = 0
    failures = []
    with cf.ThreadPoolExecutor(24) as ex:
        for sym, n, failed_months in ex.map(process_symbol, tasks):
            done += 1
            total_rows += n
            if failed_months:
                failures.append((sym, failed_months))
            if done % 100 == 0 or done == len(tasks):
                print(f'{done}/{len(tasks)} symbols, {total_rows} day-rows, {time.time()-t0:.0f}s', flush=True)
    print('DONE', len(tasks), 'symbols', total_rows, 'rows', f'{time.time()-t0:.0f}s')
    if failures:
        print(f'FAILED {len(failures)} symbol(s): {[s for s, _ in failures[:20]]}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
