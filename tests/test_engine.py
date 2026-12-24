import asyncio
import itertools
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from zhiheng.context import compare, live_facts, packet
from zhiheng.contracts import Decision, Fact, Ticket, Target, encode
from zhiheng.demo import demo
from zhiheng.engine import ResearchEngine
from zhiheng.executor import ExecutionRole, ReaderChoice
from zhiheng.ledger import Ledger
from zhiheng.providers import PydanticPlanner


def obs(n,v,*,t=0,expires=None,fix=None,metric='x',src='primary'):
    return Fact(f'{n}:{v}:{t}:{src}',n,metric,str(v),src,'fixture:source-'+n,t,expires,fix)


async def publish(ctx): return Decision('publish','checked fixture')
async def noop(j,report): return None


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def make(self, planner=publish, readers=None, **kw):
        l=Ledger(); self.addCleanup(l.close)
        e=ResearchEngine(l,planner,readers if readers is not None else {'market':noop},**kw)
        e.open(universe=['X','Y'],metric='x',sources=['primary','other']); return e,l

    async def test_round_without_review_at_does_not_crash_view(self):
        # lenient DIAGNOSTIC 的 ROUND 只有 action/reason/rejected，没有 review_at
        l=Ledger(); self.addCleanup(l.close)
        l.add('ROUND', dict(base=0, context={}, decision=dict(action='?', reason='', rejected='invalid')))
        self.assertIsNone(l.view()['review_at'])

    async def test_parallel_midrun_cancel_and_late_receipt(self):
        l=Ledger(); self.addCleanup(l.close)
        out=await asyncio.wait_for(demo(l),2)
        self.assertEqual(out['jobs'],{'A':'done','B':'done','C':'cancelled'})
        self.assertEqual((out['published'],out['late_accepted'],out['plan']['selected']),(1,False,'Y'))
        events=l.events(); self.assertTrue(any(x['kind']=='LATE' for x in events))
        def pos(key,state): return next(x['seq'] for x in events if x['kind']=='STATE' and x['data']['key']==key and x['data']['state']==state)
        self.assertLess(pos('C','cancelling'),pos('A','done')); self.assertLess(pos('C','cancelling'),pos('B','done'))
        self.assertNotIn('late',l.view()['facts'])

    async def test_receipt_order_independent(self):
        fs=[obs('X',6),obs('Y',8),obs('Y',8,src='other')]; outcomes=[]
        for order in itertools.permutations(fs):
            e,l=self.make()
            for f in order: e.ingest(f)
            await e.run(); outcomes.append(compare(l.view()))
        self.assertTrue(all(s==outcomes[0] for s in outcomes)); self.assertEqual(outcomes[0]['selected'],'Y')

    async def test_stale_planner_cannot_commit(self):
        begin=asyncio.Event(); release=asyncio.Event()
        async def slow(c): begin.set(); await release.wait(); return Decision('publish','stale')
        e,l=self.make(slow); task=asyncio.create_task(e.decide()); await begin.wait(); e.ingest(obs('X',1)); release.set()
        self.assertFalse(await task); self.assertEqual(l.view()['plans'],[])
        self.assertEqual(l.events()[-1]['kind'],'STALE'); e.planner=publish; await e.run()
        self.assertEqual(l.view()['plans'][0]['snapshot'],2)

    async def test_burst_coalescing_and_repeat(self):
        e,l=self.make(); e.ingest(obs('X',3)); e.ingest(obs('Y',4)); await e.run()
        self.assertFalse(e.ingest(obs('X',3))); await e.run()
        self.assertEqual(sum(a['kind']=='ROUND' for a in l.events()),1)

    async def test_correction_expiry_future_and_replay(self):
        e,l=self.make(); x,y=obs('X',6),obs('Y',4); e.ingest(x);e.ingest(y); r=l.view()['rev']
        self.assertEqual(compare(l.view())['selected'],'X'); e.ingest(obs('Y',8,t=2,fix=y.id,expires=4))
        self.assertEqual(compare(l.view())['selected'],'X'); self.assertTrue(e.advance(2));self.assertEqual(compare(l.view())['selected'],'Y')
        self.assertTrue(e.advance(4));self.assertEqual(compare(l.view())['status'],'undetermined');self.assertEqual(compare(l.view(r))['selected'],'X')
        self.assertFalse(e.advance(5));self.assertEqual(l.view()['tick'],5)

    async def test_new_challenger_and_old_universe(self):
        e,l=self.make(); e.ingest(obs('X',6));e.ingest(obs('Y',8));await e.run(); old=l.view()['rev']
        self.assertTrue(e.admit(['Z'])); self.assertEqual(compare(l.view())['status'],'undetermined')
        e.ingest(obs('Z',9));await e.run();self.assertEqual(compare(l.view())['selected'],'Z')
        self.assertEqual(compare(l.view(old))['selected'],'Y');self.assertFalse(e.admit(['Z']))

    async def test_positive_dependency_and_single_planner(self):
        calls=[]
        async def p(c):
            calls.append(c['revision']); await asyncio.sleep(0)
            if not c['jobs']: return Decision('work','after evidence',[Ticket('dep','market','Y','q','a',['proof'])])
            return Decision('wait','await completion')
        e,l=self.make(p); await asyncio.gather(e.decide(),e.decide()); self.assertEqual(len(calls),1)
        await e.run();self.assertEqual(l.view()['jobs']['dep']['state'],'queued')
        e.ingest(replace(obs('X',1),id='proof'));await e.run();self.assertEqual(l.view()['jobs']['dep']['state'],'done')

    async def test_conflict_forbidden_and_invalid(self):
        e,l=self.make(); f=obs('X',3); e.ingest(f);e.ingest(obs('X',4,src='other')); self.assertEqual(compare(l.view())['gaps']['X'],'conflict')
        for bad in [obs('Z',1),obs('Y',1,src='denied'),obs('Y','NaN'),obs('Y',4,fix=f.id),replace(f,value='9')]:
            with self.assertRaises(ValueError): e.ingest(bad)

    async def test_batch_failure_atomic(self):
        good=Ticket('ok','market','X','question','source'); bad=replace(good,key='bad',subject='Z')
        async def planner(c): return Decision('work','invalid batch',[good,bad])
        e,l=self.make(planner)
        with self.assertRaises(ValueError): await e.run()
        self.assertFalse(l.view()['jobs'])

    async def test_blocked_dependency_and_cancel_before_claim(self):
        async def planner(c):
            if not c['jobs']: return Decision('work','requires dated input',[Ticket('later','market','X','q','a',['new-id'])])
            return Decision('work','obsolete',cancel=['later'])
        e,l=self.make(planner);await e.run();self.assertEqual(l.view()['jobs']['later']['state'],'queued')
        e.ingest(obs('Y',9));await e.run();self.assertEqual(l.view()['jobs']['later']['state'],'cancelled')

    async def test_review_time_and_budget(self):
        calls=[]
        async def p(c): calls.append(c['as_of']); return Decision('wait','until due',review_at=10 if c['as_of']<10 else None)
        e,l=self.make(p);await e.run();self.assertFalse(e.advance(8));await e.run();self.assertEqual(calls,[0]);self.assertTrue(e.advance(10));await e.run();self.assertEqual(calls,[0,10])
        e.ingest(obs('X',1));
        with self.assertRaisesRegex(RuntimeError,'budget'):await e.run(rounds=0)

    async def test_skill_failures_and_fanout_limit(self):
        count=peak=0
        async def reader(j,report):
            nonlocal count,peak
            count+=1;peak=max(peak,count);await asyncio.sleep(0);count-=1
            if j['key']=='J1': raise ValueError('fixture unavailable')
        async def p(c):
            if not c['jobs']:return Decision('work','independent inputs',[Ticket('J'+str(i),'market','X','q','a') for i in range(4)])
            return Decision('wait','no action')
        e,l=self.make(p,{'market':reader},slots=2);await e.run();self.assertEqual(peak,2);self.assertEqual(l.view()['jobs']['J1']['state'],'blocked')

    async def test_context_limit_preserves_originals(self):
        e,l=self.make()
        for i in range(20): e.ingest(obs('X',str(i)+'z'*120,metric='note'+str(i)))
        p=packet(l.view(),1500);self.assertGreater(p['omitted'],0);self.assertLessEqual(len(encode(p).encode()),1500)
        self.assertEqual(len(live_facts(l.view())),20);self.assertEqual(p['evidence_digest'],packet(l.view(),6000)['evidence_digest'])
        with self.assertRaises(ValueError):packet(l.view(),50)

    async def test_disk_restart_and_writer_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'state.db';l=Ledger(path)
            try:
                with self.assertRaises(RuntimeError):Ledger(path)
                e=ResearchEngine(l,publish,{'market':noop});e.open(universe=['X'],metric='x',sources=['primary']);e.ingest(obs('X',3));await e.run()
                l.add('TICKET',{'key':'interrupted','skill':'market','subject':'X','question':'q','acceptance':'a','requires':[]});l.add('STATE',{'key':'interrupted','state':'running'})
            finally:l.close()
            l=Ledger(path)
            try:
                e=ResearchEngine(l,publish,{'market':noop});e.recover();self.assertEqual(l.view()['jobs']['interrupted']['state'],'blocked');self.assertEqual(l.view()['plans'][0]['selected'],'X')
            finally:l.close()

    async def test_role_boundaries_and_json_transport(self):
        seen=[]
        async def first(j,report): seen.append(j['subject'])
        async def wrong(c):return ReaderChoice('unknown')
        async def right(c):self.assertNotIn('facts',c);return ReaderChoice('verified')
        j={'skill':'market','subject':'X'};catalog={'market':{'verified':first,'other':noop}}
        with self.assertRaises(ValueError):await ExecutionRole(catalog,wrong)(j,None)
        await ExecutionRole(catalog,right)(j,None);self.assertEqual(seen,['X'])
        class FakeSDK:
            async def run(self,payload):return SimpleNamespace(output=Decision('wait',json.loads(payload)['goal']))
        self.assertEqual((await PydanticPlanner(agent=FakeSDK())({'goal':'fresh context'})).reason,'fresh context')


