import json
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from zhiheng.binance import (BinanceError, BinanceSpotPublic, DAY_MS,
                             recompute_window_return)

NOW_MS = 1797465600000 + 36_000_000  # 2026-12-17 10:00 UTC
BOUNDARY = 1797465600000


def rows_for(boundary, window=7, starts_at=100):
    out = []
    for i in range(window + 1):
        open_t = boundary - (window + 1 - i) * DAY_MS
        close = Decimal(starts_at + i * 2)
        out.append([open_t, str(close), str(close), str(close), str(close), '1',
                    open_t + DAY_MS - 1, '1', 1, '1', '0', '0'])
    return out


class FixtureAdapter(BinanceSpotPublic):
    def __init__(self, raw_dir, rows, **kw):
        super().__init__(raw_dir, clock=lambda: NOW_MS / 1000, **kw)
        self.rows, self.calls = rows, []

    def _get(self, path, params):
        self.calls.append((path, dict(params)))
        return 'https://fixture' + path, self.rows


class BinanceAdapterTests(unittest.TestCase):
    def test_closed_window_and_raw_recompute(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = FixtureAdapter(tmp, rows_for(BOUNDARY))
            obs = a.window_return('BTCUSDT', window=7)
            self.assertEqual(a.calls[0][1]['limit'], 8)
            self.assertEqual(a.calls[0][1]['endTime'], BOUNDARY - 1)
            self.assertEqual(obs['value'], Decimal('0.14'))
            self.assertEqual(obs['available_ms'], BOUNDARY)
            raw = Path(tmp) / obs['raw_ref']
            self.assertTrue(raw.exists())
            rec = recompute_window_return(raw)
            self.assertEqual(rec['value'], obs['value'])
            self.assertEqual(rec['first_close'], '100')

    def test_in_progress_candle_rejected(self):
        rows = rows_for(BOUNDARY)
        rows[-1][6] = BOUNDARY  # still forming at the boundary
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(BinanceError, 'in-progress'):
                FixtureAdapter(tmp, rows).window_return('BTCUSDT', window=7)

    def test_wrong_count_and_noncontiguous_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(BinanceError):
                FixtureAdapter(tmp, rows_for(BOUNDARY)[:-1]).window_return('BTCUSDT', window=7)
            rows = rows_for(BOUNDARY)
            rows[1][0] += 1000
            with self.assertRaises(BinanceError):
                FixtureAdapter(tmp, rows).window_return('BTCUSDT', window=7)

    def test_raw_digest_tamper_and_missing_sha256_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = FixtureAdapter(tmp, rows_for(BOUNDARY))
            obs = a.window_return('BTCUSDT', window=7)
            raw = Path(tmp) / obs['raw_ref']
            payload = json.loads(raw.read_text(encoding='utf-8'))

            # 篡改数据但保留旧摘要
            tampered = dict(payload, response=[list(r) for r in payload['response']])
            tampered['response'][-1][4] = '999'
            raw.write_text(json.dumps(tampered), encoding='utf-8')
            with self.assertRaisesRegex(BinanceError, 'digest'):
                recompute_window_return(raw)

            # B10 回归：删除/置空 sha256 不得绕过防篡改校验
            for bad_sha in (None, '', '   '):
                p2 = dict(payload)
                if bad_sha is None:
                    p2.pop('sha256', None)
                else:
                    p2['sha256'] = bad_sha
                raw.write_text(json.dumps(p2), encoding='utf-8')
                with self.assertRaisesRegex(BinanceError, 'digest'):
                    recompute_window_return(raw)

    def test_nonpositive_nan_close_and_bool_window_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(BinanceError):
                FixtureAdapter(tmp, rows_for(BOUNDARY)).window_return('BTCUSDT', window=True)
            for bad_px in ('0', '-5', 'NaN', 'Infinity'):
                rows = rows_for(BOUNDARY)
                rows[0][4] = bad_px
                with self.assertRaises(BinanceError):
                    FixtureAdapter(tmp, rows).window_return('BTCUSDT', window=7)
                rows2 = rows_for(BOUNDARY)
                rows2[-1][4] = bad_px
                with self.assertRaises(BinanceError):
                    FixtureAdapter(tmp, rows2).window_return('BTCUSDT', window=7)
