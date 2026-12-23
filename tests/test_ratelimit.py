"""Backoff + cross-process slot tests for zhiheng.ratelimit (no network)."""
import asyncio
import tempfile
import unittest

from zhiheng.ratelimit import BackoffTransport, httpx


class FakeInner(httpx.AsyncBaseTransport):
    def __init__(self, statuses, delay=0.01, track=None):
        self.statuses = list(statuses)
        self.delay = delay
        self.track = track
        self.calls = 0

    async def handle_async_request(self, request):
        self.calls += 1
        if self.track is not None:
            self.track['cur'] += 1
            self.track['max'] = max(self.track['max'], self.track['cur'])
        await asyncio.sleep(self.delay)
        if self.track is not None:
            self.track['cur'] -= 1
        status = self.statuses.pop(0) if self.statuses else 200
        return httpx.Response(status, json={'ok': status == 200}, request=request)


def run(coro):
    return asyncio.run(coro)


class BackoffTransportTests(unittest.TestCase):
    def test_retries_429_then_succeeds(self):
        async def go():
            delays = []

            async def fake_sleep(d):
                delays.append(round(d, 2))

            inner = FakeInner([429, 429, 200])
            tr = BackoffTransport(inner, max_concurrent=2, max_retries=3, base_delay=1.0,
                                  sleep=fake_sleep, lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                r = await c.get('https://x.test/v1/chat/completions')
            return r.status_code, inner.calls, delays, tr.retries

        status, calls, delays, retries = run(go())
        self.assertEqual(status, 200)
        self.assertEqual(calls, 3)
        self.assertEqual(retries, 2)
        self.assertEqual(len(delays), 2)
        self.assertLess(delays[0], delays[1])  # exponential-ish

    def test_gives_up_after_max_retries(self):
        async def go():
            inner = FakeInner([429, 429, 429, 429])
            tr = BackoffTransport(inner, max_concurrent=2, max_retries=2, base_delay=0.01,
                                  sleep=lambda d: asyncio.sleep(0), lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                r = await c.get('https://x.test/v1/chat/completions')
            return r.status_code, inner.calls

        status, calls = run(go())
        self.assertEqual(status, 429)
        self.assertEqual(calls, 3)  # 1 try + 2 retries

    def test_other_errors_pass_through(self):
        async def go():
            inner = FakeInner([400])
            tr = BackoffTransport(inner, max_concurrent=2, max_retries=3, base_delay=0.01,
                                  sleep=lambda d: asyncio.sleep(0), lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                r = await c.get('https://x.test/v1/chat/completions')
            return r.status_code, inner.calls

        self.assertEqual(run(go()), (400, 1))

    def test_concurrency_cap_shared_by_requests(self):
        async def go():
            track = {'cur': 0, 'max': 0}
            inner = FakeInner([200] * 10, delay=0.05, track=track)
            tr = BackoffTransport(inner, max_concurrent=2, max_retries=1, base_delay=0.01,
                                  sleep=lambda d: asyncio.sleep(0), lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                await asyncio.gather(*[c.get('https://x.test/v1/chat/completions') for _ in range(6)])
            return track['max']

        self.assertLessEqual(run(go()), 2)

    def test_retries_transport_error_then_succeeds(self):
        async def go():
            calls = {'n': 0}

            class FlakyInner(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    calls['n'] += 1
                    if calls['n'] <= 2:
                        raise httpx.ConnectError('tls reset')
                    return httpx.Response(200, json={'ok': True}, request=request)

            tr = BackoffTransport(FlakyInner(), max_concurrent=1, max_retries=3, base_delay=0.01,
                                  sleep=lambda d: asyncio.sleep(0), lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                r = await c.get('https://x.test/v1/chat/completions')
            return r.status_code, calls['n'], tr.retries

        self.assertEqual(run(go()), (200, 3, 2))

    def test_raises_transport_error_after_max_retries(self):
        async def go():
            class DeadInner(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    raise httpx.ConnectError('tls reset')

            tr = BackoffTransport(DeadInner(), max_concurrent=1, max_retries=2, base_delay=0.01,
                                  sleep=lambda d: asyncio.sleep(0), lock_dir=tempfile.mkdtemp())
            async with httpx.AsyncClient(transport=tr) as c:
                await c.get('https://x.test/v1/chat/completions')

        with self.assertRaises(httpx.ConnectError):
            run(go())


if __name__ == '__main__':
    unittest.main()
