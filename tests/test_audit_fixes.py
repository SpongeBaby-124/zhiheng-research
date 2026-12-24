"""全仓库诊断问题的回归测试（全部离线、确定性）。

覆盖：引擎协议（空目标清仓校验、缺数据不丢目标/订单、不静默修补模型输出、工单 key 复用）、
broker（清仓残渣、按比例缩放）、匿名化泄漏、worker 读到被更正事实、部分成交余量、
R5 D 组「决策账户 === 执行账户」与清仓日、评估脚本的手续费/退市/HAC/并列秩、CLI 时钟单调等。
"""
import asyncio
from contextlib import contextmanager
import importlib
import json
import math
import random
import statistics as st
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'scripts'

from zhiheng.broker import compute_orders
from zhiheng.cli import cmd_advance
from zhiheng.contracts import Decision, Fact, Target, Ticket
from zhiheng.engine import ResearchEngine
from zhiheng.interventions import anonymize
from zhiheng.ledger import Ledger
from zhiheng.planner import PolicyPlanner
from zhiheng.providers import PydanticPlanner
from zhiheng.simworld import run_world
from zhiheng.worlddata import WorldData

DAY_S = 86400
START = 20000   # 模拟起始日（真实日期量级，避免负时间戳在 Windows 上报错）


@contextmanager
def _scripts_on_path():
    """临时将 scripts/ 加入 sys.path，退出即恢复，避免全局污染测试进程。"""
    s = str(SCRIPTS)
    added = s not in sys.path
    if added:
        sys.path.insert(0, s)
    try:
        yield
    finally:
        if added and s in sys.path:
            sys.path.remove(s)


def _import_script(name: str):
    with _scripts_on_path():
        return importlib.import_module(name)


def fact(subject, value, *, t=0, src='primary'):
    return Fact(f'{subject}:{value}:{t}:{src}', subject, 'x', str(value), src, 'fixture:' + subject, t)


async def noop(ticket, report):
    return None


