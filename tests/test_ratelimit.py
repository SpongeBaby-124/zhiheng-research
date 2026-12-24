"""Backoff + cross-process slot tests for zhiheng.ratelimit (no network)."""
import asyncio
import tempfile
import unittest

from zhiheng.ratelimit import BackoffTransport, httpx


class FakeInner(httpx.AsyncBaseTransport):
    def __init__(self, statuses, delay=0.01, track=None, headers=None):
        self.statuses = list(statuses)
        self.delay = delay
        self.track = track
        self.headers = list(headers) if headers is not None else []
        self.calls = 0

    async def handle_async_request(self, request):
        self.calls += 1
        if self.track is not None:
            self.track['cur'] += 1
            self.track['max'] = max(self.track['max'], self.track['cur'])
        try:
            await asyncio.sleep(self.delay)
        finally:
            if self.track is not None:
                self.track['cur'] -= 1
        status = self.statuses.pop(0) if self.statuses else 200
        hdrs = self.headers.pop(0) if self.headers else {}
        return httpx.Response(status, json={'ok': status == 200}, headers=hdrs, request=request)


def run(coro):
    return asyncio.run(coro)


class BackoffTransportTests(unittest.TestCase):
    def test_retries_429_then_succeeds(self):
        async def go():
            delays = []

            async def fake_sleep(d):
                delays.append(round(d, 2))

            with tempfile.TemporaryDirectory() as lock_dir:
                inner = FakeInner([429, 429, 200])
                tr = BackoffTransport(inner, max_concurrent=2, max_retries=3, base_delay=1.0,
                                      sleep=fake_sleep, lock_dir=lock_dir)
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
            with tempfile.TemporaryDirectory() as lock_dir:
                inner = FakeInner([429, 429, 429, 429])
                tr = BackoffTransport(inner, max_concurrent=2, max_retries=2, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, inner.calls

        status, calls = run(go())
        self.assertEqual(status, 429)
        self.assertEqual(calls, 3)  # 1 try + 2 retries

    def test_other_errors_pass_through(self):
        async def go():
            with tempfile.TemporaryDirectory() as lock_dir:
                inner = FakeInner([400])
                tr = BackoffTransport(inner, max_concurrent=2, max_retries=3, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, inner.calls

        self.assertEqual(run(go()), (400, 1))

    def test_concurrency_cap_shared_by_requests(self):
        async def go():
            with tempfile.TemporaryDirectory() as lock_dir:
                track = {'cur': 0, 'max': 0}
                inner = FakeInner([200] * 10, delay=0.05, track=track)
                tr = BackoffTransport(inner, max_concurrent=2, max_retries=1, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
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

            with tempfile.TemporaryDirectory() as lock_dir:
                tr = BackoffTransport(FlakyInner(), max_concurrent=1, max_retries=3, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, calls['n'], tr.retries

        self.assertEqual(run(go()), (200, 3, 2))

    def test_raises_transport_error_after_max_retries(self):
        async def go():
            class DeadInner(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    raise httpx.ConnectError('tls reset')

            with tempfile.TemporaryDirectory() as lock_dir:
                tr = BackoffTransport(DeadInner(), max_concurrent=1, max_retries=2, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    await c.get('https://x.test/v1/chat/completions')

        with self.assertRaises(httpx.ConnectError):
            run(go())

    def test_retries_empty_finish_reason_then_succeeds(self):
        async def go():
            calls = {'n': 0}

            class EmptyFinishInner(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    calls['n'] += 1
                    fr = '' if calls['n'] == 1 else 'stop'
                    return httpx.Response(
                        200,
                        json={'id': 'cmpl-1', 'choices': [{'index': 0, 'finish_reason': fr, 'message': {'role': 'assistant', 'content': 'ok'}}]},
                        request=request,
                    )

            with tempfile.TemporaryDirectory() as lock_dir:
                tr = BackoffTransport(EmptyFinishInner(), max_concurrent=1, max_retries=3, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, r.json()['choices'][0]['finish_reason'], calls['n'], tr.retries

        self.assertEqual(run(go()), (200, 'stop', 2, 1))

    def test_retries_aread_transport_error_inside_slot(self):
        """响应体流式读取阶段抛 TransportError 必须被拦截重试并释放槽位（B09 回归）。"""
        async def go():
            calls = {'n': 0}

            class BrokenStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    raise httpx.ReadError('mid-stream reset')
                    yield b''  # pragma: no cover

            class StreamFlakyInner(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    calls['n'] += 1
                    if calls['n'] == 1:
                        return httpx.Response(200, stream=BrokenStream(),
                                              headers={'content-type': 'application/json'},
                                              request=request)
                    return httpx.Response(
                        200,
                        json={'id': 'ok', 'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': 'ok'}}]},
                        request=request,
                    )

            with tempfile.TemporaryDirectory() as lock_dir:
                tr = BackoffTransport(StreamFlakyInner(), max_concurrent=1, max_retries=2, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, calls['n'], tr.retries

        self.assertEqual(run(go()), (200, 2, 1))

    def test_retries_503_and_respects_retry_after(self):
        async def go():
            delays = []

            async def fake_sleep(d):
                delays.append(d)

            with tempfile.TemporaryDirectory() as lock_dir:
                inner = FakeInner([503, 200], headers=[{'Retry-After': '2'}, {}])
                tr = BackoffTransport(inner, max_concurrent=1, max_retries=2, base_delay=0.1,
                                      sleep=fake_sleep, lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    r = await c.get('https://x.test/v1/chat/completions')
                return r.status_code, delays, inner.calls

        status, delays, calls = run(go())
        self.assertEqual((status, calls), (200, 2))
        self.assertEqual(len(delays), 1)
        self.assertGreaterEqual(delays[0], 2.0)

    def test_cancelled_request_releases_slot(self):
        async def go():
            started = asyncio.Event()

            class BlockingInner(httpx.AsyncBaseTransport):
                def __init__(self):
                    self.calls = 0

                async def handle_async_request(self, request):
                    self.calls += 1
                    if self.calls == 1:
                        started.set()
                        await asyncio.sleep(5)
                    return httpx.Response(200, json={'ok': True}, request=request)

            with tempfile.TemporaryDirectory() as lock_dir:
                tr = BackoffTransport(BlockingInner(), max_concurrent=1, max_retries=0, base_delay=0.01,
                                      sleep=lambda d: asyncio.sleep(0), lock_dir=lock_dir)
                async with httpx.AsyncClient(transport=tr) as c:
                    t1 = asyncio.create_task(c.get('https://x.test/v1/chat/completions'))
                    await started.wait()
                    t1.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await t1
                    r2 = await asyncio.wait_for(c.get('https://x.test/v1/chat/completions'), timeout=2)
                    return r2.status_code

        self.assertEqual(run(go()), 200)


if __name__ == '__main__':
    unittest.main()
