"""R5-Fix 测试：D 组上下文隔离、跨组状态污染、20566/20568 专项回归。

不需要模型、不联网。
- TestDContextIsolation: 纯合成数据的单元测试（始终运行）
- TestR5FixRegression: 读 runs/r5_fix/ 的回归产物与原始快照（缺数据时 skip）
"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import r5_fix as fix  # noqa: E402

W2_OLD_SNAPS = ROOT / 'runs' / 'r5_d_export_20261222' / 'W2_D_context_snapshots.jsonl'
NEW_BASE = ROOT / 'runs' / 'r5_fix'


def _fact(sid, subject, metric, value, *, available=100, expires=200):
    return dict(id=sid, subject=subject, metric=metric, value=str(value), source='world',
                ref='sim://x', available=available, expires=expires, replaces=None)


def _base_ctx():
    """一份'被 A 组状态污染的' ROUND.context（合成，数值都带 A 的标记）。"""
    return {
        'protocol': 1, 'revision': 777, 'as_of': 492264,
        'mandate': dict(universe=['AAUSDT', 'BBUSDT'], metric='ret7d_closed',
                        sources=['sim-market', 'world'], window_days=7, interval='1d',
                        skills=['coverage', 'disclosure', 'market']),
        'world': dict(day=20566, date='2026-04-23', facts=9, fng=['55', 'Greed'], news_today=3),
        'evidence': [
            _fact('ret7d_closed:AAUSDT:2026-04-23', 'AAUSDT', 'ret7d_closed', '0.05'),
            _fact('ret7d_closed:BBUSDT:2026-04-23', 'BBUSDT', 'ret7d_closed', '0.05'),
            _fact('ret1d_pct:AAUSDT:2026-04-23', 'AAUSDT', 'ret1d_pct', '1.2'),
            _fact('worker:ewxy_check:AAUSDT:493608', 'AAUSDT', 'worker_report',
                  '{"answer":"A 自己让 worker 查过的结论"}'),
        ],
        'evidence_count': 4, 'evidence_digest': 'old-digest', 'omitted': 0,
        'ranking': dict(status='model_optimal', selected='BBUSDT', ties=['AAUSDT', 'BBUSDT'],
                        gaps={}, ranked=[dict(subject='AAUSDT', value='0.05', evidence=[]),
                                         dict(subject='BBUSDT', value='0.05', evidence=[])]),
        'jobs': [{'key': 'ewxy_momentum_liquidity_check', 'skill': 'disclosure', 'state': 'done'}],
        'archived_jobs': 0,
        'previous': 'BBUSDT',
        'account': dict(cash=33527.04, positions={'AAUSDT': 0.123}, prices={'AAUSDT': 100.0},
                        equity=101831.06, open_orders=[], as_of=492264),
        'memory': dict(day=20566, date='2026-04-23', equity=101831.06,
                       positions={'AAUSDT': 0.2203}, cash_pct=32.9, peak_equity=101831.06,
                       drawdown_pct=-4.3, history=[{'day': 20565, 'equity': 101882.35}],
                       decisions_recent=[{'day': 20565, 'action': 'publish'}],
                       fills_recent=[{'day': 20566, 'symbol': 'AAUSDT', 'side': 'sell',
                                      'qty': 10807.810177, 'price': 0.3288}],
                       bench={'ew_pct': 1.0, 'your_pct': 1.83},
                       news_archive=[], note='n'),
    }


def _d_account():
    return dict(cash=35276.56, positions={'AAUSDT': 10.0, 'BBUSDT': 3.0},
                prices={'AAUSDT': 100.0, 'BBUSDT': 50.0}, equity=107351.84,
                open_orders=[], as_of=492264)


def _d_memory():
    return dict(day=20566, date='2026-04-23', equity=107351.84,
                positions={'AAUSDT': 0.2004, 'BBUSDT': 0.1003}, cash_pct=32.9,
                peak_equity=109000.0, drawdown_pct=-1.45,
                history=[{'day': 20565, 'equity': 107441.4}],
                decisions_recent=[{'day': 20565, 'action': 'publish'}],
                fills_recent=[{'day': 20566, 'symbol': 'BBUSDT', 'side': 'buy',
                               'qty': 1.094157, 'price': 2330.26}],
                bench={'ew_pct': 1.0, 'your_pct': 7.0}, news_archive=[], note='n')


class TestDContextIsolation(unittest.TestCase):
    """合成数据：修复后的 D 上下文不能带 A 的任何账户/私有字段。"""

    def test_neutralize_strips_a_private_fields(self):
        ctx, st = fix.neutralize_context(_base_ctx())
        self.assertEqual(st['worker_report_removed'], 1)
        self.assertEqual(st['jobs_removed'], 1)
        self.assertTrue(st['had_previous'])
        self.assertEqual(ctx['jobs'], [])
        self.assertEqual(ctx['archived_jobs'], 0)
        self.assertIsNone(ctx['previous'])
        self.assertIsNone(ctx['account'])
        self.assertIsNone(ctx['memory'])
        self.assertIsNone(ctx['revision'])
        self.assertEqual(ctx['evidence_count'], 3)
        self.assertEqual(ctx['omitted'], 1)
        self.assertTrue(all(f['metric'] != 'worker_report' for f in ctx['evidence']))
        self.assertNotEqual(ctx['evidence_digest'], 'old-digest')  # 按过滤后的 evidence 重算

    def test_ranking_ignores_a_prior(self):
        # 原 ranking.selected 是 A 的 prior（BBUSDT）；中立复算应不看 prior，并列取字典序最小
        ctx, _ = fix.neutralize_context(_base_ctx())
        self.assertEqual(ctx['ranking']['selected'], 'AAUSDT')
        self.assertEqual(ctx['ranking']['ties'], ['AAUSDT', 'BBUSDT'])

    def test_d_context_uses_only_d_account_memory(self):
        ctx, _ = fix.neutralize_context(_base_ctx())
        d = fix.build_d_context(neutral_ctx=ctx, account=_d_account(),
                                memory=_d_memory(), revision=1)
        self.assertEqual(d['account'], _d_account())
        self.assertEqual(d['memory'], _d_memory())
        blob = json.dumps(d, ensure_ascii=False)
        # A 的账户数字、A 的私有结论都不能出现在最终上下文里
        for leaked in ('101831.06', '0.2203', '33527.04', '10807.810177',
                       'A 自己让 worker 查过的结论', 'ewxy_momentum_liquidity_check'):
            self.assertNotIn(leaked, blob)
        self.assertIn('107351.84', blob)
        self.assertIn('0.2004', blob)

    def test_a_state_mutation_does_not_affect_d_context(self):
        """跨组状态污染：把 A 的 account/memory 换成另一套，D 的上下文应逐字节不变。"""
        base1 = _base_ctx()
        base2 = _base_ctx()
        base2['account'] = dict(cash=1.0, positions={'XX': 9.0}, prices={}, equity=2.0,
                                open_orders=[], as_of=1)
        base2['memory'] = dict(day=20566, positions={'XX': 0.99}, equity=2.0, cash_pct=9.9,
                               drawdown_pct=-99.0, history=[], decisions_recent=[],
                               fills_recent=[], bench={}, news_archive=[], note='poison')
        out = []
        for base in (base1, base2):
            nctx, _ = fix.neutralize_context(base)
            out.append(json.dumps(fix.build_d_context(neutral_ctx=nctx, account=_d_account(),
                                                      memory=_d_memory(), revision=1),
                                  ensure_ascii=False, sort_keys=True))
        self.assertEqual(out[0], out[1])


class TestR5FixRegression(unittest.TestCase):
    """读原始快照与 runs/r5_fix 回归产物（缺数据时 skip）。"""

    @classmethod
    def setUpClass(cls):
        if not (NEW_BASE / 'regression_summary.json').exists() or not W2_OLD_SNAPS.exists():
            raise unittest.SkipTest('runs/r5_fix or old snapshots not found')
        cls.summary = json.loads((NEW_BASE / 'regression_summary.json').read_text())
        cls.old_w2 = {json.loads(l)['day']: json.loads(l)['context']
                      for l in open(W2_OLD_SNAPS)}
        cls.new_w2 = {json.loads(l)['day']: json.loads(l)['context']
                      for l in open(NEW_BASE / 'w2' / 'D_context_snapshots.jsonl')}

    def test_full_regression_counts(self):
        if 'W1' not in self.summary:
            self.skipTest('W1 not run')
        md = sum(self.summary[t]['market_days'] for t in ('W1', 'W2'))
        dd = sum(self.summary[t]['decision_days'] for t in ('W1', 'W2'))
        self.assertEqual((md, dd), (120, 105))
        for t in ('W1', 'W2'):
            s = self.summary[t]
            self.assertTrue(s['all_ok'], t)
            self.assertEqual(s['decision_day_account_consistent'], s['decision_days'], t)
            self.assertTrue(s['fills_match_old'], t)
            self.assertTrue(s['daily_matches_old'], t)
            self.assertEqual(s['fees_new'], s['fees_old'], t)
            self.assertEqual(s['final_equity_new'], s['final_equity_old'], t)

    def test_no_private_or_a_state_in_any_new_context(self):
        for t in ('w1', 'w2'):
            with open(NEW_BASE / t / 'D_context_snapshots.jsonl') as fh:
                lines = fh.readlines()
            for line in lines:
                c = json.loads(line)['context']
                self.assertEqual(c['jobs'], [])
                self.assertEqual(c['archived_jobs'], 0)
                self.assertIsNone(c['previous'])
                self.assertFalse(any(f.get('metric') == 'worker_report' for f in c['evidence']))
                self.assertEqual(c['evidence_count'], len(c['evidence']))

    def test_20566_regression(self):
        old, new = self.old_w2[20566], self.new_w2[20566]
        # A（旧，模型实际看到） vs D（新，自己的账户）
        self.assertAlmostEqual(old['memory']['positions']['4ERFUSDT'], 0.2203, places=4)
        self.assertAlmostEqual(old['memory']['positions']['PCF5USDT'], 0.0451, places=4)
        self.assertAlmostEqual(new['memory']['positions']['4ERFUSDT'], 0.2004, places=4)
        self.assertAlmostEqual(new['memory']['positions']['PCF5USDT'], 0.1003, places=4)
        self.assertAlmostEqual(new['memory']['equity'], 107351.84, places=2)
        self.assertNotAlmostEqual(new['memory']['equity'], old['memory']['equity'], places=2)
        self.assertAlmostEqual(new['account']['equity'], new['memory']['equity'], places=2)

    def test_20568_regression(self):
        old, new = self.old_w2[20568], self.new_w2[20568]
        self.assertAlmostEqual(old['memory']['positions']['K94CUSDT'], 0.0450, places=4)
        self.assertAlmostEqual(new['memory']['positions']['K94CUSDT'], 0.1200, places=4)
        self.assertAlmostEqual(new['memory']['equity'], 106730.82, places=2)
        self.assertGreater(new['memory']['positions']['K94CUSDT'],
                           2 * old['memory']['positions']['K94CUSDT'])


if __name__ == '__main__':
    unittest.main()