class EngineProtocolTests(unittest.IsolatedAsyncioTestCase):
    def make(self, planner, account=None):
        log = Ledger()
        self.addCleanup(log.close)
        engine = ResearchEngine(log, planner, {'market': noop})
        engine.open(universe=['X', 'Y'], metric='x', sources=['primary'])
        if account is not None:
            log.add('ACCOUNT', account)
        return engine, log

    async def test_publish_keeps_target_and_orders_when_a_symbol_is_missing(self):
        async def planner(ctx):
            return Decision('publish', '建仓', target=[Target('X', 0.3)], why_better='x 更强')
        e, l = self.make(planner, dict(cash=100.0, positions={}, prices={'X': 10.0}, equity=100.0,
                                       as_of=0, open_orders=[]))
        e.ingest(fact('X', 5))   # Y 缺失 → 排名 selected 为空，但决策不能被静默丢弃
        await e.run()
        plans = [x['data'] for x in l.events() if x['kind'] == 'PLAN']
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]['target'], [dict(symbol='X', weight=0.3)])
        self.assertTrue(plans[0]['orders']['orders'])

    async def test_liquidation_with_positions_requires_reason_and_live_evidence(self):
        acct = dict(cash=0.0, positions={'X': 3.0}, prices={'X': 10.0}, equity=30.0, as_of=0, open_orders=[])

        async def no_reason(ctx):
            return Decision('publish', '清仓', target=[])
        e, _ = self.make(no_reason, acct)
        e.ingest(fact('X', 5))
        with self.assertRaisesRegex(ValueError, 'why_better'):
            await e.run()

        async def forged(ctx):
            return Decision('publish', '清仓', target=[], why_better='风险上升', evidence=['not-a-live-fact'])
        e, _ = self.make(forged, acct)
        e.ingest(fact('X', 5))
        with self.assertRaisesRegex(ValueError, 'evidence'):
            await e.run()

        async def ok(ctx):
            return Decision('publish', '清仓', target=[], why_better='风险上升')
        e, l = self.make(ok, acct)
        e.ingest(fact('X', 5))
        await e.run()
        plan = [x['data'] for x in l.events() if x['kind'] == 'PLAN'][-1]
        self.assertEqual(plan['target'], [])
        self.assertEqual([o['side'] for o in plan['orders']['orders']], ['sell'])

    async def test_clearing_when_already_in_cash_needs_no_reason(self):
        async def planner(ctx):
            return Decision('publish', '保持空仓', target=[])
        e, l = self.make(planner, dict(cash=100.0, positions={}, prices={'X': 10.0}, equity=100.0,
                                       as_of=0, open_orders=[]))
        e.ingest(fact('X', 5))
        await e.run()
        self.assertTrue(any(x['kind'] == 'PLAN' for x in l.events()))

    async def test_pydantic_planner_does_not_silently_patch_output(self):
        bad = Decision('publish', 'x', target=[Target('ZZZ', 0.5)], evidence=['bad'], why_better='w')

        class FakeSDK:
            async def run(self, payload):
                return SimpleNamespace(output=bad)
        out = await PydanticPlanner(agent=FakeSDK())({'evidence': [], 'mandate': {'universe': ['X']}})
        self.assertIs(out, bad)   # 非法内容原样交给引擎拒收，而不是被悄悄过滤

    async def test_policy_planner_reissues_ticket_with_new_key_after_terminal_state(self):
        planner = PolicyPlanner()
        gaps = {'ranking': {'gaps': {'AAA': 'missing'}}, 'as_of': 100}
        d = await planner(dict(gaps, jobs=[]))
        self.assertEqual([t.key for t in d.add], ['mkt-AAA'])
        old = {'key': 'mkt-AAA', 'skill': 'market', 'subject': 'AAA', 'state': 'blocked'}
        d = await planner(dict(gaps, jobs=[old]))
        self.assertEqual([t.key for t in d.add], ['mkt-AAA-t100'])
        both = [old, {'key': 'mkt-AAA-t100', 'skill': 'market', 'subject': 'AAA', 'state': 'blocked'}]
        d = await planner(dict(gaps, jobs=both))
        self.assertFalse(d.add)   # 同一 tick 不重复派单，避免死循环
        running = [dict(old, state='running')]
        d = await planner(dict(gaps, jobs=running))
        self.assertEqual(d.action, 'wait')


class BrokerTests(unittest.TestCase):
    def test_dust_position_can_be_liquidated(self):
        res = compute_orders([], dict(cash=0.0, positions={'AAA': 0.5}, prices={'AAA': 10.0}, equity=5.0))
        self.assertEqual([(o['symbol'], o['side'], o['qty']) for o in res['orders']], [('AAA', 'sell', 0.5)])

    def test_underfunded_buys_are_scaled_not_alphabetical(self):
        res = compute_orders([dict(symbol='AAA', weight=0.5), dict(symbol='ZZZ', weight=0.5)],
                             dict(cash=100.0, positions={}, prices={'AAA': 1.0, 'ZZZ': 1.0}, equity=200.0))
        qty = {o['symbol']: o['qty'] for o in res['orders']}
        self.assertEqual(set(qty), {'AAA', 'ZZZ'})
        self.assertLess(abs(qty['AAA'] - qty['ZZZ']), 1e-3)
        self.assertGreaterEqual(res['cash_after'], -1e-6)