class WaitSemanticsTests(unittest.IsolatedAsyncioTestCase):
    """'不交易' 的真实语义：wait = 保持实际持仓、不产生任何新订单（价格漂移后也一样）。
    publish 重发旧权重不是不动：价格变化后再平衡会产生买卖。"""

    async def test_wait_after_price_move_creates_no_new_orders(self):
        l = Ledger(); self.addCleanup(l.close)
        n = {'k': 0}

        async def planner(ctx):
            n['k'] += 1
            if n['k'] == 1:
                return Decision('publish', '建仓', target=[Target('X', 0.3)], why_better='x 排名第一')
            return Decision('wait', '维持实际持仓不动')

        e = ResearchEngine(l, planner, {'market': noop})
        e.open(universe=['X', 'Y'], metric='x', sources=['primary', 'other', 'third'])
        l.add('ACCOUNT', dict(cash=100.0, positions={'X': 0.0}, prices={'X': 10.0},
                             equity=100.0, as_of=0, open_orders=[]))
        e.ingest(obs('X', 5)); e.ingest(obs('Y', 1))
        await e.run()
        p1 = [x['data'] for x in l.events() if x['kind'] == 'PLAN']
        self.assertEqual(len(p1), 1)
        self.assertTrue(p1[0]['orders']['orders'], '首次 publish 应产生订单')
        n_orders_before = len(p1[0]['orders']['orders'])

        # 价格翻倍（持仓数量不变），只更新账户快照；模型说 wait
        l.add('ACCOUNT', dict(cash=70.0, positions={'X': 3.0}, prices={'X': 20.0},
                             equity=130.0, as_of=24, open_orders=[]))
        e.ingest(obs('X', 5, src='other')); e.ingest(obs('Y', 1, src='other'))
        await e.run()
        p2 = [x['data'] for x in l.events() if x['kind'] == 'PLAN']
        self.assertEqual(len(p2), 1, 'wait 不应产生新 PLAN / 新订单')
        self.assertEqual(len(p2[0]['orders']['orders']), n_orders_before)
        self.assertEqual(sum(a['kind'] == 'ROUND' and a['data']['decision']['action'] == 'wait'
                             for a in l.events()), 1)

        # 对照：publish 重发同一权重，价格漂移后会生成再平衡订单（所以它不能表示"不动"）
        async def planner2(ctx):
            return Decision('publish', '重发旧权重', target=[Target('X', 0.3)], why_better='同权重')

        e.planner = planner2
        e.ingest(obs('X', 5, src='third')); e.ingest(obs('Y', 1, src='third'))
        await e.run()
        plans = [x['data'] for x in l.events() if x['kind'] == 'PLAN']
        self.assertEqual(len(plans), 2)
        self.assertTrue(plans[-1]['orders']['orders'], '重发旧权重在价格漂移后仍应产生再平衡订单')


class EngineAuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def make(self, planner=publish, readers=None, **kw):
        l = Ledger()
        self.addCleanup(l.close)
        e = ResearchEngine(l, planner, readers if readers is not None else {'market': noop}, **kw)
        e.open(universe=['X', 'Y'], metric='x', sources=['primary', 'other'])
        return e, l

    async def test_b06_rejected_round_preserves_existing_review_at(self):
        l = Ledger()
        self.addCleanup(l.close)
        l.add('ROUND', dict(base=0, context={}, decision=dict(action='wait', reason='ok', review_at=48)))
        self.assertEqual(l.view()['review_at'], 48)
        l.add('ROUND', dict(base=1, context={}, decision=dict(action='publish', reason='bad', rejected='bad target')))
        self.assertEqual(l.view()['review_at'], 48)

    async def test_b14_decimal_normalization_order_independent(self):
        fs = [obs('X', 6), obs('Y', 8), obs('Y', '8.00', src='other')]
        outcomes = []
        for order in itertools.permutations(fs):
            e, l = self.make()
            for f in order:
                e.ingest(f)
            await e.run()
            outcomes.append(compare(l.view()))
        self.assertTrue(all(s == outcomes[0] for s in outcomes))
        self.assertEqual(outcomes[0]['selected'], 'Y')

    async def test_b04_account_change_marks_planner_stale(self):
        begin, release = asyncio.Event(), asyncio.Event()

        async def slow_acct(c):
            begin.set()
            await release.wait()
            return Decision('publish', 'stale_acct', target=[Target('X', 0.5)], why_better='x')

        e, l = self.make(slow_acct)
        l.add('ACCOUNT', dict(cash=100.0, positions={}, prices={'X': 10.0}, equity=100.0, as_of=0, open_orders=[]))
        e.ingest(obs('X', 5))
        t = asyncio.create_task(e.decide())
        await begin.wait()
        l.add('ACCOUNT', dict(cash=50.0, positions={'X': 5.0}, prices={'X': 10.0}, equity=100.0, as_of=1, open_orders=[]))
        release.set()
        self.assertFalse(await t)
        self.assertEqual(l.events()[-1]['kind'], 'STALE')

    async def test_b03_market_subject_forbids_primary_metric_and_universe(self):
        l = Ledger()
        self.addCleanup(l.close)
        e = ResearchEngine(l, publish, {'market': noop})
        with self.assertRaises(ValueError):
            e.open(universe=['X', 'MARKET'], metric='x', sources=['primary'])
        e.open(universe=['X', 'Y'], metric='x', sources=['primary'])
        with self.assertRaises(ValueError):
            e.admit(['MARKET'])
        with self.assertRaises(ValueError):
            e.ingest(obs('MARKET', 999, metric='x'))
        self.assertTrue(e.ingest(obs('MARKET', 50, metric='breadth_7d_pct')))

    async def test_b12_same_source_fork_replace_and_lenient_bad_types(self):
        e, _ = self.make()
        f0 = obs('X', 1)
        e.ingest(f0)
        e.ingest(obs('X', 2, t=1, fix=f0.id))
        with self.assertRaises(ValueError):
            e.ingest(obs('X', 3, t=2, fix=f0.id))

        async def bad_types(ctx):
            return Decision('publish', 'bad', evidence='not-a-list', target=[Target('X', 0.5)], why_better='x')  # type: ignore[arg-type]

        e2, l2 = self.make(bad_types, lenient=True)
        e2.ingest(obs('X', 1))
        await e2.run(rounds=4)
        self.assertTrue(any('rejected' in ev['data']['decision'] for ev in l2.events() if ev['kind'] == 'ROUND'))

    async def test_b05_packet_prioritizes_core_and_skips_oversized_item(self):
        e, l = self.make()
        e.ingest(obs('X', '0.12', metric='x', t=0))
        e.ingest(obs('Y', '0.05', metric='x', t=0))
        e.ingest(Fact('news-huge', 'MARKET', 'news', 'H' * 900, 'primary', 'r', 2))
        e.ingest(Fact('news-small', 'MARKET', 'news', 'short headline', 'primary', 'r', 1))
        e.advance(2)
        p = packet(l.view(), 1450)
        ids = {f['id'] for f in p['evidence']}
        self.assertTrue({'X:0.12:0:primary', 'Y:0.05:0:primary', 'news-small'} <= ids)
        self.assertNotIn('news-huge', ids)
        self.assertEqual(p['omitted'], 1)
        self.assertLessEqual(len(encode(p).encode()), 1450)
