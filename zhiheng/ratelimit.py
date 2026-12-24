"""Cross-process concurrency cap + 429/5xx backoff for OpenAI-compatible endpoints.

The antdigital MaaS endpoint allows only ~3 in-flight requests per key (the 4th returns
429 `rpm_limit_exceeded`). Two simworld rounds running at once can burst past that
(planner + up to 3 worker slots each), so every model request made by this package goes
through BackoffTransport:

  * at most N requests in flight across ALL local processes (flock on N slot files);
  * 429 / 5xx retried with exponential backoff + jitter (Retry-After honored);
  * everything else passes through untouched.

Env knobs: ZHIHENG_MAX_CONCURRENT (default 3), ZHIHENG_MAX_RETRIES (default 5),
ZHIHENG_RATE_LOCK_DIR (default /tmp/zhiheng-ratelimit).
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows 环境无 fcntl，回退到标准库 msvcrt 文件锁
    fcntl = None
    import msvcrt

try:
    import httpx2 as httpx  # this venv ships openai 3.x on httpx2
    _HTTPX_NAME = 'httpx2'
except ImportError:  # pragma: no cover - older envs
    import httpx
    _HTTPX_NAME = 'httpx'

RETRY_STATUS = {429, 500, 502, 503, 504}
DEFAULT_LOCK_DIR = str(Path(tempfile.gettempdir()) / 'zhiheng-ratelimit')


def _lock_slot(fh) -> None:
    """跨平台非阻塞排他锁。"""
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)


def _unlock_slot(fh) -> None:
    """跨平台解锁。"""
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    else:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class CrossProcessSlots:
    """N global slots shared by every process that uses the same lock dir.

    acquire() returns a token (the locked fd); release(token) unlocks it. Each
    concurrent holder keeps its own file object alive, otherwise GC would close
    the fd and silently drop the lock.
    """

    def __init__(self, n: int | None = None, lock_dir: str | None = None):
        self.n = n or _env_int('ZHIHENG_MAX_CONCURRENT', 3)
        self.dir = Path(lock_dir or os.environ.get('ZHIHENG_RATE_LOCK_DIR', DEFAULT_LOCK_DIR))
        self.dir.mkdir(parents=True, exist_ok=True)

    async def acquire(self):
        while True:
            for i in range(self.n):
                f = open(self.dir / f'slot-{i}', 'a+b')
                try:
                    _lock_slot(f)
                except OSError:
                    f.close()
                    continue
                return f
            await asyncio.sleep(0.05 + random.random() * 0.1)

    def release(self, token):
        if token is None:
            return
        try:
            _unlock_slot(token)
        finally:
            token.close()


class BackoffTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner=None, *, max_concurrent=None, max_retries=None,
                 base_delay=2.0, max_delay=60.0, sleep=asyncio.sleep, lock_dir=None):
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.max_retries = _env_int('ZHIHENG_MAX_RETRIES', 5) if max_retries is None else max_retries
        self.slots = CrossProcessSlots(max_concurrent, lock_dir)
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._sleep = sleep
        self.retries = 0

    def _delay(self, resp, attempt: int) -> float:
        ra = resp.headers.get('retry-after') if resp is not None else None
        if ra:
            try:
                return min(self.max_delay, float(ra))
            except ValueError:
                pass
        return min(self.max_delay, self.base_delay * (2 ** attempt)) * (0.75 + random.random() * 0.5)

    async def handle_async_request(self, request):
        attempt = 0
        while True:
            token = await self.slots.acquire()
            err = None
            resp = None
            retry_resp = None
            bad_empty_finish = False
            try:
                resp = await self.inner.handle_async_request(request)
                if resp.status_code in RETRY_STATUS and attempt < self.max_retries:
                    await resp.aread()
                    await resp.aclose()
                    retry_resp = resp
                else:
                    # 兜底上游偶发畸形响应：在持槽与传输异常保护内读完 JSON 响应体再释放槽位，
                    # 既防止响应未读完提前突破并发上限，又能在 aread() 断连时正常退避重试
                    ctype = (resp.headers.get('content-type') or '').lower()
                    if resp.status_code == 200 and 'json' in ctype:
                        raw = await resp.aread()
                        if attempt < self.max_retries:
                            try:
                                data = json.loads(raw)
                                choices = data.get('choices') if isinstance(data, dict) else None
                                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                                    if choices[0].get('finish_reason') == '':
                                        bad_empty_finish = True
                            except Exception:
                                pass
                            if bad_empty_finish:
                                await resp.aclose()
            except (httpx.TransportError, OSError) as exc:
                err = exc
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
            finally:
                # 无论成功、重试还是传输异常，必须先释放并发槽位再退避等待
                self.slots.release(token)
            if err is not None:
                if attempt >= self.max_retries:
                    raise err
                delay = self._delay(None, attempt)
                attempt += 1
                self.retries += 1
                await self._sleep(delay)
                continue
            if retry_resp is not None:
                delay = self._delay(retry_resp, attempt)
                attempt += 1
                self.retries += 1
                await self._sleep(delay)
                continue
            if bad_empty_finish:
                delay = self._delay(None, attempt)
                attempt += 1
                self.retries += 1
                await self._sleep(delay)
                continue
            return resp

    async def aclose(self):
        await self.inner.aclose()


def build_http_client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=BackoffTransport(**kw),
                             timeout=httpx.Timeout(600.0, connect=15.0))
