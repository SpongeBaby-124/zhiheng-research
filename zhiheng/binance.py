"""M2: Binance public spot market data adapter (read-only, no keys, no account).

Only official public market-data endpoints are used. Every response is persisted
verbatim next to the mandate so a result can be recomputed independently.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid

DAY_MS = 86_400_000
_INTERVAL_MS = {'1d': DAY_MS, '4h': 4 * 3_600_000, '1h': 3_600_000}
QUANT = Decimal('0.00000001')


class BinanceError(RuntimeError):
    pass


def _decimal(text: str) -> Decimal:
    try:
        value = Decimal(str(text))
    except InvalidOperation as exc:
        raise BinanceError(f'non-numeric kline field: {text!r}') from exc
    if not value.is_finite():
        raise BinanceError(f'non-finite kline field: {text!r}')
    return value


class BinanceSpotPublic:
    """Fetch closed klines and compute a window return.

    `end_time` is pinned to the last fully closed candle boundary so an in-progress
    candle can never be mistaken for a close.
    """

    def __init__(self, raw_dir, *, base_url='https://data-api.binance.vision', timeout=15.0, clock=None):
        self.raw_dir = Path(raw_dir)
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.clock = clock or (lambda: time.time())

    # ---------- transport ----------
    def _get(self, path, params):
        url = f"{self.base_url}{path}?{urlencode(params)}"
        req = Request(url, headers={'User-Agent': 'zhiheng-research/0.2 public-market-data'})
        with urlopen(req, timeout=self.timeout) as resp:
            return url, json.loads(resp.read().decode('utf-8'))

    # ---------- raw store ----------
    def _store_raw(self, meta, response):
        rel = Path('klines') / f"{meta['symbol']}-{meta['interval']}-{meta['end_time']}.json"
        target = self.raw_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(response, separators=(',', ':'), sort_keys=True)
        payload = dict(meta=meta, sha256=sha256(body.encode()).hexdigest(), response=response)
        tmp = target.with_name(f'{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        os.replace(tmp, target)
        return rel.as_posix()

    # ---------- market data ----------
    def closed_klines(self, symbol, *, interval='1d', window=7, now_ms=None):
        if interval not in _INTERVAL_MS:
            raise BinanceError(f'unsupported interval: {interval}')
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise BinanceError('window must be a positive integer')
        step = _INTERVAL_MS[interval]
        now_ms = int(now_ms if now_ms is not None else self.clock() * 1000)
        boundary = (now_ms // step) * step        # start of the in-progress period
        end_time = boundary - 1                   # last fully closed candle
        url, data = self._get('/api/v3/klines', dict(
            symbol=symbol, interval=interval, limit=window + 1, endTime=end_time))
        if not isinstance(data, list) or len(data) != window + 1:
            raise BinanceError(f'{symbol}: expected {window + 1} closed klines, got '
                               f'{len(data) if isinstance(data, list) else type(data).__name__}')
        for row in data:
            if not isinstance(row, list) or len(row) < 7:
                raise BinanceError(f'{symbol}: malformed kline row')
            if int(row[6]) >= boundary or int(row[6]) >= now_ms:
                raise BinanceError(f'{symbol}: in-progress candle returned')
        for prev, nxt in zip(data, data[1:]):
            if int(nxt[0]) - int(prev[0]) != step:
                raise BinanceError(f'{symbol}: non-contiguous klines')
        return url, data, end_time

    def window_return(self, symbol, *, interval='1d', window=7, now_ms=None):
        """Return the closed-window return plus a verifiable reference to raw bytes."""
        url, data, end_time = self.closed_klines(symbol, interval=interval, window=window, now_ms=now_ms)
        first_close, last_close = _decimal(data[0][4]), _decimal(data[-1][4])
        if first_close <= 0 or last_close <= 0:
            raise BinanceError(f'{symbol}: non-positive close')
        value = (last_close / first_close - 1).quantize(QUANT)
        available_ms = int(data[-1][6]) + 1     # moment the last candle is closed
        meta = dict(symbol=symbol, interval=interval, window=window, end_time=end_time,
                    request_url=url, fetched_at_ms=int(now_ms if now_ms is not None else self.clock() * 1000))
        raw_rel = self._store_raw(meta, data)
        return dict(symbol=symbol, interval=interval, window=window, end_time=end_time,
                    window_start_ms=int(data[0][0]), window_end_ms=int(data[-1][6]),
                    available_ms=available_ms, first_close=str(first_close), last_close=str(last_close),
                    value=value, raw_ref=raw_rel, request_url=url)


def recompute_window_return(raw_path):
    """Independently recompute a stored raw response; returns dict(summary, value)."""
    payload = json.loads(Path(raw_path).read_text(encoding='utf-8'))
    rows = payload['response']
    body = json.dumps(rows, separators=(',', ':'), sort_keys=True)
    digest = sha256(body.encode()).hexdigest()
    stored_sha = payload.get('sha256')
    if not isinstance(stored_sha, str) or not stored_sha.strip() or digest != stored_sha:
        raise BinanceError('raw response digest mismatch')
    meta = payload.get('meta') or {}
    if len(rows) != int(meta.get('window', 0)) + 1:
        raise BinanceError('raw response row count does not match window')
    first, last = _decimal(rows[0][4]), _decimal(rows[-1][4])
    if first <= 0 or last <= 0:
        raise BinanceError('raw response non-positive close')
    value = (last / first - 1).quantize(QUANT)
    return dict(meta=meta, first_close=str(first), last_close=str(last), value=value)
