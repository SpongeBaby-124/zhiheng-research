"""资产无关的通用投研策略底座与 AI 叠加层（Quant-Core + LLM-Overlay）。

四个正交、可独立开关消融的模块：
1. anchored_weights：有界锚定配重（等权 / 有界逆波锚点 + 带上下界单纯形投影，消除蚂蚁仓与单边赌注）
2. should_hold_no_trade：无交易死区（拦截微小漂移碎单，放行新增建仓与排雷清仓）
3. QuantCoreStrategy：纯量化多体制底座（现金为唯一防御工具、风险调整动量 + 路径效率选币、持仓缓冲）
4. StrategyOverlay：包装任意 AI planner，注入量化参考提案与 Thesis Ledger，并施加可选配重约束与死区纪律
"""
from __future__ import annotations

from dataclasses import replace
import math
import statistics as st
from typing import Any

from .contracts import Decision, Target


def _project_bounded_simplex(raw: list[float], low: list[float], high: list[float], total: float) -> list[float]:
    """将目标向量 raw 投影到带上下界的单纯形 {w: low_i <= w_i <= high_i, sum(w) == total}。

    通过二分寻找拉格朗日乘子 tau，满足 sum(clip(raw_i - tau, low_i, high_i)) == total，
    保证全局 L2 最优投影、严格守恒总权重且永不越界。
    """
    n = len(raw)
    if n == 0:
        return []
    sum_l, sum_h = sum(low), sum(high)
    if total <= sum_l + 1e-12:
        return list(low)
    if total >= sum_h - 1e-12:
        return list(high)

    # 寻找使 f(tau) = sum(clip(raw_i - tau, low_i, high_i)) == total 的唯一 tau（f 单调不增）
    lo_tau = min(r - h for r, h in zip(raw, high)) - 1.0
    hi_tau = max(r - l for r, l in zip(raw, low)) + 1.0
    for _ in range(80):
        mid = 0.5 * (lo_tau + hi_tau)
        val = sum(min(h, max(l, r - mid)) for r, l, h in zip(raw, low, high))
        if val > total:
            lo_tau = mid
        else:
            hi_tau = mid
    tau = 0.5 * (lo_tau + hi_tau)
    out = [min(h, max(l, r - tau)) for r, l, h in zip(raw, low, high)]
    # 消除浮点尾差，将极小误差吸收到未贴边的分量上
    err = total - sum(out)
    if abs(err) > 1e-12:
        for i in range(n):
            cand = out[i] + err
            if low[i] - 1e-12 <= cand <= high[i] + 1e-12:
                out[i] = min(high[i], max(low[i], cand))
                break
    return out