class WorldDataTests(unittest.TestCase):
    def test_zero_macro_value_is_not_skipped(self):
        w = WorldData({}, [], macro={'sp500': {'100': 0.0, '99': 5000.0}}, qvol={})
        out = w.facts(100, 101 * 24)
        macro = [f for f in out if f['metric'] == 'macro_sp500']
        self.assertEqual([f['value'] for f in macro], ['0.0'])

    def test_anonymize_hides_names_links_and_subs(self):
        closes = {'BTCUSDT': {1: '1'}, 'ETHUSDT': {1: '2'}, 'SOLUSDT': {1: '3'}}
        news = [dict(title='bitcoin rallies as ETHEREUM and ethereum climb', link='https://x.com/bitcoin-news')]
        reddit = [dict(title='Solana to the moon', sub='Bitcoin', link='https://reddit.com/r/bitcoin/abc')]
        _, rows, red, _, _ = anonymize(closes, news, list(closes), reddit)
        text = json.dumps([rows, red]).lower()
        for name in ('bitcoin', 'ethereum', 'solana'):
            self.assertNotIn(name, text)
        self.assertTrue(rows[0]['link'].startswith('news://'))
        self.assertTrue(red[0]['link'].startswith('reddit://'))


def make_closes(symbols, days=range(START - 15, START + 10), px=100.0):
    return {s: {d: str(px + (d if s != 'FLATUSDT' else 0)) for d in days} for s in symbols}


