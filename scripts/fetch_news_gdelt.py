#!/usr/bin/env python3
"""Fetch quarterly GDELT DOC article lists via the US node (Singapore/China IPs get blanket 429).

Output: data/news/gdelt_q<YYYY>Q<n>_<term>.json
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'data' / 'news'
OUT.mkdir(parents=True, exist_ok=True)

US = (os.environ.get('GDELT_SSH_HOST') or '').strip()  # user@host，通过 ssh 在远端跑抓取
KEY = os.environ.get('GDELT_SSH_KEY', str(Path.home() / '.ssh' / 'id_rsa'))
TERMS = ['crypto', 'bitcoin', 'ethereum']
QUARTERS = [(y, q) for y in (2024, 2025, 2026) for q in (1, 2, 3, 4)]
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'


def qrange(y, q):
    sm = 3 * (q - 1) + 1
    em, ey = (sm + 3, y) if sm + 3 <= 12 else (sm + 3 - 12, y + 1)
    return f'{y}{sm:02d}01000000', f'{ey}{em:02d}01000000'


def _build_ssh_cmd(host: str, key: str, url: str) -> list[str]:
    """安全构造 SSH 与远端 curl 命令，防 SSH 选项注入与 Shell 命令注入。"""
    host = (host or '').strip()
    if not host or host.startswith('-'):
        raise ValueError('invalid GDELT_SSH_HOST: must be non-empty and not start with "-"')
    rcmd = (
        f"curl -sS -m 60 {shlex.quote(url)} "
        f"-H {shlex.quote('User-Agent: ' + UA)} "
        f"-H {shlex.quote('Referer: https://www.gdeltproject.org/')}"
    )
    return ['ssh', '-i', key, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '--', host, rcmd]


def fetch(y, q, term, maxrecords=250):
    host = (os.environ.get('GDELT_SSH_HOST') or US).strip()
    s, e = qrange(y, q)
    url = 'https://api.gdeltproject.org/api/v2/doc/doc?' + urllib.parse.urlencode(dict(
        query=term, mode='artlist', format='json', maxrecords=maxrecords,
        startdatetime=s, enddatetime=e, sort='hybridrel'))
    cmd = _build_ssh_cmd(host, KEY, url)
    for attempt in range(8):
        time.sleep(7 if attempt == 0 else 12 + 3 * (attempt % 3))
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=90)
            d = json.loads(p.stdout)
            if 'articles' in d:
                return d
            print(f'  retry {y}Q{q} {term}: {str(d)[:80]}', flush=True)
        except Exception as exc:  # noqa: BLE001 - 含 subprocess.TimeoutExpired 与 JSON 解析失败
            print(f'  retry {y}Q{q} {term}: {type(exc).__name__}: {str(exc)[:80]}', flush=True)
    raise RuntimeError(f'failed {y}Q{q} {term}')


def _write_atomic(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(tmp, path)


def main():
    host = (os.environ.get('GDELT_SSH_HOST') or US).strip()
    if not host or host.startswith('-'):
        raise SystemExit('请先设置合法的环境变量 GDELT_SSH_HOST (格式 user@host，不得以 - 开头)')
    missing = []
    for y, q in QUARTERS:
        for term in TERMS:
            p = OUT / f'gdelt_q{y}Q{q}_{term}.json'
            if p.exists() and p.stat().st_size > 50:
                print('skip', p.name, flush=True)
                continue
            try:
                d = fetch(y, q, term)
            except Exception as exc:  # noqa: BLE001
                print(f'FAILED {y}Q{q} {term}: {str(exc)[:70]}', flush=True)
                missing.append((y, q, term))
                continue
            _write_atomic(p, d)
            print(f'saved {p.name} n={len(d.get("articles", []))}', flush=True)
        time.sleep(3)
    for rnd in range(2):
        if not missing:
            break
        print(f'--- retry round {rnd + 1}: {len(missing)} missing ---', flush=True)
        left = []
        for y, q, term in missing:
            try:
                d = fetch(y, q, term)
            except Exception as exc:  # noqa: BLE001
                print(f'FAILED again {y}Q{q} {term}: {str(exc)[:60]}', flush=True)
                left.append((y, q, term))
                continue
            _write_atomic(OUT / f'gdelt_q{y}Q{q}_{term}.json', d)
            print(f'saved gdelt_q{y}Q{q}_{term}.json n={len(d.get("articles", []))}', flush=True)
        missing = left
    print('DONE missing=' + str(len(missing)) + (' ' + str(missing) if missing else ''), flush=True)


if __name__ == '__main__':
    main()
