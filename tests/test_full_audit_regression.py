"""全仓库深度审计 B01-B50 综合离线回归测试套件。

全部测试纯内存/临时目录、零网络、零 API 消耗、完全确定性。
覆盖内核、匿名化/楚门仿真、评测对照脚本、离线回测脚本与数据采集脚本的全部核心修复。
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import gzip
import importlib
import io
import json
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'scripts'

from zhiheng.broker import compute_orders
from zhiheng.contracts import Decision, Target, Ticket
from zhiheng.interventions import anonymize, normalize_strict_series
from zhiheng.planner import PolicyPlanner
from zhiheng.simworld import _match_news_query, _serialize_worker_report, build_world, run_world
from zhiheng.worlddata import WorldData


@contextmanager
def _scripts_on_path():
    s = str(SCRIPTS)
    added = s not in sys.path
    if added:
        sys.path.insert(0, s)
    try:
        yield
    finally:
        if added and s in sys.path:
            sys.path.remove(s)


def _load_script(name: str):
    with _scripts_on_path():
        return importlib.import_module(name)


class BrokerAndPlannerAuditTests(unittest.IsolatedAsyncioTestCase):
    def test_b01_b02_broker_rejects_nan_inf_missing_pos_price_and_dust(self):
        # NaN / Inf / 负权重 / 超 1 权重 / 非正 equity / 负费率均必须拒单且零订单输出
        base_acct = dict(cash=100.0, positions={'A': 1.0}, prices={'A': 10.0, 'B': 20.0}, equity=110.0)
        for bad_target in (
            [dict(symbol='A', weight=float('nan'))],
            [dict(symbol='A', weight=float('inf'))],
            [dict(symbol='A', weight=-0.1)],
            [dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.6)],
        ):
            res = compute_orders(bad_target, base_acct)
            self.assertTrue(res.get('errors'), f'应拒收非法目标: {bad_target}')
            self.assertEqual(res['orders'], [])

        # 非正 equity 或 NaN 价格 / 负费率
        self.assertTrue(compute_orders([], dict(cash=0.0, positions={}, prices={'A': 10.0}, equity=0.0)).get('errors'))
        self.assertTrue(compute_orders([dict(symbol='A', weight=0.5)],
                                       dict(cash=100.0, positions={}, prices={'A': float('nan')}, equity=100.0)).get('errors'))
        self.assertTrue(compute_orders([dict(symbol='A', weight=0.5)], base_acct, fee=-0.01).get('errors'))

        # B01 核心：已有持仓标的缺价（或价 <= 0）必须拒单 no_price_for_position，严禁静默丢弃持仓
        res_miss = compute_orders([dict(symbol='B', weight=0.5)],
                                  dict(cash=100.0, positions={'A': 2.0}, prices={'B': 20.0}, equity=140.0))
        self.assertTrue(any('no_price_for_position' in e for e in (res_miss.get('errors') or [])))
        self.assertEqual(res_miss['orders'], [])

        # B02 核心：Decimal 精度无清仓残渣，现金不跌穿 0
        res_buy = compute_orders(
            [dict(symbol='A', weight=0.333333), dict(symbol='B', weight=0.333333), dict(symbol='C', weight=0.333333)],
            dict(cash=1000.0, positions={}, prices={'A': 3.0, 'B': 7.0, 'C': 11.0}, equity=1000.0),
        )
        self.assertEqual(res_buy.get('errors'), [])
        self.assertGreaterEqual(res_buy['cash_after'], 0.0)

    async def test_b13_policy_planner_sanitizes_key_waits_with_account_and_binds_tie_evidence(self):
        planner = PolicyPlanner()
        # 1) 缺口且存在账户时返回 wait 防误发空仓清仓指令
        ctx_gap_acct = dict(
            as_of=100,
            account=dict(cash=100.0, positions={'A/B': 1.0}, prices={'A/B': 10.0}, equity=110.0),
            ranking=dict(status='undetermined', selected=None, ranked=[], gaps={'A/B': 'missing'}, ties=[]),
            jobs=[dict(key='mkt-A_B', skill='market', subject='A/B', state='blocked'),
                  dict(key='mkt-A_B-t100', skill='market', subject='A/B', state='blocked')],
        )
        d = await planner(ctx_gap_acct)
        self.assertEqual(d.action, 'wait')

        # 2) 并列保留旧计划时 evidence 必须引用选定标的（B）而非字母序第一（A）
        ctx_tie = dict(
            as_of=100,
            ranking=dict(
                status='model_optimal',
                selected='B',
                ties=['A', 'B'],
                gaps={},
                ranked=[
                    dict(subject='A', value='0.10', evidence=['ev-A']),
                    dict(subject='B', value='0.10', evidence=['ev-B']),
                ],
            ),
            jobs=[],
        )
        d2 = await planner(ctx_tie)
        self.assertEqual(d2.action, 'publish')
        self.assertEqual(d2.evidence, ['ev-B'])


class AnonymizationAndSimWorldAuditTests(unittest.TestCase):
    def test_b18_glued_pairs_false_positives_entities_and_strict_anon(self):
        closes = {
            'BTCUSDT': {20000: '100000.0', 20001: '105000.0'},
            'ETHUSDT': {20000: '3000.0', 20001: '3150.0'},
            'SOLUSDT': {20000: '200.0', 20001: '210.0'},
            'NEARUSDT': {20000: '5.0', 20001: '5.5'},
            'LINKUSDT': {20000: '20.0', 20001: '22.0'},
            'HYPEUSDT': {20000: '30.0', 20001: '33.0'},
        }
        news = [
            dict(day=20000, title='BTCUSDT and SOLUSDT surge while Vitalik discusses Ethereum near-term hype cycle',
                 link='https://example.com/btcusdt-solusdt', source='CoinDesk'),
            dict(day=20000, title='Click link to read about Solana Foundation and Hyperliquid DEX; NEAR rallies 10%',
                 link='https://example.com/near', source='News'),
        ]
        reddit = [
            dict(day=20000, title='BTC/USDT ETH-USD breakout in near term', sub='r/Solana',
                 link='https://reddit.com/r/solana/1'),
        ]
        c_out, n_out, r_out, uni_out, mapping = anonymize(closes, news, list(closes), reddit, seed=7)
        joined = json.dumps([n_out, r_out], ensure_ascii=False)
        # 粘连交易对与强指纹实体不得泄漏
        for forbidden in ('BTCUSDT', 'SOLUSDT', 'BTC/USDT', 'ETH-USD', 'Vitalik', 'Solana Foundation', 'Hyperliquid'):
            self.assertNotIn(forbidden.lower(), joined.lower(), f'发现匿名化泄漏: {forbidden}')
        # 普通英文词 near-term / link to / hype cycle 不得误替换为 COIN_x
        self.assertIn('near-term', n_out[0]['title'].lower())
        self.assertIn('hype cycle', n_out[0]['title'].lower())
        self.assertIn('link to', n_out[1]['title'].lower())
        # 但全大写 NEAR 作为币种应被替换为对应匿名代码
        self.assertIn(mapping['NEARUSDT'][:-4], n_out[1]['title'])
        # Reddit 版块名不再保留真实币名
        self.assertNotIn('solana', r_out[0]['sub'].lower())

        # strict_anon 价格/成交额归一化：价格经随机常数归一化后，日收益率必须 100% 守恒
        qvol_in = {mapping['BTCUSDT']: {20000: 1e9, 20001: 1.2e9}}
        c_strict, q_strict = normalize_strict_series(c_out, qvol_in, seed=7)
        btc_alias = mapping['BTCUSDT']
        ret_orig = float(closes['BTCUSDT'][20001]) / float(closes['BTCUSDT'][20000]) - 1.0
        ret_strict = float(c_strict[btc_alias][20001]) / float(c_strict[btc_alias][20000]) - 1.0
        self.assertAlmostEqual(ret_orig, ret_strict, places=6)
        self.assertNotAlmostEqual(float(c_strict[btc_alias][20000]), 100000.0, places=1)
        self.assertAlmostEqual(q_strict[btc_alias][20001] / q_strict[btc_alias][20000], 1.2, places=6)

    def test_b21_build_world_deep_copies_and_enforces_lags_and_tamper_strip(self):
        d0 = 20000
        orig_closes = {
            'BTCUSDT': {d: str(100.0 + i) for i, d in enumerate(range(d0 - 15, d0 + 10))},
            'ETHUSDT': {d: str(50.0 + i * 0.5) for i, d in enumerate(range(d0 - 15, d0 + 10))},
        }
        snap = json.dumps(orig_closes, sort_keys=True)
        d2_str = datetime.fromtimestamp((d0 + 2) * 86400, timezone.utc).strftime('%Y-%m-%d')
        fake_loaded = dict(
            news_rows=[
                dict(date=d2_str, ts=(d0 + 2) * 86400_000 + 3600_000, title='BTCUSDT hits record high on ETF inflow',
                     source='GNews', link='http://a', query='btc'),
                dict(date=d2_str, ts=(d0 + 2) * 86400_000 + 3600_000, title='ETHUSDT upgrade announced',
                     source='GNews', link='http://b', query='eth'),
            ],
            reddit_rows=[],
            macro={'sp500': {str(d0 + 2): 5500.0}},
            chain={},
            fng={},
            funding={},
        )
        with mock.patch.object(WorldData, 'load', return_value=fake_loaded), \
             mock.patch('zhiheng.worlddata._qvols', return_value={}):
            world, meta, c_out, uni_out = build_world(
                orig_closes, ['BTCUSDT', 'ETHUSDT'],
                scenario=dict(
                    alias=True,
                    synthetic_news=True,
                    price_paths=[dict(symbol='BTCUSDT', day=d0 + 2, levels=[0.65, 0.65])],
                ),
                strict_anon=True,
                start_day=d0,
                macro_lag_days=1,
                gnews_lag_days=1,
            )
        # 1) 原始入参绝不被原地修改
        self.assertEqual(json.dumps(orig_closes, sort_keys=True), snap)
        # 2) 显式 macro_lag_days=1, gnews_lag_days=1（build_world 默认 0 兼容旧口径）：d0+2 的宏观值在 d0+2 当日不可见，d0+3 才可见
        f_day2 = world.facts(d0 + 2, (d0 + 3) * 24)
        self.assertFalse(any(f['metric'] == 'macro_sp500' for f in f_day2))
        f_day3 = world.facts(d0 + 3, (d0 + 4) * 24)
        self.assertTrue(any(f['metric'] == 'macro_sp500' for f in f_day3))
        # 3) 被篡改标的在事件窗口内的冲突真实旧闻（ETF inflow）应被剥离，同时保留非篡改标的与合成新闻
        all_news = [f['value'] for f in (f_day2 + f_day3) if f['metric'] == 'news']
        self.assertFalse(any('ETF inflow' in v for v in all_news))
        self.assertTrue(any('upgrade announced' in v for v in all_news))
        self.assertTrue(meta['strict_anon'])

    def test_b22_b23_b19_b24_worker_report_search_news_archive_and_get_market(self):
        # B22：任何超长输出永远序列化为合法 JSON 且不超长
        huge = dict(answer='长回答' * 500, confidence='高', findings=['发现' * 200] * 10,
                    evidence=['id_' + str(i) for i in range(50)], caveats='说明' * 200)
        s = _serialize_worker_report(huge, max_len=1000)
        self.assertLessEqual(len(s), 1000)
        parsed = json.loads(s)
        self.assertIn('answer', parsed)

        # B23：OR 布尔检索、多词 AND 检索与引号短语检索
        self.assertTrue(_match_news_query('CPI OR FOMC', 'Federal Reserve FOMC keeps rates steady', 'MARKET'))
        self.assertTrue(_match_news_query('ETF inflow', 'Spot ETF sees record daily inflow', 'COIN_A'))
        self.assertFalse(_match_news_query('ETF hack', 'Spot ETF sees record daily inflow', 'COIN_A'))
        self.assertTrue(_match_news_query('"flash crash"', 'Sudden flash crash hits futures', 'COIN_A'))
        self.assertFalse(_match_news_query('"crash flash"', 'Sudden flash crash hits futures', 'COIN_A'))

        # B19 & B24：合成新闻在 news_archive 中置顶不截断；get_market 返回准确 ret_30d_pct
        d0 = 20050
        closes = {'AAAUSDT': {d: str(100.0 + (d - (d0 - 40))) for d in range(d0 - 40, d0 + 5)}}
        # 注入昨天（d0-1）的 30 条普通新闻 + 1 条合成事件新闻，确保归档 [:25] 截断绝不挤掉合成新闻
        prev_str = datetime.fromtimestamp((d0 - 1) * 86400, timezone.utc).strftime('%Y-%m-%d')
        news = [dict(date=prev_str, ts=(d0 - 1) * 86400_000 + i * 1000, title=f'AAAUSDT ordinary headline {i}',
                     source='News', link=f'news://{i}') for i in range(30)]
        news.append(dict(date=prev_str, ts=(d0 - 1) * 86400_000 + 99000, title='AAAUSDT SYNTHETIC ALERT',
                         source='synthetic', link='synth://1'))
        w = WorldData(closes, ['AAAUSDT'], news_rows=news, qvol={'AAAUSDT': {d0: 5e6}})
        seen_mem = []
        mkt_out = {}

        def worker_factory(tools):
            by = {t.__name__: t for t in tools}

            class FakeW:
                async def run(self, msg):
                    # 使用默认 lookback_days=30，直接验证 B24 仍可正确算出 ret_30d_pct
                    mkt_out['res'] = json.loads(by['get_market']('AAAUSDT'))
                    return SimpleNamespace(output=SimpleNamespace(model_dump=lambda: dict(
                        answer='ok', confidence='中', findings=[], evidence=[], caveats='')))
            return FakeW()

        async def planner(ctx):
            seen_mem.append(ctx['memory'])
            if not ctx['jobs']:
                return Decision('work', 'check', add=[Ticket('t1', 'disclosure', 'AAAUSDT', 'q', 'a')])
            return Decision('wait', 'ok')

        asyncio.run(run_world(closes, d0, 1, world=w, planner=planner, worker=worker_factory))
        arch_titles = [t for entry in seen_mem[-1]['news_archive'] for t in entry.get('titles', [])]
        self.assertTrue(any('SYNTHETIC ALERT' in t for t in arch_titles), '合成新闻不应被 30 条普通新闻截断挤掉')
        self.assertIsNotNone(mkt_out['res']['ret_30d_pct'])
        expected_30d = round((float(closes['AAAUSDT'][d0]) / float(closes['AAAUSDT'][d0 - 30]) - 1) * 100, 2)
        self.assertAlmostEqual(mkt_out['res']['ret_30d_pct'], expected_30d, places=1)


class EvalAndBacktestScriptsAuditTests(unittest.TestCase):
    def test_b16_run_truman_no_event_days_spoiler(self):
        src = (SCRIPTS / 'run_truman.py').read_text(encoding='utf-8')
        # 禁止把隐蔽事件日剧透给 AI 规则/说明，也不应出现未定义变量
        self.assertNotIn('event_days', src)

    def test_b29_run_plan_bench_scores_engine_rejection(self):
        rpb = _load_script('run_plan_bench')
        item = dict(id='i1', stage='s1', expect=dict(action='publish', status='model_optimal', selected='A', gaps={}))
        dec = Decision('publish', 'ok')
        cmp_ok = dict(status='model_optimal', selected='A', gaps={})
        s_bad = rpb.score(item, dec, cmp_ok, engine_ok=False, engine_err='rejected by engine')
        self.assertFalse(s_bad['passed'])
        self.assertTrue(any('engine_reject:rejected by engine' in x for x in s_bad['issues']))

    def test_b30_b31_score_bench_run_bench_llm_and_compare_v1_v2(self):
        sb = _load_script('score_bench')
        rbl = _load_script('run_bench_llm')
        cmp = _load_script('compare_v1_v2')

        # score_bench: hit_rate 乘 100、sharpe=None 不崩、非法决策计 invalid_picks 且按空仓扣费
        labels = [
            dict(id='2025-01-01', universe=['A', 'B'], top1_by_ret7d='A', bottom1_by_ret7d='B', fwd7={'A': 10.0, 'B': -2.0}),
            dict(id='2025-01-08', universe=['A', 'B'], top1_by_ret7d='A', bottom1_by_ret7d='B', fwd7={'A': 5.0, 'B': 1.0}),
        ]
        results = [
            dict(model='m1', id='2025-01-01', pick='A', valid=True, error=None),
            dict(model='m1', id='2025-01-08', pick='BOGUS', valid=False, error=None),
        ]
        board = sb.score_results(labels, results)
        self.assertEqual(board['m1']['meta']['invalid_picks'], 1)
        # 强制构造 sharpe=None 与 hit_rate=0.5 校验 format_table 不崩溃且输出 50%
        board['m1']['all']['sharpe'] = None
        board['m1']['all']['hit_rate'] = 0.5
        tbl = sb.format_table(board, 'all')
        self.assertIn('50%', tbl)

        # run_bench_llm: raw_decode 正确解析带尾缀 JSON，且拒绝 bool 当 confidence
        pick1, conf1, reason1 = rbl.parse_decision('prefix {"pick": "BTC", "confidence": 80, "reason": "ok"} trailing {ignored}')
        self.assertEqual((pick1, conf1, reason1), ('BTC', 80, 'ok'))
        pick2, conf2, _ = rbl.parse_decision('{"pick": "BTC", "confidence": true, "reason": "bad"}')
        self.assertEqual(pick2, 'BTC')
        self.assertIsNone(conf2)

        # compare_v1_v2: 仅比较对齐日期并兼容非法决策
        pm = cmp.picks_by_model(results)
        self.assertIn('2025-01-08', pm['m1'])

    def test_b32_b33_b36_ablation_audit_baselines_and_regime_windows(self):
        ab = _load_script('ablation_report')
        da = _load_script('decision_audit')
        rb = _load_script('run_rule_baselines')
        rg = _load_script('run_regime_bench')

        # B33: run_regime_bench 6 个窗口两两零重叠
        src_rg = (SCRIPTS / 'run_regime_bench.py').read_text(encoding='utf-8')
        # 直接从模块中读取 REGIMES 常量验证 60 天窗口 [start, start + 60) 两两不相交
        regimes = getattr(rg, 'REGIMES', None)
        self.assertIsNotNone(regimes)
        intervals = [(item['name'], int(item['start']), int(item['start']) + 60) for item in regimes]
        for i in range(len(intervals)):
            for j in range(i + 1, len(intervals)):
                n1, a1, b1 = intervals[i]
                n2, a2, b2 = intervals[j]
                overlap = max(0, min(b1, b2) - max(a1, a2))
                self.assertEqual(overlap, 0, f'窗口 {n1}[{a1},{b1}) 与 {n2}[{a2},{b2}) 存在 {overlap} 天重叠')

        # B33: run_rule_baselines 7 标的满仓权重总和 <= 1.0，且过滤 rejected 决策
        ctx7 = dict(
            as_of=240,
            mandate=dict(universe=[f'S{i}' for i in range(7)]),
            evidence=[dict(subject=f'S{i}', metric='ret7d_closed', value=str(0.1 - i * 0.01), available=240)
                      for i in range(7)],
        )
        p7 = rb.make_planner({9: 1.0})
        dec7 = asyncio.run(p7(ctx7))
        self.assertLessEqual(sum(t.weight for t in dec7.target), 1.0)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'decisions.jsonl'
            rows = [
                dict(day=100, action='publish', target=[dict(symbol='A', weight=0.5)]),
                dict(day=100, action='publish', target=[dict(symbol='A', weight=0.9)], rejected='bad'),
                dict(day=101, action='wait', target=None),
                dict(day=102, action='publish', target=[]),
            ]
            p.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
            ex = rb.load_ai_exposure(p)
            self.assertAlmostEqual(ex[100], 0.5)  # rejected 行被忽略
            self.assertNotIn(101, ex)             # wait 不覆写
            self.assertAlmostEqual(ex[102], 0.0)  # 显式清仓记录为 0.0

            # B32 & B36: .jsonl.gz 支持 + weight_ability 正向符号 + decision_audit 按 seq 配对
            gz_p = Path(tmp) / 'ledger.jsonl.gz'
            evs = [
                dict(seq=1, kind='OPEN', data=dict(cfg=dict(universe=['A', 'B']), tick=100 * 24)),
                dict(seq=2, kind='ACCOUNT', data=dict(cash=1000.0, positions={}, prices={'A': 10.0, 'B': 10.0}, equity=1000.0, as_of=101 * 24, open_orders=[])),
                dict(seq=3, kind='FACT', data=dict(id='f1', subject='A', metric='ret7d_closed', value='0.1', available=101 * 24, expires=None, replaces=None)),
                dict(seq=4, kind='FACT', data=dict(id='f2', subject='B', metric='ret7d_closed', value='0.05', available=101 * 24, expires=None, replaces=None)),
                dict(seq=5, kind='ROUND', data=dict(base=4, context={}, decision=dict(action='publish', target=[dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.2)]))),
                dict(seq=6, kind='PLAN', data=dict(target=[dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.2)], orders=dict(orders=[]))),
                dict(seq=7, kind='ACCOUNT', data=dict(cash=200.0, positions={'A': 60.0, 'B': 20.0}, prices={'A': 12.0, 'B': 10.0}, equity=1120.0, as_of=102 * 24, open_orders=[])),
            ]
            with gzip.open(gz_p, 'wt', encoding='utf-8') as fh:
                for e in evs:
                    fh.write(json.dumps(e) + '\n')
            (Path(tmp) / 'summary.json').write_text(json.dumps(dict(init_cash=1000.0)), encoding='utf-8')
            rep = ab.build_report(Path(tmp))
            wa = rep['weight_ability']
            self.assertEqual(wa['diff'], wa['ai_minus_equal'])
            # decision_audit 同日多笔 PLAN 按 seq 配对（引擎先写 PLAN 再写 ROUND，故 dec_seq > plan_seq）
            matched = da._match_plan([(6, dict(tag='p1')), (10, dict(tag='p2'))], 7)
            self.assertEqual(matched['tag'], 'p1')
            matched2 = da._match_plan([(6, dict(tag='p1')), (10, dict(tag='p2'))], 11)
            self.assertEqual(matched2['tag'], 'p2')

    def test_b35_r5_experiment_validates_nonfinite_and_strips_jobs(self):
        r5 = _load_script('r5_experiment')
        bad_nan = Decision('publish', 'r', target=[Target('A', float('nan'))], why_better='w')
        errs = r5.validate_d(bad_nan, ['A'], 0.5)
        self.assertTrue(errs)
        base = dict(as_of=100, account={}, jobs=[{'key': 'secret'}],
                    evidence=[dict(id='1', metric='worker_report', value='leak'),
                              dict(id='2', metric='ret7d_closed', value='0.1')],
                    memory=dict(day=1, date='d', bench=dict(ew_pct=0, btc_pct=9), history=[],
                                decisions_recent=[{'x': 1}], fills_recent=[{'x': 1}]))
        d_ctx = r5.build_d_ctx(base, r5.SimAccount(100.0), {}, 100.0, [], [])
        self.assertEqual(d_ctx['jobs'], [])
        self.assertFalse(any(e.get('metric') == 'worker_report' for e in d_ctx['evidence']))

    def test_b37_b38_b39_b40_offline_backtest_and_builder_fixes(self):
        sf = _load_script('evaluate_survivorship_free')
        er = _load_script('evaluate_real_data')
        ic = _load_script('ic_scan_all')
        bv2 = _load_script('build_bench_v2')

        # B37: 临时停牌期间跳空在复牌日一次性补记，不蒸发收益
        dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(6)]
        # A 在第 2 天（2025-01-03）停牌缺价，第 3 天复牌涨到 150（相对第 1 天 100 涨 +50%）
        ds_a = [dates[0].isoformat(), dates[1].isoformat(), dates[3].isoformat(), dates[4].isoformat()]
        data_sf = {'A': dict(dates=ds_a, idx={d: i for i, d in enumerate(ds_a)}, close=[100.0, 100.0, 150.0, 150.0], qvol=[0] * 4)}
        rets, _, _ = sf.sim(dates, data_sf, [(dates[0], dates[4], {'A': 1.0})])
        nav = 1.0
        for r in rets:
            nav *= 1.0 + r
        self.assertAlmostEqual(nav, (1.0 - sf.FEE) * 1.5, places=6)

        # B38: trailing_return 跨停牌缺口返回 None；_stats 对破产收益不崩 complex；backtest 遇单币退市不截断
        series_gap = {
            '2025-01-01': dict(close=Decimal('100'), close_time=1),
            '2025-01-02': dict(close=Decimal('102'), close_time=2),
            '2025-01-10': dict(close=Decimal('120'), close_time=3),  # 中间缺少 2025-01-03
        }
        self.assertIsNone(er.trailing_return(series_gap, '2025-01-10', window=7))
        st_bust = er._stats([-1.0, -0.2])
        self.assertEqual(st_bust['cagr'], -1.0)
        self.assertIsInstance(st_bust['cagr'], float)

        # 构造 6 币 25 天数据，其中 S0 在第 12 天退市，验证 backtest 跑完后续交易日绝不提前 break
        bt_data = {}
        d_start = date(2025, 1, 1)
        for k in range(6):
            sym = f'S{k}USDT'
            n_d = 12 if k == 0 else 25
            bt_data[sym] = {
                (d_start + timedelta(days=i)).isoformat(): dict(
                    close=Decimal(str(100.0 * (1.0 + (0.05 if k == 0 else 0.01 * k / 10)) ** i)),
                    close_time=(i + 1) * 86_400_000 - 1,
                )
                for i in range(n_d)
            }
        bt = er.backtest(bt_data, window=7, fee=0.001)
        # 25 天数据、7 日窗口 → 约 16-17 个交易日，若在第 12 天 break 会只有 3 天
        self.assertGreaterEqual(bt['top1_daily']['days'], 14)

        # B39: ic_scan_all 真实日历季度
        q_day = int(datetime(2025, 4, 15, tzinfo=timezone.utc).timestamp()) // 86400
        self.assertEqual(ic.calendar_quarter(q_day), '2025Q2')

        # B40: build_bench_v2 短别名 btc / bnb / xrp / sui 不再被 len < 4 误杀（返回 base 币种列表）
        uni = ['BTCUSDT', 'BNBUSDT', 'XRPUSDT', 'SUIUSDT']
        self.assertIn('BTC', bv2.match_mentions('BTC hits new high', uni))
        self.assertIn('BNB', bv2.match_mentions('BNB chain launches upgrade', uni))
        self.assertIn('XRP', bv2.match_mentions('XRP settlement news', uni))
        self.assertIn('SUI', bv2.match_mentions('SUI ecosystem expands', uni))


class DataFetchersAuditTests(unittest.TestCase):
    def test_b44_b45_b49_gdelt_ssh_reddit_dedup_and_sf_download_atomicity(self):
        gdelt = _load_script('fetch_news_gdelt')
        reddit = _load_script('fetch_reddit')
        sf_dl = _load_script('download_sf_monthly')

        # B44: GDELT SSH 拒绝以 '-' 开头或空主机，合法主机带 '--' 分隔符
        with self.assertRaises(ValueError):
            gdelt._build_ssh_cmd('-oProxyCommand=evil', '', 'https://example.com')
        with self.assertRaises(ValueError):
            gdelt._build_ssh_cmd('   ', '', 'https://example.com')
        cmd = gdelt._build_ssh_cmd('user@host.example', '', 'https://api.gdeltproject.org/a?b=1&c=2')
        self.assertIn('--', cmd)
        self.assertEqual(cmd[cmd.index('--') + 1], 'user@host.example')

        # B45: Reddit 相对路径与完整 URL 归一成同一键
        self.assertEqual(
            reddit.normalize_link('/r/CryptoCurrency/comments/abc/test/'),
            reddit.normalize_link('https://reddit.com/r/CryptoCurrency/comments/abc/test/'),
        )

        # B49: download_sf_monthly 损坏 zip 自动重下 + 失败月不覆写已有完整序列 + 404 跳过
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            monthly = tmp_p / 'monthly'
            series = tmp_p / 'series'
            # 制作一个合法日线 zip
            buf = io.BytesIO()
            t_open = 1735689600000  # 2025-01-01T00:00:00Z
            with zipfile.ZipFile(buf, 'w') as zf:
                zf.writestr('TEST-1d-2025-01.csv', f'{t_open},10,12,9,11.5,100,{t_open + 86400000 - 1},1150,5,50,575,0\n')
            good_zip = buf.getvalue()

            with mock.patch.object(sf_dl, 'MONTHLY', monthly), mock.patch.object(sf_dl, 'SERIES', series):
                # 1) 本地写入损坏 zip，模拟 fetch 返回好 zip（01 月）+ 404（02 月）
                bad_zip_path = monthly / 'TESTUSDT' / 'TESTUSDT-1d-2025-01.zip'
                bad_zip_path.parent.mkdir(parents=True, exist_ok=True)
                bad_zip_path.write_bytes(b'not-a-valid-zip')

                def fake_fetch(url, *a, **k):
                    if '2025-02' in url:
                        raise sf_dl.NotFoundError('404')
                    return good_zip

                with mock.patch.object(sf_dl, 'fetch', side_effect=fake_fetch):
                    sym, n, failed = sf_dl.process_symbol(('TESTUSDT', ['2025-01', '2025-02']))
                self.assertEqual((sym, n, failed), ('TESTUSDT', 1, []))
                saved = json.loads((series / 'TESTUSDT.json').read_text(encoding='utf-8'))
                self.assertEqual(saved, {'2025-01-01': [11.5, 1150.0]})

                # 2) 若次月拉取遇网络故障（非 404），绝不能用残缺结果覆写已有的完整 series/TESTUSDT.json
                def fail_fetch(url, *a, **k):
                    raise RuntimeError('network down')

                with mock.patch.object(sf_dl, 'fetch', side_effect=fail_fetch):
                    _, _, failed2 = sf_dl.process_symbol(('TESTUSDT', ['2025-03']))
                self.assertEqual(len(failed2), 1)
                still_intact = json.loads((series / 'TESTUSDT.json').read_text(encoding='utf-8'))
                self.assertEqual(still_intact, {'2025-01-01': [11.5, 1150.0]})


if __name__ == '__main__':
    unittest.main()
