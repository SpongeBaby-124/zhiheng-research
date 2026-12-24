"""Executable acceptance samples S1-S5 from docs/development-and-validation.md section 7.

Names A/B/C/D and values are synthetic test fixtures, not market history.
"""
import unittest

from zhiheng.context import compare
from zhiheng.contracts import Decision, Fact
from zhiheng.engine import ResearchEngine
from zhiheng.ledger import Ledger


async def publish(ctx):
    return Decision('publish', 'checked fixture')


async def noop(ticket, report):
    return None


def fact(subject, value, *, available=0, replaces=None, expires=None, source='fixture', fid=None):
    return Fact(id=fid or f'{subject}={value}@{available}', subject=subject, metric='x',
                value=str(value), source=source, ref='fixture:' + subject,
                available=available, expires=expires, replaces=replaces)


class AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def make(self, universe=('A', 'B', 'C')):
        log = Ledger()
        self.addCleanup(log.close)
        engine = ResearchEngine(log, publish, {'market': noop, 'coverage': noop, 'disclosure': noop})
        engine.open(universe=list(universe), metric='x', sources=['fixture', 'other'])
        return engine, log

    async def test_s1_known_values_rank_and_backup(self):
        e, l = self.make()
        for f in (fact('A', 6), fact('B', 4), fact('C', 3)):
            e.ingest(f)
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual((plan['status'], plan['selected'], plan['ties']), ('model_optimal', 'A', ['A']))
        self.assertEqual([r['subject'] for r in plan['ranked']], ['A', 'B', 'C'])
        self.assertEqual(plan['ranked'][1]['subject'], 'B')  # strongest backup
        self.assertEqual(plan['gaps'], {})

    async def test_s2_correction_rerank_replay_and_idempotence(self):
        e, l = self.make()
        for f in (fact('A', 6), fact('B', 4), fact('C', 3)):
            e.ingest(f)
        await e.run()
        old_rev = l.view()['rev']
        self.assertEqual(compare(l.view())['selected'], 'A')

        self.assertTrue(e.ingest(fact('B', 8, available=2, replaces='B=4@0')))
        e.advance(2)
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual((plan['status'], plan['selected']), ('model_optimal', 'B'))
        self.assertEqual(plan['ranked'][1]['subject'], 'A')
        # replay of the pre-correction snapshot still selects A
        self.assertEqual(compare(l.view(old_rev))['selected'], 'A')

        plans_before = len(l.view()['plans'])
        self.assertFalse(e.ingest(fact('B', 8, available=2, replaces='B=4@0')))  # duplicate delivery
        await e.run()
        self.assertEqual(len(l.view()['plans']), plans_before)  # no extra plan revision

    async def test_s3_expiry_is_not_zero_and_blocks_model_optimal(self):
        e, l = self.make()
        e.ingest(fact('A', 6))
        e.ingest(fact('B', 4, expires=4))
        e.ingest(fact('C', 3))
        self.assertTrue(e.advance(4))
        state = compare(l.view())
        self.assertEqual(state['status'], 'undetermined')
        self.assertIsNone(state['selected'])
        self.assertEqual(state['gaps'], {'B': 'missing'})
        self.assertEqual([r['subject'] for r in state['ranked']], ['A', 'C'])
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual((plan['status'], plan['selected']), ('undetermined', None))
        # history is preserved: B=4 is still in the ledger
        self.assertIn('B=4@0', l.view()['facts'])

    async def test_s4_new_evidence_can_flip_ranking(self):
        # 先确立 A=6 领先 B=4，随后新证据把 B 抬升至 9，真正触发排名翻转
        e, l = self.make()
        for f in (fact('A', 6), fact('B', 4), fact('C', 3)):
            e.ingest(f)
        await e.run()
        self.assertEqual(l.view()['plans'][-1]['selected'], 'A')

        e.ingest(fact('B', 9, available=1, replaces='B=4@0'))
        e.advance(1)
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual((plan['status'], plan['selected']), ('model_optimal', 'B'))
        self.assertEqual([(r['subject'], r['value']) for r in plan['ranked']],
                         [('B', '9'), ('A', '6'), ('C', '3')])

    async def test_s5_new_challenger_and_old_snapshot_coverage(self):
        e, l = self.make()
        for f in (fact('A', 6), fact('B', 4), fact('C', 3)):
            e.ingest(f)
        await e.run()
        old_rev = l.view()['rev']
        old_plan = l.view()['plans'][-1]
        self.assertEqual(old_plan['status'], 'model_optimal')
        self.assertEqual(len(old_plan['ranked']), 3)

        self.assertTrue(e.admit(['D']))
        self.assertEqual(compare(l.view())['status'], 'undetermined')  # D is a gap, not excluded
        e.ingest(fact('D', 9))
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual((plan['status'], plan['selected']), ('model_optimal', 'D'))
        self.assertEqual(len(plan['ranked']), 4)
        # the old snapshot still covers 3/3 and selects A
        old = compare(l.view(old_rev))
        self.assertEqual((old['status'], old['selected'], len(old['ranked'])), ('model_optimal', 'A', 3))

    async def test_counterexample_conflict_and_stable_ties(self):
        e, l = self.make(universe=('A', 'B'))
        e.ingest(fact('A', 6, source='fixture', fid='A-1'))
        e.ingest(fact('A', 7, source='other', fid='A-2'))
        e.ingest(fact('B', 6))
        state = compare(l.view())
        self.assertEqual(state['gaps'], {'A': 'conflict'})
        self.assertEqual(state['status'], 'undetermined')
        self.assertIsNone(state['selected'])

    async def test_counterexample_ties_keep_current_plan(self):
        # 先令字母序靠后的 B 胜出，再令字母序靠前的 A 追平 B，真实验证并列时保留旧计划 B 而非切换回 A
        e, l = self.make(universe=('A', 'B'))
        e.ingest(fact('A', 4))
        e.ingest(fact('B', 6))
        await e.run()
        self.assertEqual(l.view()['plans'][-1]['selected'], 'B')

        e.ingest(fact('A', '6.00', available=1, replaces='A=4@0'))
        e.advance(1)
        await e.run()
        plan = l.view()['plans'][-1]
        self.assertEqual(plan['ties'], ['A', 'B'])
        self.assertEqual(plan['selected'], 'B')
        self.assertEqual(plan['status'], 'model_optimal')
