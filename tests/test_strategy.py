"""通用策略模块与标准化特征面板的离线回归测试。"""
import math
import unittest

from zhiheng.contracts import Decision, Target
from zhiheng.strategy import (
    QuantCoreStrategy,
    StrategyOverlay,
    anchored_weights,
    should_hold_no_trade,
)
from zhiheng.worlddata import WorldData


def make_linear_series(start_day, n_days, start_px, daily_ret):
    px = start_px
    out = {}
    for i in range(n_days):
        out[start_day + i] = str(round(px, 6))
        px *= (1.0 + daily_ret)
    return out


def make_zigzag_series(start_day, n_days, base_px, amp=0.10):
    out = {}
    for i in range(n_days):
        px = base_px * (1.0 + amp if i % 2 == 0 else 1.0 - amp)
        out[start_day + i] = str(round(px, 6))
    return out


class AnchoredWeightsTests(unittest.TestCase):
    def test_equal_and_bounded_simplex_projection(self):
        # 极端 AI 原始权重（1% 蚂蚁仓 vs 30% 单边赌注）必须被压回 [0.65*eq, 1.35*eq]，且总仓位守恒
        raw = {'A': 0.30, 'B': 0.08, 'C': 0.01, 'D': 0.01}
        w = anchored_weights(['A', 'B', 'C', 'D'], 0.40, raw, method='equal', band=0.35)
        self.assertAlmostEqual(sum(w.values()), 0.40, places=5)
        for s, val in w.items():
            self.assertGreaterEqual(val, 0.10 * 0.65 - 1e-5, f'{s} 低于下界')
            self.assertLessEqual(val, 0.10 * 1.35 + 1e-5, f'{s} 高于上界')
        self.assertGreater(w['A'], w['C'])

    def test_six_names_full_exposure_never_exceeds_one(self):
        # B08 回归：6 标的满仓 1.00 时四舍五入不得超过 1.0
        syms = [f'S{i}' for i in range(6)]
        raw = {s: 1.0 / 6 for s in syms}
        for method in ('equal', 'inv_vol'):
            w = anchored_weights(syms, 1.0, raw, method=method, vols={s: 50.0 + i for i, s in enumerate(syms)}, band=0.35)
            self.assertLessEqual(sum(w.values()), 1.0)
            self.assertGreater(sum(w.values()), 0.999)

    def test_inv_vol_respects_max_vol_ratio_cap(self):
        vols = {'LOW': 20.0, 'HIGH': 200.0}
        w = anchored_weights(['LOW', 'HIGH'], 0.50, None, method='inv_vol', vols=vols, band=0.0, max_vol_ratio=2.5)
        self.assertAlmostEqual(sum(w.values()), 0.50, places=5)
        self.assertLessEqual(w['LOW'] / w['HIGH'], 2.501)
        self.assertGreater(w['LOW'], w['HIGH'])

    def test_zero_weight_or_empty_returns_empty(self):
        self.assertEqual(anchored_weights([], 0.5), {})
        self.assertEqual(anchored_weights(['A', 'B'], 0.0), {})


class NoTradeZoneTests(unittest.TestCase):
    def test_blocks_small_drift_but_allows_entry_and_exit(self):
        self.assertTrue(should_hold_no_trade({'A': 0.20, 'B': 0.20}, {'A': 0.21, 'B': 0.19}))
        self.assertFalse(should_hold_no_trade({'A': 0.20, 'B': 0.20}, {'A': 0.23, 'B': 0.23}))
        self.assertFalse(should_hold_no_trade({'A': 0.20}, {'A': 0.20, 'B': 0.02}))
        self.assertFalse(should_hold_no_trade({'A': 0.20, 'B': 0.01}, {'A': 0.20}))


