"""Deterministic order computation: target portfolio (AI) -> concrete buy/sell orders (program).

The planner never writes quantities; it only sets target weights. This module turns the
target against the *current account snapshot* into orders, checking weights, cash,
fees and lot precision. It never assumes fills: execution is a separate step, and the
next plan is computed from the positions the execution actually reported.
"""
from __future__ import annotations

import math


def compute_orders(target, account, *, fee=0.001, step=1e-6, min_notional=10.0, max_weight=1.0):
    prices = (account or {}).get('prices') or {}
    positions = (account or {}).get('positions') or {}
    cash = float((account or {}).get('cash') or 0.0)
    equity = float((account or {}).get('equity') or 0.0)
    errors = []
    tgt = {}
    for t in (target or []):
        sym = t['symbol'] if isinstance(t, dict) else t.symbol
        w = float(t['weight'] if isinstance(t, dict) else t.weight)
        if not sym or sym in tgt:
            errors.append(f'duplicate_or_empty_symbol:{sym}')
            continue
        if w < 0:
            errors.append(f'negative_weight:{sym}')
        if w > max_weight + 1e-9:
            errors.append(f'weight_above_cap:{sym}')
        if sym not in prices or float(prices[sym]) <= 0:
            errors.append(f'no_price:{sym}')
        tgt[sym] = w
    if sum(tgt.values()) > 1.0 + 1e-9:
        errors.append('weights_sum_above_one')
    if equity <= 0:
        errors.append('non_positive_equity')
    if errors:
        return dict(orders=[], errors=errors, cash_after=round(cash, 6), fee_total=0.0,
                    target=tgt, equity=round(equity, 6))

    orders = []
    cash_after = cash
    fee_total = 0.0
    deltas = {}
    for sym in sorted(set(tgt) | set(positions)):
        price = float(prices.get(sym, 0) or 0)
        cur_val = (float(positions.get(sym, 0) or 0)) * price
        want_val = tgt.get(sym, 0.0) * equity
        deltas[sym] = (sym, price, cur_val, want_val, want_val - cur_val)

    # 先卖后买：卖出所得资金用于买入
    for sym, price, cur_val, want_val, diff in sorted(deltas.values(), key=lambda x: x[0]):
        if diff >= 0 or price <= 0:
            continue
        cur_qty = float(positions.get(sym, 0) or 0)
        if want_val <= 0:
            # 清仓：全量卖出，豁免 min_notional，避免小额残渣永远卖不掉
            qty = math.floor(cur_qty / step) * step
            if qty <= 0 < cur_qty:
                qty = cur_qty
            qty = round(qty, 8)
            if qty <= 0:
                continue
        else:
            qty = math.floor(min(cur_val, -diff) / price / step) * step
            if qty * price < min_notional:
                continue
        notional = qty * price
        f = notional * fee
        orders.append(dict(symbol=sym, side='sell', qty=round(qty, 8), est_price=price,
                           est_notional=round(notional, 4), est_fee=round(f, 4)))
        cash_after += notional - f
        fee_total += f

    buys = [d for d in deltas.values() if d[4] > 0 and d[1] > 0]
    # 现金不足以满足全部买单时按统一比例缩放，避免按字母序让靠前标的吃满、靠后标的丢单
    total_need = sum(d[4] for d in buys)
    max_notional = max(0.0, cash_after) / (1 + fee)
    scale = max_notional / total_need if total_need > max_notional > 0 else 1.0
    for sym, price, cur_val, want_val, diff in sorted(buys, key=lambda x: x[0]):
        spare = max(0.0, cash_after)  # cash_after 已扣除已付手续费
        budget = min(diff * scale, spare / (1 + fee))
        qty = math.floor(budget / price / step) * step
        if qty * price < min_notional:
            continue
        notional = qty * price
        f = notional * fee
        orders.append(dict(symbol=sym, side='buy', qty=round(qty, 8), est_price=price,
                           est_notional=round(notional, 4), est_fee=round(f, 4)))
        cash_after -= notional + f
        fee_total += f
    return dict(orders=orders, errors=[], cash_after=round(cash_after, 6),
                fee_total=round(fee_total, 4), target=tgt, equity=round(equity, 6))