def anchored_weights(
    symbols: list[str],
    total_weight: float,
    raw_weights: dict[str, float] | None = None,
    *,
    method: str = 'equal',
    vols: dict[str, float] | None = None,
    band: float = 0.35,
    max_vol_ratio: float = 2.5,
) -> dict[str, float]:
    """计算入选标的的有界锚定权重。

    - method='equal'：以等权 W/n 为锚点；
    - method='inv_vol'：以限制最大/最小比 <= max_vol_ratio 的逆波动率权重为锚点；
    - raw_weights 为空或 band <= 0：直接返回锚点权重；
    - 否则允许在 [anchor * (1 - band), anchor * (1 + band)] 内贴近 raw_weights，并严格守恒总仓位 W。
    """
    uniq = list(dict.fromkeys(symbols))
    W = max(0.0, min(1.0, float(total_weight)))
    n = len(uniq)
    if n == 0 or W <= 1e-9:
        return {}

    if method == 'inv_vol' and vols:
        known = [float(vols[s]) for s in uniq if s in vols and float(vols[s]) > 0]
        med_vol = st.median(known) if known else 60.0
        inv = [1.0 / max(float(vols.get(s, med_vol) or med_vol), 20.0) for s in uniq]
        min_inv = min(inv)
        # 限制单一低波标的相对高波标的权重倍率上限，避免重现“重仓低波弱势股、轻仓高波强势股”
        cap = min_inv * max(1.0, float(max_vol_ratio))
        inv = [min(x, cap) for x in inv]
        s_inv = sum(inv)
        anchors = [W * x / s_inv for x in inv] if s_inv > 0 else [W / n] * n
    else:
        anchors = [W / n] * n

    # 确保锚点本身单标的也不超过 1.0；所有分支统一执行防超 1 舍入修正
    if raw_weights is None or band <= 0:
        proj = list(anchors)
    else:
        b = max(0.0, min(1.0, float(band)))
        low = [max(0.0, a * (1.0 - b)) for a in anchors]
        high = [min(1.0, a * (1.0 + b)) for a in anchors]

        raw_vals = [max(0.0, float(raw_weights.get(s, 0.0) or 0.0)) for s in uniq]
        raw_sum = sum(raw_vals)
        if raw_sum > 0:
            scaled = [W * v / raw_sum for v in raw_vals]
        else:
            scaled = list(anchors)

        proj = _project_bounded_simplex(scaled, low, high, W)
    # 舍入后保证权重和绝不超过 1.0（消除 n=3/6/7/14 时 round*n > 1.0 触发引擎拒收）
    rounded = [round(w, 6) for w in proj]
    over = round(sum(rounded) - 1.0, 6)
    if over > 0:
        idx = max(range(n), key=lambda i: rounded[i])
        rounded[idx] = max(0.0, round(rounded[idx] - over, 6))
    return {s: w for s, w in zip(uniq, rounded) if w > 0}


def should_hold_no_trade(
    current_weights: dict[str, float],
    target_weights: dict[str, float],
    *,
    max_delta_w: float = 0.05,
    max_sym_delta: float = 0.03,
    eps: float = 1e-4,
) -> bool:
    """无交易死区判断：无增删标的且总仓位/单标的漂移均小于阈值时，维持现仓不交易。"""
    cur = {s: float(w) for s, w in (current_weights or {}).items() if float(w) > eps}
    tgt = {s: float(w) for s, w in (target_weights or {}).items() if float(w) > eps}
    if set(cur) != set(tgt):
        return False   # 只要涉及新增买入或清仓退出，立即放行，绝不阻断排雷与止损
    if not cur and not tgt:
        return True
    delta_total = abs(sum(tgt.values()) - sum(cur.values()))
    max_single = max((abs(tgt[s] - cur[s]) for s in cur), default=0.0)
    return delta_total < max_delta_w and max_single < max_sym_delta


def _extract_features(ctx: dict[str, Any]) -> tuple[dict[str, dict[str, float]], dict[str, float], dict[str, dict[str, str]]]:
    """从引擎快照 ctx 中解析各标的与 MARKET 的最新数值特征及对应 fact id。"""
    feats: dict[str, dict[str, float]] = {}
    market: dict[str, float] = {}
    fids: dict[str, dict[str, str]] = {}
    # evidence 已按 (-available, id) 排好序，先遇到的是最新有效事实
    for e in (ctx.get('evidence') or []):
        subj = e.get('subject')
        metric = e.get('metric')
        if not subj or not metric:
            continue
        try:
            val = float(e['value'])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        if subj == 'MARKET':
            if metric not in market:
                market[metric] = val
                fids.setdefault('MARKET', {})[metric] = e['id']
        else:
            d = feats.setdefault(subj, {})
            if metric not in d:
                d[metric] = val
                fids.setdefault(subj, {})[metric] = e['id']
    return feats, market, fids


def _account_weights(ctx: dict[str, Any]) -> dict[str, float]:
    """按当前账户快照计算各标的实际市值权重。"""
    acct = ctx.get('account') or {}
    eq = float(acct.get('equity') or 0.0)
    if eq <= 0:
        return {}
    prices = acct.get('prices') or {}
    positions = acct.get('positions') or {}
    out = {}
    for sym, qty in positions.items():
        q = float(qty or 0.0)
        px = float(prices.get(sym, 0.0) or 0.0)
        if q > 0 and px > 0:
            out[sym] = q * px / eq
    return out


