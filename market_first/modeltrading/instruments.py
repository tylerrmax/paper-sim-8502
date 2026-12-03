# -*- coding: utf-8 -*-
import math
from . import params

def _g(meta, k):
    return meta.get(k) if isinstance(meta, dict) else meta[k]

def tick_size(meta, price):
    if meta is None:
        return None
    if _g(meta, 'market') == 'HK':
        for lo, hi, t in params.HK_TICK_TABLE:
            if lo <= price < hi:
                return t
        return params.HK_TICK_TABLE[-1][2]
    if _g(meta, 'kind') in ('etf', 'cb'):
        return params.TICK_A_FUND
    return params.TICK_A_STOCK

def price_on_tick(meta, price):
    t = tick_size(meta, price)
    if t is None or price is None:
        return False
    return abs(price / t - round(price / t)) < 1e-6

def lot_step(meta, side):
    """最小递增单位。"""
    if _g(meta, 'market') == 'HK':
        return int(_g(meta, 'lot_size') or 0)
    kind, board = _g(meta, 'kind'), _g(meta, 'board')
    if kind == 'cb':
        return 10
    if kind == 'etf':
        return 100
    if board in ('star', 'bse'):
        return 1
    return 100

def min_buy_qty(meta):
    if _g(meta, 'market') == 'HK':
        return int(_g(meta, 'lot_size') or 0)
    kind, board = _g(meta, 'kind'), _g(meta, 'board')
    if kind == 'cb':
        return 10
    if board == 'star':
        return 200
    return 100

def validate_qty(meta, side, qty, sellable_ctx=None):
    if meta is None:
        return (False, '交易单位数据缺失')
    if qty is None or qty <= 0:
        return (False, '数量缺失或为 0（必须带真实数量）')
    ctx = sellable_ctx or {}
    if _g(meta, 'market') == 'HK':
        lot = int(_g(meta, 'lot_size') or 0)
        if lot <= 0:
            return (False, '交易单位数据缺失')
        if side == 'BUY':
            if qty % lot != 0:
                return (False, '港股买入须为每手 %d 的整数倍' % lot)
        else:
            holding = ctx.get('holding')
            if holding is not None and qty == holding:
                # 整仓卖出若非整手属碎股卖出，拒绝
                if qty % lot != 0:
                    return (False, '港股碎股卖出拒绝')
            elif qty % lot != 0:
                return (False, '港股卖出须为每手 %d 的整数倍（碎股拒绝）' % lot)
        return (True, None)
    kind, board = _g(meta, 'kind'), _g(meta, 'board')
    if side == 'BUY':
        if kind == 'cb':
            if qty % 10 != 0:
                return (False, '可转债买入须为 10 张整数倍')
        elif board == 'star':
            if qty < 200:
                return (False, '科创板买入不少于 200 股')
        elif board == 'bse':
            if qty < 100:
                return (False, '北交所买入不少于 100 股')
        elif qty % 100 != 0:
            return (False, 'A股买入须为 100 股整手')
        return (True, None)
    # SELL
    holding = ctx.get('holding')
    if holding is not None and qty < holding:
        # 零股部分卖出拒绝：剩余/本次含零股时只许一次性全量
        step = 10 if kind == 'cb' else (1 if board in ('star', 'bse') else 100)
        if step > 1 and qty % step != 0:
            return (False, '零股只许一次性全量卖出')
    return (True, None)

def limit_prices(meta, prev_close):
    pct = params.limit_pct(meta)
    if pct is None or not prev_close:
        return (None, None)
    t = tick_size(meta, prev_close) or 0.01
    up = math.floor(prev_close * (1 + pct) / t + 1e-9) * t
    dn = math.ceil(prev_close * (1 - pct) / t - 1e-9) * t
    return (round(up, 4), round(dn, 4))