class SimWorldTests(unittest.TestCase):
    def _run(self, closes, planner, *, scenario=None, days=3, **kw):
        return asyncio.run(run_world(closes, START, days, scenario=scenario, planner=planner, **kw))

    def test_btc_benchmark_not_leaked_when_aliased(self):
        seen = []

        async def planner(ctx):
            seen.append(ctx['memory']['bench'])
            return Decision('wait', '观望')
        closes = make_closes(['BTCUSDT', 'ETHUSDT'])
        self._run(closes, planner, scenario={}, days=2)
        self.assertIn('btc_pct', seen[-1])
        seen.clear()
        self._run(make_closes(['BTCUSDT', 'ETHUSDT']), planner, scenario={'alias': True}, days=2)
        self.assertTrue(seen)
        self.assertTrue(all('btc_pct' not in b for b in seen))

    def test_partial_fill_remainder_is_carried_over_and_conserves_value(self):
        calls = []

        async def planner(ctx):
            calls.append((ctx['as_of'], ctx['account']['open_orders'], dict(ctx['account'])))
            if len(calls) == 1:
                return Decision('publish', '建仓', target=[Target('AAAUSDT', 0.5)], why_better='建仓')
            return Decision('wait', '观望')
        closes = {'AAAUSDT': {d: '100' for d in range(START - 15, START + 10)}}
        out = self._run(closes, planner, days=3, fill_ratio=0.5, init_cash=1000.0)
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(calls[1][1], '未成交余量应顺延为挂单，而不是被丢弃')
        # 校验资金守恒：恒定价格下现金 + 持仓市值 + 累计手续费 === 初始资金
        last_acct = calls[-1][2]
        total_fees = sum(f['fee'] for f in out['fills'])
        pos_val = sum(q * 100.0 for q in last_acct['positions'].values())
        self.assertAlmostEqual(last_acct['cash'] + pos_val + total_fees, 1000.0, places=2)
        self.assertAlmostEqual(last_acct['equity'], last_acct['cash'] + pos_val, places=4)

    def test_worker_cannot_read_replaced_facts(self):
        results = {}

        def worker_factory(tools):
            by_name = {t.__name__: t for t in tools}

            class FakeAgent:
                async def run(self, msg):
                    results['old'] = json.loads(by_name['get_fact'](results['old_id']))
                    results['new'] = json.loads(by_name['get_fact'](results['new_id']))
                    return SimpleNamespace(output=SimpleNamespace(model_dump=lambda: dict(
                        answer='ok', confidence='中', findings=[], evidence=[], caveats='')))
            return FakeAgent()

        def date_of(d):
            return datetime.fromtimestamp(d * DAY_S, timezone.utc).strftime('%Y-%m-%d')
        # 连续三天各产生一条 ret7d，后一条都会 replaces 前一条；第三天时第一天那条已作废
        results['old_id'] = f'ret7d:AAAUSDT:{date_of(START + 1)}'
        results['new_id'] = f'ret7d:AAAUSDT:{date_of(START + 3)}'

        async def planner(ctx):
            if ctx['as_of'] == (START + 3) * 24 and not ctx['jobs']:
                return Decision('work', '核实', add=[Ticket('t1', 'disclosure', 'AAAUSDT', 'q', 'a')])
            return Decision('wait', '观望')
        with tempfile.TemporaryDirectory() as tmp:
            self._run(make_closes(['AAAUSDT']), planner, days=3, worker=worker_factory, log_dir=tmp)
            # 确认 old_id 确实曾入账，避免因 ID 拼错导致误过测试
            events = [json.loads(line) for line in (Path(tmp) / 'ledger.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
            fact_ids = {ev['data']['id'] for ev in events if ev['kind'] == 'FACT'}
            self.assertIn(results['old_id'], fact_ids)
            self.assertIn(results['new_id'], fact_ids)
        self.assertIn('error', results['old'])
        self.assertEqual(results['new']['id'], results['new_id'])


class RunTrumanTests(unittest.TestCase):
    def test_review_every_uses_defined_start_day(self):
        src = (ROOT / 'scripts' / 'run_truman.py').read_text(encoding='utf-8')
        self.assertIn('start_day = start + a.days_start', src)
        self.assertLess(src.index('start_day = start + a.days_start'), src.index('(day - start_day)'))
        compile(src, 'run_truman.py', 'exec')


class CliTests(unittest.TestCase):
    def test_advance_rejects_backwards_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'm.db'
            log = Ledger(db)
            ResearchEngine(log, None, {'market': noop}).open(universe=['X'], metric='x', sources=['primary'], tick=10)
            log.close()
            with self.assertRaises(SystemExit):
                cmd_advance(SimpleNamespace(db=str(db), tick=5))
            cmd_advance(SimpleNamespace(db=str(db), tick=20))
            log = Ledger(db)
            try:
                self.assertEqual(log.view()['tick'], 20)
            finally:
                log.close()


class EvaluationScriptTests(unittest.TestCase):
    def test_switch_cost_is_single_sided_for_cash(self):
        score_bench = _import_script('score_bench')
        compare_v1_v2 = _import_script('compare_v1_v2')
        for mod in (score_bench, compare_v1_v2):
            fee = mod.FEE
            self.assertEqual(mod.switch_cost(None, 'A'), fee)
            self.assertEqual(mod.switch_cost('A', None), fee)
            self.assertEqual(mod.switch_cost('A', 'B'), 2 * fee)
            self.assertEqual(mod.switch_cost('A', 'A'), 0.0)

    def test_run_strategy_charges_cash_transitions_once(self):
        score_bench = _import_script('score_bench')
        labels = [dict(id=f'2025-01-0{i}', fwd7={'A': 10.0, 'B': 0.0}) for i in (1, 2, 3)]
        picks = iter(['A', 'CASH', 'B'])
        rows = score_bench.run_strategy(labels, lambda lb: next(picks))
        fee = score_bench.FEE
        self.assertAlmostEqual(rows[0]['ret'], 0.10 - fee)
        self.assertAlmostEqual(rows[1]['ret'], -fee)
        self.assertAlmostEqual(rows[2]['ret'], 0.0 - fee)

    def test_survivorship_sim_has_no_free_rebalance_and_charges_delisting(self):
        sf = _import_script('evaluate_survivorship_free')
        dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(10)]

        def series(closes, start=0):
            ds = [(dates[start + i]).isoformat() for i in range(len(closes))]
            return dict(dates=ds, idx={d: i for i, d in enumerate(ds)}, close=closes, qvol=[0] * len(closes))
        # A 第一天 +100%、第二天 -50%；B 持平。静态权重每天再平衡会赚到 12.5%，真实漂移应回到原点
        data = {'A': series([100, 200, 100, 100, 100]), 'B': series([100] * 5)}
        rets, _, _ = sf.sim(dates, data, [(dates[0], dates[2], {'A': 0.5, 'B': 0.5})])
        nav = 1.0
        for r in rets:
            nav *= 1 + r
        self.assertAlmostEqual(nav, 1 - sf.FEE, places=9)
        # 持有期内退市：按 delist_loss 折价，而不是无损变现
        data = {'DEAD': series([100, 100, 100])}
        rets, _, events = sf.sim(dates, data, [(dates[0], dates[6], {'DEAD': 1.0})], delist_loss=0.5)
        nav = 1.0
        for r in rets:
            nav *= 1 + r
        self.assertAlmostEqual(nav, (1 - sf.FEE) * 0.5, places=9)
        self.assertTrue(events)

    def test_hac_t_is_smaller_than_naive_on_overlapping_windows(self):
        er = _import_script('evaluate_real_data')
        rnd = random.Random(1)
        noise = [rnd.gauss(0, 1) for _ in range(400)]
        xs = [0.15 + sum(noise[i:i + 7]) / 7 for i in range(390)]   # 7 日重叠窗口，自相关很强
        naive = st.mean(xs) / (st.stdev(xs) / math.sqrt(len(xs)))
        hac = er.tstat_hac(xs, 6)
        self.assertIsNotNone(hac)
        self.assertLess(abs(hac), abs(naive))
        self.assertAlmostEqual(er._stats([0.01, 0.02, -0.01])['sharpe'],
                               round(st.mean([0.01, 0.02, -0.01]) / st.stdev([0.01, 0.02, -0.01]) * math.sqrt(365), 2))

    def test_ic_scan_spearman_handles_ties_like_reference(self):
        er = _import_script('evaluate_real_data')
        ic_scan_all = _import_script('ic_scan_all')
        x, y = [1, 1, 2, 3, 3], [1, 2, 3, 4, 5]
        self.assertAlmostEqual(ic_scan_all.spearman(x, y), er._spearman(x, y))


def write_jsonl(path, rows):
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')


def build_run_dir(tmp, init_cash=1000.0):
    """4 天合成 A 组运行：第 100 天建仓，第 102 天 A 组清仓。"""
    prices = {100: (10.0, 20.0), 101: (11.0, 22.0), 102: (11.0, 22.0), 103: (11.0, 22.0)}
    ev, seq = [], [0]

    def add(kind, data):
        seq[0] += 1
        ev.append(dict(seq=seq[0], kind=kind, data=data))
    add('OPEN', dict(cfg=dict(universe=['AAA', 'BBB']), tick=100 * 24))
    contexts = {}
    for d, (pa, pb) in prices.items():
        acct = dict(cash=1000.0, positions={}, prices={'AAA': pa, 'BBB': pb}, equity=1000.0,
                    as_of=(d + 1) * 24, open_orders=[])
        add('ACCOUNT', acct)
        for sym, val in (('AAA', '0.10'), ('BBB', '0.05')):
            add('FACT', dict(id=f'ret7d:{sym}:{d}', subject=sym, metric='ret7d_closed', value=val,
                             available=(d + 1) * 24, expires=(d + 1) * 24 + 72, replaces=None))
        contexts[d] = dict(as_of=(d + 1) * 24, evidence=[], previous='AAA_SECRET_PREVIOUS', account=acct,
                           memory=dict(day=d, date=str(d), equity=1000.0, bench=dict(ew_pct=1.0, your_pct=9.9,
                                                                                   excess_vs_ew_pct=8.9, btc_pct=5.0),
                                       positions={'AAA': 0.9}, cash_pct=10.0, peak_equity=1000.0, drawdown_pct=0.0,
                                       history=[], news_archive=[], note='n',
                                       decisions_recent=[dict(day=d - 1, why_better='A_SECRET_REASON')],
                                       fills_recent=[dict(day=d - 1, symbol='AAA', side='buy', qty=99, price=1)]))
    dec_rows = [
        dict(day=100, action='publish', target=[dict(symbol='AAA', weight=0.5), dict(symbol='BBB', weight=0.5)]),
        dict(day=101, action='wait', target=None),
        dict(day=102, action='publish', target=[]),
        dict(day=103, action='wait', target=None),
    ]
    for r in dec_rows:
        if r['action'] == 'publish':
            add('ROUND', dict(base=0, context=contexts[r['day']], decision=dict(action='publish', target=r['target'])))
    write_jsonl(tmp / 'ledger.jsonl', ev)
    write_jsonl(tmp / 'decisions.jsonl', dec_rows)
    (tmp / 'summary.json').write_text(json.dumps(dict(init_cash=init_cash)), encoding='utf-8')
    return tmp


class R5Tests(unittest.TestCase):
    def test_d_group_uses_its_own_account_and_clears_with_a(self):
        r5 = _import_script('r5_experiment')
        payloads = []

        class FakeAgent:
            async def run(self, payload):
                payloads.append(json.loads(payload))
                tg = [Target('AAA', 0.6), Target('BBB', 0.4)]
                return SimpleNamespace(output=Decision('publish', 'r', target=tg, why_better='w', rejudge_if=''))
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = build_run_dir(Path(tmp))
            with mock.patch('zhiheng.llm.make_agent', return_value=FakeAgent()):
                rows = asyncio.run(r5.run_d(run_dir, model='m', base_url='u'))
            # 只有第 100 天调了一次模型；第 102 天 A 清仓，D 同步清仓而不是被跳过
            self.assertEqual(len(payloads), 1)
            ctx = payloads[0]
            raw = json.dumps(ctx)
            self.assertNotIn('A_SECRET_REASON', raw)
            self.assertNotIn('AAA_SECRET_PREVIOUS', raw)
            self.assertNotIn('btc_pct', raw)
            self.assertEqual(ctx['account']['cash'], 1000.0)
            self.assertEqual(ctx['account']['positions'], {})
            self.assertEqual(ctx['memory']['decisions_recent'], [])
            self.assertEqual(ctx['memory']['fills_recent'], [])
            cleared = [r for r in rows if r['day'] == 102][0]
            self.assertTrue(cleared['valid'] and cleared['cleared'])
            self.assertEqual(cleared['target'], [])

            rep, res, _ = r5.build_report(run_dir, run_dir / 'd_decisions.jsonl')
            self.assertTrue(rep['d_replay_check']['ok'], rep['d_replay_check'])
            for g in ('A', 'B', 'C', 'D'):
                last = res[g]['daily'][-1]
                self.assertEqual(last['positions'], {}, f'{g} 组清仓后不应再有持仓')
            self.assertTrue(any(f['side'] == 'sell' for f in res['D']['fills']))


class AblationTests(unittest.TestCase):
    def test_uses_init_cash_and_cross_symbol_ret7d(self):
        ab = _import_script('ablation_report')
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = build_run_dir(Path(tmp), init_cash=500.0)
            rep = ab.build_report(run_dir)
            self.assertEqual(set(rep), {'run', 'weight_ability', 'selection_ability', 'portfolios'})
            self.assertTrue(400 < rep['portfolios']['ai']['final'] < 650)
        facts = [dict(id='a', subject='AAA', value='0.1', available=24, expires=100, replaces=None),
                 dict(id='b', subject='BBB', value='0.2', available=48, expires=None, replaces=None),
                 dict(id='c', subject='AAA', value='0.3', available=48, expires=None, replaces='a')]
        self.assertEqual(ab.live_ret7d(facts, 48), {'AAA': 0.3, 'BBB': 0.2})
        self.assertEqual(ab.live_ret7d(facts, 120), {'BBB': 0.2, 'AAA': 0.3})
        expired = [dict(id='a', subject='AAA', value='0.1', available=24, expires=60, replaces=None)]
        self.assertEqual(ab.live_ret7d(expired, 60), {})


class LedgerCacheAndCleanupTests(unittest.TestCase):
    def test_incremental_cache_matches_full_replay_and_is_isolated(self):
        log = Ledger()
        self.addCleanup(log.close)
        log.add('OPEN', dict(cfg=dict(universe=['X', 'Y'], metric='x', sources=['p'], skills=['market']), tick=10))
        log.add('FACT', dict(id='f1', subject='X', metric='x', value='1', source='p', ref='r', available=10))
        log.add('TICKET', dict(key='k', skill='market', subject='X', question='q', acceptance='a', requires=[]))
        log.add('STATE', dict(key='k', state='done'))
        log.add('PLAN', dict(status='model_optimal', selected='X', ranked=[dict(subject='X', value='1')]))
        log.add('ACCOUNT', dict(cash=100.0, positions={'X': 2.0}, prices={'X': 1.0}, equity=102.0, as_of=10))
        log.add('UNIVERSE', dict(universe=['X', 'Y', 'Z']))
        log.add('CLOCK', dict(tick=20))
        log.add('ROUND', dict(base=1, context={}, decision=dict(action='wait', reason='ok', review_at=30)))

        max_seq = log.events()[-1]['seq']
        cached = log.view()
        replayed = log.view(until=max_seq)
        self.assertEqual(cached, replayed)

        # 修改返回视图（含嵌套 dict/list）均不应污染内部缓存（B11 深拷贝隔离回归）
        cached['tick'] = 99999
        cached['cfg']['universe'].append('BAD')
        cached['jobs']['k']['state'] = 'hacked'
        cached['account']['positions']['X'] = 9999.0
        cached['plans'][0]['ranked'].append(dict(subject='HACK', value='999'))
        fresh = log.view()
        self.assertEqual(fresh['tick'], 20)
        self.assertEqual(fresh['cfg']['universe'], ['X', 'Y', 'Z'])
        self.assertEqual(fresh['jobs']['k']['state'], 'done')
        self.assertEqual(fresh['account']['positions']['X'], 2.0)
        self.assertEqual(len(fresh['plans'][0]['ranked']), 1)

        # 事务回滚应失效缓存
        with self.assertRaises(RuntimeError):
            with log.transaction():
                log.add('CLOCK', dict(tick=999))
                _ = log.view()
                raise RuntimeError('rollback')
        self.assertEqual(log.view()['tick'], 20)

        # close() 幂等校验
        log.close()
        log.close()

    def test_rejected_decisions_separated_from_valid_count(self):
        calls = {'n': 0}

        async def planner(ctx):
            calls['n'] += 1
            if calls['n'] == 1:
                return Decision('publish', 'bad', target=[Target('INVALID_SYM', 0.5)], why_better='x')
            return Decision('wait', 'ok')
        out = asyncio.run(run_world(make_closes(['AAAUSDT']), START, 2, planner=planner))
        self.assertEqual(out['summary']['rejected_decisions'], 1)
        self.assertEqual(out['summary']['decisions'], 1)

    def test_private_hardcodes_and_top_level_lock_removed(self):
        for rel in ('scripts/r5_experiment.py', 'scripts/evaluate_real_data.py', 'zhiheng/llm.py'):
            txt = (ROOT / rel).read_text(encoding='utf-8')
            self.assertNotIn('antdigital', txt)
            self.assertNotIn('ops/zhiheng', txt)
            self.assertNotIn('TencentDB-Agent-Memory', txt)
        gnews = (ROOT / 'scripts' / 'fetch_gnews.py').read_text(encoding='utf-8')
        self.assertIn('out.open("a", encoding="utf-8")', gnews)
        rbl = (ROOT / 'scripts' / 'run_bench_llm.py').read_text(encoding='utf-8')
        self.assertNotIn('PARAMS_LOCK = asyncio.Lock()', rbl)


if __name__ == '__main__':
    unittest.main()
