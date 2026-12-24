"""Deterministic order computation: target portfolio (AI) -> concrete buy/sell orders (program).

The planner never writes quantities; it only sets target weights. This module turns the
target against the *current account snapshot* into orders, checking weights, cash,
fees and lot precision. It never assumes fills: execution is a separate step, and the
next plan is computed from the positions the execution actually reported.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN
import math

_QTY_QUANT = Decimal('0.00000001')


def _to_finite_dec(val, label: str, errors: list[str]) -> Decimal | None:
    """将数值安全转为有限 Decimal，拦截 bool / NaN / Inf / 非法类型。"""
    if isinstance(val, bool) or val is None:
        errors.append(f'invalid_number:{label}')
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        errors.append(f'invalid_number:{label}')
        return None
    if not math.isfinite(f):
        errors.append(f'non_finite:{label}')
        return None
    try:
        d = Decimal(str(val)) if isinstance(val, (int, Decimal, str)) else Decimal(repr(f))
    except InvalidOperation:
        errors.append(f'invalid_number:{label}')
        return None
    if not d.is_finite():
        errors.append(f'non_finite:{label}')
        return None
    return d


def _floor_step(qty: Decimal, step_dec: Decimal) -> Decimal:
    """按交易步长向下取整，同时约束在 8 位小数精度内，杜绝向上进位。"""
    if qty <= 0:
        return Decimal('0')
    eff_step = step_dec if step_dec >= _QTY_QUANT else _QTY_QUANT
    units = (qty / eff_step).to_integral_value(rounding=ROUND_DOWN)
    q = (units * eff_step).quantize(_QTY_QUANT, rounding=ROUND_DOWN)
    return q if q > 0 else Decimal('0')


def compute_orders(target, account, *, fee=0.001, step=1e-6, min_notional=10.0, max_weight=1.0):
    prices = (account or {}).get('prices') or {}
    positions = (account or {}).get('positions') or {}
    errors: list[str] = []

    fee_d = _to_finite_dec(fee, 'fee', errors)
    step_d = _to_finite_dec(step, 'step', errors)
    min_notional_d = _to_finite_dec(min_notional, 'min_notional', errors)
    max_weight_d = _to_finite_dec(max_weight, 'max_weight', errors)
    cash_raw = (account or {}).get('cash', 0.0)
    equity_raw = (account or {}).get('equity', 0.0)
    cash_d = _to_finite_dec(0.0 if cash_raw is None else cash_raw, 'cash', errors)
    equity_d = _to_finite_dec(0.0 if equity_raw is None else equity_raw, 'equity', errors)

    if fee_d is not None and fee_d < 0:
        errors.append('negative_fee')
    if step_d is not None and step_d <= 0:
        errors.append('non_positive_step')
    if min_notional_d is not None and min_notional_d < 0:
        errors.append('negative_min_notional')
    if max_weight_d is not None and max_weight_d <= 0:
        errors.append('non_positive_max_weight')
    if cash_d is not None and cash_d < 0:
        errors.append('negative_cash')
    if equity_d is not None and equity_d <= 0:
        errors.append('non_positive_equity')

    tgt: dict[str, Decimal] = {}
    price_dec: dict[str, Decimal] = {}
    for t in (target or []):
        sym = t['symbol'] if isinstance(t, dict) else getattr(t, 'symbol', None)
        w_raw = t['weight'] if isinstance(t, dict) else getattr(t, 'weight', None)
        if not isinstance(sym, str) or not sym.strip() or sym in tgt:
            errors.append(f'duplicate_or_empty_symbol:{sym}')
            continue
        w_d = _to_finite_dec(w_raw, f'weight:{sym}', errors)
        if w_d is not None:
            if w_d < 0:
                errors.append(f'negative_weight:{sym}')
            if max_weight_d is not None and w_d > max_weight_d + Decimal('1e-9'):
                errors.append(f'weight_above_cap:{sym}')
            tgt[sym] = w_d
        px_raw = prices.get(sym)
        if sym not in prices or px_raw is None:
            errors.append(f'no_price:{sym}')
        else:
            px_d = _to_finite_dec(px_raw, f'price:{sym}', errors)
            if px_d is None or px_d <= 0:
                errors.append(f'no_price:{sym}')
            else:
                price_dec[sym] = px_d

    # 校验所有现有持仓数量与价格合法性，禁止缺价持仓在清仓/调仓时静默跳过
    pos_dec: dict[str, Decimal] = {}
    for sym, q_raw in positions.items():
        q_d = _to_finite_dec(0.0 if q_raw is None else q_raw, f'position:{sym}', errors)
        if q_d is None:
            continue
        if q_d < 0:
            errors.append(f'negative_position:{sym}')
            continue
        pos_dec[sym] = q_d
        if q_d > 0:
            if sym not in price_dec:
                px_raw = prices.get(sym)
                if sym not in prices or px_raw is None:
                    errors.append(f'no_price_for_position:{sym}')
                else:
                    px_d = _to_finite_dec(px_raw, f'price:{sym}', errors)
                    if px_d is None or px_d <= 0:
                        errors.append(f'no_price_for_position:{sym}')
                    else:
                        price_dec[sym] = px_d

    if sum(tgt.values(), Decimal('0')) > Decimal('1') + Decimal('1e-9'):
        errors.append('weights_sum_above_one')

    if errors:
        safe_cash = round(float(cash_d), 6) if cash_d is not None else 0.0
        safe_eq = round(float(equity_d), 6) if equity_d is not None else 0.0
        safe_tgt = {k: float(v) for k, v in tgt.items()}
        return dict(orders=[], errors=errors, cash_after=safe_cash, fee_total=0.0,
                    target=safe_tgt, equity=safe_eq)

    assert fee_d is not None and step_d is not None and min_notional_d is not None
    assert cash_d is not None and equity_d is not None

    orders = []
    cash_after = cash_d
    fee_total = Decimal('0')
    deltas: dict[str, tuple[str, Decimal, Decimal, Decimal, Decimal]] = {}
    for sym in sorted(set(tgt) | set(pos_dec)):
        px = price_dec.get(sym, Decimal('0'))
        cur_qty = pos_dec.get(sym, Decimal('0'))
        cur_val = cur_qty * px
        want_val = tgt.get(sym, Decimal('0')) * equity_d
        deltas[sym] = (sym, px, cur_val, want_val, want_val - cur_val)

    # 先卖后买：卖出所得资金用于买入
    for sym, px, cur_val, want_val, diff in sorted(deltas.values(), key=lambda x: x[0]):
        if diff >= 0 or px <= 0:
            continue
        cur_qty = pos_dec.get(sym, Decimal('0'))
        if cur_qty <= 0:
            continue
        if want_val <= 0:
            # 清仓：按 8 位精度全量卖出，豁免 min_notional 且不留步长残渣，严格满足 qty <= cur_qty
            qty = cur_qty.quantize(_QTY_QUANT, rounding=ROUND_DOWN)
            if qty <= 0:
                continue
        else:
            sell_val = min(cur_val, -diff)
            qty = _floor_step(sell_val / px, step_d)
            if qty > cur_qty:
                qty = cur_qty.quantize(_QTY_QUANT, rounding=ROUND_DOWN)
            if qty * px < min_notional_d:
                continue
        notional = qty * px
        f = notional * fee_d
        orders.append(dict(symbol=sym, side='sell', qty=float(qty), est_price=float(px),
                           est_notional=round(float(notional), 4), est_fee=round(float(f), 4)))
        cash_after += notional - f
        fee_total += f

    buys = [d for d in deltas.values() if d[4] > 0 and d[1] > 0]
    # 现金不足以满足全部买单时按统一比例缩放，避免按字母序让靠前标的吃满、靠后标的丢单
    total_need = sum((d[4] for d in buys), Decimal('0'))
    one_plus_fee = Decimal('1') + fee_d
    max_notional = max(Decimal('0'), cash_after) / one_plus_fee
    scale = (max_notional / total_need) if (total_need > max_notional > 0) else Decimal('1')
    for sym, px, cur_val, want_val, diff in sorted(buys, key=lambda x: x[0]):
        spare = max(Decimal('0'), cash_after)
        budget = min(diff * scale, spare / one_plus_fee)
        qty = _floor_step(budget / px, step_d)
        if qty <= 0:
            continue
        notional = qty * px
        f = notional * fee_d
        if notional + f > cash_after + Decimal('1e-12'):
            qty = _floor_step((spare / one_plus_fee) / px, step_d)
            notional = qty * px
            f = notional * fee_d
        if qty <= 0 or notional < min_notional_d:
            continue
        orders.append(dict(symbol=sym, side='buy', qty=float(qty), est_price=float(px),
                           est_notional=round(float(notional), 4), est_fee=round(float(f), 4)))
        cash_after -= notional + f
        fee_total += f

    return dict(orders=orders, errors=[], cash_after=round(float(cash_after), 6),
                fee_total=round(float(fee_total), 4),
                target={k: float(v) for k, v in tgt.items()}, equity=round(float(equity_d), 6))