def _cross_sectional_pct(values: dict[str, float]) -> dict[str, float]:
    """横截面百分位排名（0..1，越大越强；并列取平均秩）。"""
    if not values:
        return {}
    if len(values) == 1:
        return {next(iter(values)): 1.0}
    items = sorted(values.items(), key=lambda kv: (kv[1], kv[0]))
    n = len(items)
    out = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][1] == items[i][1]:
            j += 1
        avg_rank = 0.5 * (i + j)
        pct = avg_rank / (n - 1)
        for k in range(i, j + 1):
            out[items[k][0]] = pct
        i = j + 1
    return out


class QuantCoreStrategy:
    """市场无关的纯量化多体制底座策略。

    核心原则：
    - 现金是唯一的系统性防御工具，绝不为了“低波动”而配置负动量资产；
    - 用风险调整动量（ram7/ram30）+ 路径效率（eff14）识别高质量趋势；
    - 结合波动率自适应止损（dd30_z）、持仓缓冲（hold_buffer）和无交易死区降低无效换手。
    """

    def __init__(
        self,
        *,
        top_k: int = 5,
        hold_buffer: int = 2,
        weight_method: str = 'equal',
        use_regime_sizing: bool = True,
        use_no_trade_zone: bool = True,
        min_qv_musd: float = 0.5,
        max_dd_z: float = -3.5,
        max_single_weight: float = 0.25,
        no_trade_delta_w: float = 0.05,
        no_trade_sym_delta: float = 0.03,
    ):
        self.top_k = max(1, int(top_k))
        self.hold_buffer = max(0, int(hold_buffer))
        self.weight_method = weight_method
        self.use_regime_sizing = bool(use_regime_sizing)
        self.use_no_trade_zone = bool(use_no_trade_zone)
        self.min_qv_musd = float(min_qv_musd)
        self.max_dd_z = float(max_dd_z)
        self.max_single_weight = float(max_single_weight)
        self.no_trade_delta_w = float(no_trade_delta_w)
        self.no_trade_sym_delta = float(no_trade_sym_delta)

    def analyze(self, ctx: dict[str, Any]) -> dict[str, Any]:
        """计算当天的市场体制、候选得分、入选名单、目标总仓位与建议权重。"""
        universe = list((ctx.get('mandate') or {}).get('universe') or [])
        feats, market, fids = _extract_features(ctx)
        cur_w = _account_weights(ctx)
        held = {s for s, w in cur_w.items() if w > 1e-4}

        # 提取可用特征；兼容缺失高级特征的极简行情快照（回退到 ret7d_closed）
        ram7 = {}
        ram30 = {}
        eff14 = {}
        vols = {}
        for s in universe:
            f = feats.get(s) or {}
            if 'ram7' in f:
                ram7[s] = f['ram7']
            elif 'ret7d_closed' in f:
                ram7[s] = f['ret7d_closed']
            if 'ram30' in f:
                ram30[s] = f['ram30']
            elif 'ret30d_pct' in f:
                ram30[s] = f['ret30d_pct']
            if 'eff14' in f:
                eff14[s] = f['eff14']
            if 'vol30_pct' in f and f['vol30_pct'] > 0:
                vols[s] = f['vol30_pct']

        p_ram7 = _cross_sectional_pct(ram7)
        p_ram30 = _cross_sectional_pct(ram30)
        p_eff14 = _cross_sectional_pct(eff14)

        scores: dict[str, float] = {}
        for s in universe:
            if s not in p_ram7:
                continue
            w_sum = 0.50
            sc = 0.50 * p_ram7[s]
            if s in p_ram30:
                sc += 0.30 * p_ram30[s]
                w_sum += 0.30
            if s in p_eff14:
                sc += 0.20 * p_eff14[s]
                w_sum += 0.20
            scores[s] = round(sc / w_sum, 4)

        ranked = [s for s, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))]
        rank_pos = {s: idx for idx, s in enumerate(ranked, 1)}

        def is_liquid(s: str) -> bool:
            f = feats.get(s) or {}
            return ('qv24_musd' not in f) or (f['qv24_musd'] >= self.min_qv_musd)

        def trend_ok_entry(s: str) -> bool:
            f = feats.get(s) or {}
            if not is_liquid(s):
                return False
            r7 = f.get('ret7d_closed')
            if r7 is None or r7 <= 0:
                return False
            if 'eff14' in f and f['eff14'] <= 0:
                return False
            if 'dd30_z' in f and f['dd30_z'] <= self.max_dd_z:
                return False
            return True

        def trend_ok_hold(s: str) -> bool:
            # 持仓放宽容忍度，避免被正常短期回调洗出（让利润奔跑）
            f = feats.get(s) or {}
            if not is_liquid(s):
                return False
            if 'dd30_z' in f and f['dd30_z'] <= self.max_dd_z:
                return False
            if 'eff14' in f and f['eff14'] < -0.15:
                return False
            r7 = f.get('ret7d_closed', 0.0)
            r30 = f.get('ret30d_pct')
            return (r7 > 0) or (r30 is not None and r30 > 0 and r7 > -0.05)

        # 1) 保留仍在缓冲带内且趋势未破的旧持仓
        selected: list[str] = []
        max_keep_rank = self.top_k + self.hold_buffer
        for s in ranked:
            if s in held and rank_pos[s] <= max_keep_rank and trend_ok_hold(s):
                selected.append(s)
                if len(selected) >= self.top_k:
                    break
        # 2) 按综合得分补齐新合格标的
        for s in ranked:
            if len(selected) >= self.top_k:
                break
            if s not in selected and trend_ok_entry(s):
                selected.append(s)

        # 3) 市场广度与总仓位计算（防御靠现金，不靠低波弱势股）
        if 'breadth_7d_pct' in market:
            b7 = market['breadth_7d_pct']
        else:
            r7s = [feats[s]['ret7d_closed'] for s in universe if s in feats and 'ret7d_closed' in feats[s]]
            b7 = (100.0 * sum(1 for x in r7s if x > 0) / len(r7s)) if r7s else 50.0
        b30 = market.get('breadth_30d_pct', b7)
        avg_breadth = 0.5 * (b7 + b30)

        if avg_breadth >= 60.0:
            regime = 'bull'
        elif b7 >= 35.0 or (market.get('mkt_dispersion_7d_pct', 0.0) >= 12.0 and len(selected) >= 2):
            regime = 'dispersion'
        elif len(selected) >= 1:
            regime = 'defensive'
        else:
            regime = 'bear'

        if not selected:
            W = 0.0
        elif not self.use_regime_sizing:
            W = 1.0
        else:
            # 广度越弱、合格正趋势标的越少，总风险敞口越低，余下全部留现金
            breadth_scale = max(0.30, min(1.0, avg_breadth / 55.0))
            opp_scale = min(1.0, len(selected) / float(self.top_k))
            raw_w = min(1.0, len(selected) * self.max_single_weight, max(opp_scale * breadth_scale, 0.15))
            # 当广度强势（>=60%）且满额入选时允许达到满仓 1.0
            if avg_breadth >= 60.0 and len(selected) >= self.top_k:
                raw_w = 1.0
            W = round(raw_w, 4)

        weights = anchored_weights(selected, W, method=self.weight_method, vols=vols)
        # 收集核心依据 fact id
        ev_ids: list[str] = []
        for mk in ('breadth_7d_pct', 'breadth_30d_pct', 'mkt_median_ret7d_pct'):
            if mk in fids.get('MARKET', {}):
                ev_ids.append(fids['MARKET'][mk])
        for s in selected:
            sf = fids.get(s) or {}
            for m in ('ret7d_closed', 'ram7', 'eff14', 'dd30_z'):
                if m in sf:
                    ev_ids.append(sf[m])

        return dict(
            regime=regime,
            breadth_7d_pct=round(b7, 1),
            breadth_30d_pct=round(b30, 1),
            selected=selected,
            total_weight=round(sum(weights.values()), 4),
            weights=weights,
            vols=vols,
            current_weights=cur_w,
            evidence_ids=ev_ids[:24],
            top_candidates=[
                dict(
                    symbol=s,
                    score=scores[s],
                    ram7=feats.get(s, {}).get('ram7'),
                    eff14=feats.get(s, {}).get('eff14'),
                    dd30_z=feats.get(s, {}).get('dd30_z'),
                    qv_ratio=feats.get(s, {}).get('qv_ratio'),
                    eligible_entry=trend_ok_entry(s),
                    held=(s in held),
                )
                for s in ranked[:8]
            ],
        )

    def propose(self, ctx: dict[str, Any]) -> dict[str, Any]:
        """生成精简的结构化量化提案，供 AI 决策器作为底座参考。"""
        a = self.analyze(ctx)
        return dict(
            regime=a['regime'],
            breadth_7d_pct=a['breadth_7d_pct'],
            breadth_30d_pct=a['breadth_30d_pct'],
            suggested_total_weight=a['total_weight'],
            suggested_cash_pct=round((1.0 - a['total_weight']) * 100, 1),
            suggested_targets=[dict(symbol=s, weight=w) for s, w in a['weights'].items()],
            top_candidates=a['top_candidates'],
            note='纯量价底座参考（未看新闻/宏观事件）：现金为防御工具；你应结合新闻与 worker 排雷否决风险标的、识别真催化，并在合理带宽内调整。',
        )

    async def __call__(self, ctx: dict[str, Any]) -> Decision:
        a = self.analyze(ctx)
        if self.use_no_trade_zone and should_hold_no_trade(
            a['current_weights'], a['weights'],
            max_delta_w=self.no_trade_delta_w, max_sym_delta=self.no_trade_sym_delta,
        ):
            return Decision('wait', f"体制={a['regime']}，当前持仓与量化目标在无交易死区内，维持现仓。")

        targets = [Target(s, w) for s, w in a['weights'].items()]
        if not targets:
            return Decision(
                'publish',
                f"体制={a['regime']}（广度7d={a['breadth_7d_pct']}%），无合格正趋势标的，清仓全现金防御。",
                target=[],
                why_better='全池无满足正风险调整动量与路径效率的标的，以现金防御优于持有下跌资产。',
                evidence=a['evidence_ids'],
                rejudge_if='出现满足正风险调整动量与正路径效率的新候选标的。',
            )
        syms_txt = ', '.join(f'{s}:{w:.2f}' for s, w in a['weights'].items())
        return Decision(
            'publish',
            f"体制={a['regime']}（广度7d={a['breadth_7d_pct']}%），按风险调整动量+效率选币并{self.weight_method}配重（总权 {a['total_weight']:.2f}）：{syms_txt}",
            target=targets,
            why_better=f"相对现仓，组合聚焦高风险调整动量与正向路径效率标的，并用现金（{(1 - a['total_weight']) * 100:.0f}%）承担系统性防御。",
            evidence=a['evidence_ids'],
            rejudge_if='入选标的趋势效率转负、触发波动率自适应回撤止损，或全市场广度显著恶化。',
        )