class StandardizedFeaturesTests(unittest.TestCase):
    def test_worlddata_emits_risk_adjusted_and_breadth_features_without_lookahead(self):
        d0 = 20000
        closes = {
            'UPUSDT': make_linear_series(d0, 40, 100.0, 0.01),
            'DNUSDT': make_linear_series(d0, 40, 100.0, -0.01),
            'ZIGUSDT': make_zigzag_series(d0, 40, 100.0, 0.08),
        }
        qvol = {
            'UPUSDT': {d0 + i: (2e6 if i >= 28 else 1e6) for i in range(40)},
            'DNUSDT': {d0 + i: 1e6 for i in range(40)},
            'ZIGUSDT': {d0 + i: 1e6 for i in range(40)},
        }
        w = WorldData(closes, ['UPUSDT', 'DNUSDT', 'ZIGUSDT'], qvol=qvol)
        day = d0 + 34
        facts = w.facts(day, (day + 1) * 24)
        by = {(f['subject'], f['metric']): f['value'] for f in facts}

        self.assertGreater(float(by[('UPUSDT', 'eff14')]), 0.95)
        self.assertLess(float(by[('DNUSDT', 'eff14')]), -0.95)
        self.assertLess(abs(float(by[('ZIGUSDT', 'eff14')])), 0.2)
        self.assertEqual(by[('UPUSDT', 'cs_rank_ram7')], '1/3')
        self.assertGreater(float(by[('UPUSDT', 'qv_ratio')]), 1.5)
        self.assertIn(('UPUSDT', 'dd30_z'), by)
        self.assertIn(('MARKET', 'breadth_7d_pct'), by)
        self.assertIn(('MARKET', 'breadth_30d_pct'), by)
        self.assertIn(('MARKET', 'mkt_median_ret7d_pct'), by)
        self.assertIn(('MARKET', 'mkt_dispersion_7d_pct'), by)

        closes['UPUSDT'][day + 1] = '999999.0'
        facts2 = w.facts(day, (day + 1) * 24)
        self.assertEqual(facts, facts2)


