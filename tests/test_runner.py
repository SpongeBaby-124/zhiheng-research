from decimal import Decimal
import json
from pathlib import Path
import tempfile
import time
import unittest

from zhiheng.binance import DAY_MS
from zhiheng.ledger import Ledger
from zhiheng.runner import _safe_raw_path, run_once, summary_text, validate_config, verify_ledger

CFG = dict(name='fixture', universe=['AAAUSDT', 'BBBUSDT', 'CCCUSDT'], metric='ret7d_closed',
           sources=['binance-spot-public'], window_days=7, interval='1d', review_hours=24,
           expires_hours=72, model='deepseek-v4.1-flash', context_fraction=0.25, slots=3, timeout=20, max_rounds=32,
           max_add=8)
T0 = 1797465600 + 36000  # 2026-12-17 10:00 UTC


class FakeAdapter:
    def __init__(self, values, fail=()):
        self.values, self.fail, self.calls = dict(values), set(fail), 0

    def window_return(self, symbol, *, interval='1d', window=7, now_ms=None):
        self.calls += 1
        if symbol in self.fail:
            raise RuntimeError('fixture unavailable')
        now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        boundary = (now_ms // DAY_MS) * DAY_MS
        value = Decimal(str(self.values[symbol]))
        return dict(symbol=symbol, interval=interval, window=window, end_time=boundary - 1,
                    available_ms=boundary, first_close='100', last_close=str(100 + value * 100),
                    value=value, raw_ref=f'klines/{symbol}-{boundary}.json')


class RunnerTests(unittest.TestCase):
    def test_daily_flow_replacement_idempotence_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db, raw = tmp / 'm.db', tmp / 'raw'
            now = [T0]
            adapter = FakeAdapter({'AAAUSDT': '0.10', 'BBBUSDT': '0.05', 'CCCUSDT': '0.01'})
            clock = lambda: now[0]
            r1 = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=clock)
            self.assertEqual(r1['errors'], [])
            self.assertEqual((r1['status'], r1['selected'], r1['covered']), ('model_optimal', 'AAAUSDT', 3))
            self.assertTrue(r1['new_plan'] and r1['changed'])
            self.assertEqual((r1['new_facts'], r1['universe']), (3, 3))

            # 第 1 天同日重跑必须完全幂等且无任何错误
            r2 = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=clock)
            self.assertEqual(r2['errors'], [])
            self.assertFalse(r2['new_plan'])
            self.assertFalse(r2['changed'])
            self.assertEqual(r2['new_facts'], 0)

            now[0] += DAY_MS // 1000
            adapter.values = {'AAAUSDT': '0.10', 'BBBUSDT': '0.20', 'CCCUSDT': '0.05'}
            r3 = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=clock)
            self.assertEqual(r3['errors'], [])
            self.assertEqual((r3['status'], r3['selected']), ('model_optimal', 'BBBUSDT'))
            self.assertTrue(r3['changed'] and r3['new_plan'])
            self.assertEqual(r3['previous']['selected'], 'AAAUSDT')
            self.assertEqual(r3['new_facts'], 3)
            self.assertIn('优选 AAAUSDT → BBBUSDT', summary_text(r3))

            # 第 2 天存在 replaces 链路后的同日重跑：绝不能自替换撞 ID 报错（B07 回归）
            r3_dup = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=clock)
            self.assertEqual(r3_dup['errors'], [])
            self.assertFalse(r3_dup['new_plan'])
            self.assertFalse(r3_dup['changed'])
            self.assertEqual(r3_dup['new_facts'], 0)

            log = Ledger(db)
            try:
                view = log.view()
                aaa = [f for f in view['facts'].values() if f['subject'] == 'AAAUSDT']
                self.assertEqual(len(aaa), 2)
                self.assertEqual(len([f for f in view['facts'].values()]), 6)
                listed = {f['subject'] for f in view['facts'].values() if not f['replaces']}
                self.assertEqual(listed, {'AAAUSDT', 'BBBUSDT', 'CCCUSDT'})
                plan = view['plans'][-1]
                self.assertEqual(plan['selected'], 'BBBUSDT')
            finally:
                log.close()

            now[0] += DAY_MS // 1000
            adapter.values = {'AAAUSDT': '0.12', 'BBBUSDT': '0.25', 'CCCUSDT': '0.07'}
            r_same = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=clock)
            self.assertEqual(r_same['errors'], [])
            self.assertEqual((r_same['status'], r_same['selected'], r_same['backup']),
                             ('model_optimal', 'BBBUSDT', 'AAAUSDT'))
            self.assertTrue(r_same['new_plan'])
            self.assertFalse(r_same['changed'])  # values moved, decision did not
            self.assertIn('较上轮 结论不变', summary_text(r_same))

            now[0] += 4 * DAY_MS // 1000
            dead = FakeAdapter({}, fail={'AAAUSDT', 'BBBUSDT', 'CCCUSDT'})
            r4 = run_once(config=CFG, db=db, raw_dir=raw, adapter=dead, clock=clock, fetch=False)
            self.assertEqual(r4['errors'], [])
            self.assertEqual((r4['status'], r4['selected'], r4['covered']), ('undetermined', None, 0))
            self.assertEqual(set(r4['gaps']), {'AAAUSDT', 'BBBUSDT', 'CCCUSDT'})
            self.assertTrue(r4['changed'])
            self.assertEqual(r4['jobs'].get('mkt-AAAUSDT'), 'blocked')

    def test_missing_symbol_is_a_gap_not_a_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db, raw = tmp / 'm.db', tmp / 'raw'
            now = [T0]
            adapter = FakeAdapter({'AAAUSDT': '0.10', 'BBBUSDT': '0.05', 'CCCUSDT': '0.01'}, fail={'CCCUSDT'})
            r = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=lambda: now[0])
            self.assertEqual((r['status'], r['selected'], r['covered']), ('undetermined', None, 2))
            self.assertEqual(r['gaps'], {'CCCUSDT': 'missing'})
            self.assertEqual(len(r['unavailable']), 1)
            self.assertEqual(r['jobs'].get('mkt-CCCUSDT'), 'blocked')
            self.assertTrue(r['plan']['ranked'])
            self.assertTrue(all(x['subject'] != 'CCCUSDT' for x in r['plan']['ranked']))

            now[0] += DAY_MS // 1000
            adapter.fail.clear()
            r2 = run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=lambda: now[0])
            self.assertEqual(r2['errors'], [])
            self.assertEqual((r2['status'], r2['selected'], r2['covered']), ('model_optimal', 'AAAUSDT', 3))
            self.assertEqual(r2['gaps'], {})

    def test_validate_config_rejects_bool_and_backwards_clock_fails(self):
        with self.assertRaises(ValueError):
            validate_config(dict(CFG, window_days=True))
        with self.assertRaises(ValueError):
            validate_config(dict(CFG, slots=False))
        with self.assertRaises(ValueError):
            validate_config(dict(CFG, context_fraction=True))

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db, raw = tmp / 'm.db', tmp / 'raw'
            now = [T0]
            adapter = FakeAdapter({'AAAUSDT': '0.10', 'BBBUSDT': '0.05', 'CCCUSDT': '0.01'})
            run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=lambda: now[0])
            now[0] -= 2 * DAY_MS // 1000  # 时钟倒流
            with self.assertRaises(ValueError):
                run_once(config=CFG, db=db, raw_dir=raw, adapter=adapter, clock=lambda: now[0])

    def test_verify_saved_facts_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            raw = tmp / 'raw'
            raw.mkdir()
            secret = tmp / 'secret.json'
            secret.write_text(json.dumps({'not': 'a kline'}), encoding='utf-8')
            db = tmp / 'm.db'
            log = Ledger(db)
            try:
                log.add('OPEN', dict(cfg=dict(universe=['AAAUSDT'], metric='ret7d_closed',
                                              sources=['binance-spot-public'], skills=['market']), tick=10))
                log.add('FACT', dict(id='f1', subject='AAAUSDT', metric='ret7d_closed', value='0.1',
                                     source='binance-spot-public', ref='klines/../../secret.json',
                                     available=10, expires=None, replaces=None))
            finally:
                log.close()
            res = verify_ledger(db, raw)
            self.assertEqual(res['checked'], 1)
            self.assertFalse(res['ok'])
            self.assertEqual(len(res['mismatches']), 1)
            with self.assertRaises(ValueError):
                _safe_raw_path(raw, '../secret.json')
            with self.assertRaises(ValueError):
                _safe_raw_path(raw, str(secret))