class StrategyOverlay:
    """AI 决策叠加层：注入量化提案 + Thesis Ledger，并施加可选锚定配重约束与无交易死区。"""

    def __init__(
        self,
        base_planner,
        *,
        quant_core: QuantCoreStrategy | None = None,
        inject_quant_proposal: bool = False,
        weight_mode: str = 'free',
        weight_band: float = 0.35,
        no_trade_zone: bool = False,
        no_trade_delta_w: float = 0.05,
        no_trade_sym_delta: float = 0.03,
        max_names: int | None = None,
        sanitize_evidence: bool = False,
    ):
        if weight_mode not in ('free', 'equal', 'anchored_equal', 'anchored_inv_vol'):
            raise ValueError(f'unsupported weight_mode: {weight_mode}')
        self.base_planner = base_planner
        self.quant_core = quant_core or QuantCoreStrategy()
        self.inject_quant_proposal = bool(inject_quant_proposal)
        self.weight_mode = weight_mode
        self.weight_band = float(weight_band)
        self.no_trade_zone = bool(no_trade_zone)
        self.no_trade_delta_w = float(no_trade_delta_w)
        self.no_trade_sym_delta = float(no_trade_sym_delta)
        self.max_names = int(max_names) if max_names is not None and int(max_names) > 0 else None
        self.sanitize_evidence = bool(sanitize_evidence)
        self.thesis_ledger: dict[str, dict[str, Any]] = {}
        # 仅作待成交意向缓存，待实际持仓落地后再绑定实际入场价，防被拒/未成交污染台账
        self._pending_thesis: dict[str, dict[str, Any]] = {}

    def _sync_thesis_view(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        """基于当前实际持仓刷新 Thesis Ledger（从待成交意向吸收入场论点并附实时浮盈亏）。"""
        acct = ctx.get('account') or {}
        prices = acct.get('prices') or {}
        positions = acct.get('positions') or {}
        cur_day = (ctx.get('as_of') or 0) // 24 - 1
        held = {s for s, q in positions.items() if float(q or 0) > 0}
        # 清理已清仓的旧持仓记录
        for s in list(self.thesis_ledger):
            if s not in held:
                self.thesis_ledger.pop(s, None)
        # 检查最新成交回执以获取真实入场均价（而非前一日收盘价）
        fill_px: dict[str, float] = {}
        for fl in ((ctx.get('memory') or {}).get('fills_recent') or []):
            if fl.get('side') == 'buy' and fl.get('symbol') in held:
                try:
                    px_f = float(fl.get('price') or 0.0)
                    if px_f > 0:
                        fill_px[fl['symbol']] = px_f
                except (TypeError, ValueError):
                    pass
        view = []
        for s in sorted(held):
            px = float(prices.get(s, 0.0) or 0.0)
            rec = self.thesis_ledger.get(s)
            if rec is None:
                pend = self._pending_thesis.pop(s, None) or {}
                ep_real = fill_px.get(s) or px
                rec = dict(
                    symbol=s,
                    entry_day=cur_day,
                    entry_price=ep_real,
                    entry_thesis=pend.get('entry_thesis', ''),
                    invalidation_rule=pend.get('invalidation_rule', ''),
                )
                self.thesis_ledger[s] = rec
            else:
                pend = self._pending_thesis.pop(s, None)
                if pend and pend.get('invalidation_rule'):
                    rec['invalidation_rule'] = pend['invalidation_rule']
            ep = float(rec.get('entry_price') or 0.0)
            unreal = round((px / ep - 1) * 100, 2) if ep > 0 and px > 0 else None
            view.append(dict(
                symbol=s,
                entry_day=rec['entry_day'],
                held_days=max(0, cur_day - int(rec['entry_day'])),
                entry_price=ep,
                cur_price=px,
                unrealized_pct=unreal,
                entry_thesis=rec.get('entry_thesis', ''),
                invalidation_rule=rec.get('invalidation_rule', ''),
            ))
        return view

    def _record_pending_thesis(self, decision: Decision) -> None:
        if decision.action != 'publish':
            return
        tgt_syms = {t.symbol for t in (decision.target or []) if isinstance(t, Target) and not isinstance(t.weight, bool) and math.isfinite(float(t.weight)) and float(t.weight) > 0}
        self._pending_thesis = {
            s: dict(
                entry_thesis=(decision.why_better or decision.reason or '')[:260],
                invalidation_rule=(decision.rejudge_if or '')[:260],
            )
            for s in sorted(tgt_syms)
        }

    async def __call__(self, ctx: dict[str, Any]) -> Decision:
        thesis_view = self._sync_thesis_view(ctx)
        call_ctx = ctx
        if self.inject_quant_proposal:
            call_ctx = dict(ctx)
            call_ctx['quant_proposal'] = self.quant_core.propose(ctx)
            call_ctx['thesis_ledger'] = thesis_view

        decision = await self.base_planner(call_ctx)
        if not isinstance(decision, Decision) or decision.action != 'publish':
            return decision

        # 1) 可选：清洗非法/过期的 evidence ID，防止合法风控减仓因格式瑕疵被引擎拒收
        if self.sanitize_evidence:
            live_ids = {e.get('id') for e in (ctx.get('evidence') or []) if isinstance(e, dict) and e.get('id')}
            clean_ev = [x for x in (decision.evidence or []) if isinstance(x, str) and x in live_ids]
            if not clean_ev and decision.target:
                a = self.quant_core.analyze(ctx)
                clean_ev = [x for x in a.get('evidence_ids', []) if x in live_ids][:12]
            decision = replace(decision, evidence=clean_ev)

        # 2) 可选：对 AI 发布的合法权重施加数量上限与有界锚定约束
        # 严格校验所有权重非负且有限，绝不将非法负权重/NaN 洗白绕过引擎 _check() 拒收
        uni = set((ctx.get('mandate') or {}).get('universe') or [])
        targets = list(decision.target or [])
        valid_items = (
            all(
                isinstance(t, Target)
                and t.symbol in uni
                and not isinstance(t.weight, bool)
                and isinstance(t.weight, (int, float))
                and math.isfinite(float(t.weight))
                and 0.0 <= float(t.weight) <= 1.0
                for t in targets
            )
        )
        if targets and valid_items:
            syms = [t.symbol for t in targets]
            total_w = sum(float(t.weight) for t in targets)
            if total_w <= 1.0 + 1e-9 and len(set(syms)) == len(syms):
                if self.max_names is not None and len(targets) > self.max_names:
                    # 保留权重最高的 max_names 只并守恒原总仓位 W
                    targets = sorted(targets, key=lambda t: (-float(t.weight), t.symbol))[:self.max_names]
                    syms = [t.symbol for t in targets]
                if self.weight_mode != 'free':
                    raw = {t.symbol: float(t.weight) for t in targets}
                    feats, _, _ = _extract_features(ctx)
                    vols = {s: feats[s]['vol30_pct'] for s in syms if s in feats and 'vol30_pct' in feats[s]}
                    if self.weight_mode == 'equal':
                        new_w = anchored_weights(syms, total_w, None, method='equal', band=0.0)
                    elif self.weight_mode == 'anchored_equal':
                        new_w = anchored_weights(syms, total_w, raw, method='equal', band=self.weight_band)
                    else:
                        new_w = anchored_weights(syms, total_w, raw, method='inv_vol', vols=vols, band=self.weight_band)
                    targets = [Target(s, new_w[s]) for s in syms if s in new_w]
                elif self.max_names is not None:
                    # free 模式下仅按原比例归一到原 total_w
                    sub_sum = sum(float(t.weight) for t in targets)
                    if sub_sum > 0:
                        scaled = [round(float(t.weight) * total_w / sub_sum, 6) for t in targets]
                        over = round(sum(scaled) - 1.0, 6)
                        if over > 0:
                            idx = max(range(len(scaled)), key=lambda i: scaled[i])
                            scaled[idx] = max(0.0, round(scaled[idx] - over, 6))
                        targets = [Target(t.symbol, w) for t, w in zip(targets, scaled) if w > 0]
                decision = replace(decision, target=targets)

        # 3) 可选：无交易死区（无增删标的且权重变化极小时转为 wait）
        if self.no_trade_zone and valid_items:
            cur_w = _account_weights(ctx)
            tgt_w = {t.symbol: float(t.weight) for t in (decision.target or []) if float(t.weight) > 0}
            if should_hold_no_trade(cur_w, tgt_w, max_delta_w=self.no_trade_delta_w, max_sym_delta=self.no_trade_sym_delta):
                return Decision('wait', f"[无交易死区] 目标与现仓差异微小，维持现仓。原判断：{(decision.reason or '')[:300]}",
                                review_at=decision.review_at)

        self._record_pending_thesis(decision)
        return decision