class QuantCoreAndOverlayTests(unittest.IsolatedAsyncioTestCase):
    def _ctx(self, sym_feats, market_feats, *, positions=None, cash=1000.0, prices=None):
        ev = []
        pxs = dict(prices) if prices else {s: 100.0 for s in sym_feats}
        for s, fm in sym_feats.items():
            for m, v in fm.items():
                ev.append(dict(id=f'{m}:{s}:2026-01-01', subject=s, metric=m, value=str(v), available=2400))
        for m, v in market_feats.items():
            ev.append(dict(id=f'{m}:MARKET:2026-01-01', subject='MARKET', metric=m, value=str(v), available=2400))
        pos = positions or {}
        eq = cash + sum(q * pxs.get(s, 0.0) for s, q in pos.items())
        return dict(
            as_of=2400,
            mandate=dict(universe=sorted(sym_feats)),
            account=dict(cash=cash, positions=pos, prices=pxs, equity=eq, as_of=2400),
            evidence=ev,
        )

    async def test_quant_core_goes_all_cash_in_bear_market(self):
        ctx = self._ctx(
            {
                'A': dict(ret7d_closed=-0.05, ram7=-0.10, ram30=-0.20, eff14=-0.6, dd30_z=-2.5, vol30_pct=40.0, qv24_musd=500.0),
                'B': dict(ret7d_closed=-0.12, ram7=-0.20, ram30=-0.30, eff14=-0.7, dd30_z=-3.0, vol30_pct=60.0, qv24_musd=300.0),
            },
            dict(breadth_7d_pct=0.0, breadth_30d_pct=0.0),
            positions={'A': 5.0}, cash=500.0,
        )
        strat = QuantCoreStrategy()
        dec = await strat(ctx)
        self.assertEqual(dec.action, 'publish')
        self.assertEqual(dec.target, [])

    async def test_quant_core_prefers_smooth_uptrend_over_noisy_and_down(self):
        ctx = self._ctx(
            {
                'SMOOTH': dict(ret7d_closed=0.12, ram7=0.25, ram30=0.50, eff14=0.80, dd30_z=-0.3, vol30_pct=50.0, qv24_musd=10.0),
                'NOISY': dict(ret7d_closed=0.02, ram7=0.02, ram30=0.01, eff14=-0.05, dd30_z=-2.0, vol30_pct=120.0, qv24_musd=50.0),
                'DOWN_BIG': dict(ret7d_closed=-0.04, ram7=-0.10, ram30=-0.15, eff14=-0.50, dd30_z=-1.0, vol30_pct=35.0, qv24_musd=2000.0),
            },
            dict(breadth_7d_pct=66.7, breadth_30d_pct=66.7),
        )
        dec = await QuantCoreStrategy(top_k=2)(ctx)
        self.assertEqual(dec.action, 'publish')
        self.assertEqual([t.symbol for t in dec.target], ['SMOOTH'])

    async def test_strategy_overlay_injects_proposal_clamps_weights_and_enforces_no_trade(self):
        seen = []

        async def fake_ai(ctx):
            seen.append(ctx)
            return Decision('publish', '调仓', target=[Target('A', 0.38), Target('B', 0.02)],
                            why_better='A 和 B 均入选', rejudge_if='跌破趋势')

        ctx = self._ctx(
            {
                'A': dict(ret7d_closed=0.10, ram7=0.20, eff14=0.60, dd30_z=-0.5, vol30_pct=50.0),
                'B': dict(ret7d_closed=0.15, ram7=0.25, eff14=0.70, dd30_z=-0.2, vol30_pct=60.0),
            },
            dict(breadth_7d_pct=100.0, breadth_30d_pct=100.0),
        )
        overlay = StrategyOverlay(fake_ai, inject_quant_proposal=True, weight_mode='anchored_equal',
                                  weight_band=0.35, no_trade_zone=True)
        d1 = await overlay(ctx)
        self.assertIn('quant_proposal', seen[0])
        self.assertIn('thesis_ledger', seen[0])
        self.assertEqual(d1.action, 'publish')
        wmap = {t.symbol: t.weight for t in d1.target}
        self.assertAlmostEqual(sum(wmap.values()), 0.40, places=5)
        self.assertGreaterEqual(wmap['B'], 0.129)
        self.assertLessEqual(wmap['A'], 0.271)

        # 第二次唤醒：假设现仓已接近 [0.27, 0.13]，且 AI 再次提议相同权重 -> 命中死区转 wait
        ctx2 = self._ctx(
            {
                'A': dict(ret7d_closed=0.10, ram7=0.20, eff14=0.60, dd30_z=-0.5, vol30_pct=50.0),
                'B': dict(ret7d_closed=0.15, ram7=0.25, eff14=0.70, dd30_z=-0.2, vol30_pct=60.0),
            },
            dict(breadth_7d_pct=100.0, breadth_30d_pct=100.0),
            positions={'A': 2.65, 'B': 1.35}, cash=600.0,
        )
        d2 = await overlay(ctx2)
        self.assertEqual(d2.action, 'wait')
        self.assertEqual({x['symbol'] for x in seen[1]['thesis_ledger']}, {'A', 'B'})

    async def test_overlay_does_not_launder_negative_or_nan_weights_and_delays_thesis_entry_price(self):
        # B08 回归：非法负权重/NaN 必须原样交给引擎拒收，不被 overlay 洗白成合法权重
        async def bad_neg(ctx):
            return Decision('publish', 'bad', target=[Target('A', -0.2), Target('B', 0.5)], why_better='x')

        async def bad_nan(ctx):
            return Decision('publish', 'bad', target=[Target('A', float('nan'))], why_better='x')

        ctx = self._ctx(
            {'A': dict(ret7d_closed=0.10, ram7=0.20, eff14=0.60, dd30_z=-0.5, vol30_pct=50.0),
             'B': dict(ret7d_closed=0.10, ram7=0.20, eff14=0.60, dd30_z=-0.5, vol30_pct=50.0)},
            dict(breadth_7d_pct=100.0, breadth_30d_pct=100.0),
            prices={'A': 100.0, 'B': 100.0},
        )
        out_neg = await StrategyOverlay(bad_neg, weight_mode='anchored_equal')(ctx)
        self.assertEqual(out_neg.target[0].weight, -0.2)
        out_nan = await StrategyOverlay(bad_nan, weight_mode='anchored_equal')(ctx)
        self.assertTrue(math.isnan(out_nan.target[0].weight))

        # 论文账本应在持仓实际落地后绑定真实入场价（而非尚未成交的计划日价格）
        seen = []

        async def ok_ai(ctx):
            seen.append(ctx)
            return Decision('publish', 'entry', target=[Target('A', 0.4)], why_better='trend', rejudge_if='break')

        ov = StrategyOverlay(ok_ai, inject_quant_proposal=True, weight_mode='anchored_equal', no_trade_zone=False)
        await ov(ctx)  # 计划建仓，当日价格 100，尚未成交
        self.assertEqual(ov.thesis_ledger, {})  # 未成交前不污染正式台账
        # 假设次日成交落地，价格涨到 120 且实际持仓落地
        ctx_filled = self._ctx(
            {'A': dict(ret7d_closed=0.12, ram7=0.22, eff14=0.65, dd30_z=-0.2, vol30_pct=50.0)},
            dict(breadth_7d_pct=100.0, breadth_30d_pct=100.0),
            positions={'A': 3.33}, cash=600.0, prices={'A': 120.0},
        )
        await ov(ctx_filled)
        ledger = seen[1]['thesis_ledger']
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]['symbol'], 'A')
        self.assertAlmostEqual(ledger[0]['entry_price'], 120.0)


if __name__ == '__main__':
    unittest.main()
