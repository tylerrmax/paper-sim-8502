# -*- coding: utf-8 -*-
"""冻结参数（用户裁定，不得改动）。"""
PARTICIPATION = 0.10
SLIPPAGE_NORMAL = 0.002
SLIPPAGE_HIGH_VOL = 0.004
QUOTE_STALE_SECONDS = 60
INBOX_MAX_TRADING_DAYS = 5
FILL_MODEL_VERSION = 'mf-fill-model-1.0'
PAPER_STRATEGY_VERSION = 'mf-paper-1.0'
# A股费用组合费率
A_FEE_BUY_RATE = 0.00025
A_FEE_SELL_RATE = 0.00125
A_FEE_MIN = 5.0
# 港股费用综合
HK_FEE_BUY_RATE = 0.00108
HK_FEE_SELL_RATE = 0.00208
HK_FEE_MIN = 50.0
HK_ANOMALY_PCT = 0.30
TICK_A_STOCK = 0.01
TICK_A_FUND = 0.001  # ETF / 可转债
# 港股价位表 11 档: (下限含, 上限不含, tick)
HK_TICK_TABLE = [
    (0.01, 0.25, 0.001), (0.25, 0.50, 0.005), (0.50, 10.0, 0.01),
    (10.0, 20.0, 0.02), (20.0, 100.0, 0.05), (100.0, 200.0, 0.10),
    (200.0, 500.0, 0.20), (500.0, 1000.0, 0.50), (1000.0, 2000.0, 1.0),
    (2000.0, 5000.0, 2.0), (5000.0, 9995.0, 5.0),
]
LIMIT_PCT = {'main': 0.10, 'gem': 0.20, 'star': 0.20, 'bse': 0.30, 'hk': None}

def limit_pct(meta):
    kind = meta.get('kind') if isinstance(meta, dict) else meta['kind']
    board = meta.get('board') if isinstance(meta, dict) else meta['board']
    st = meta.get('st_flag') if isinstance(meta, dict) else meta['st_flag']
    if board == 'hk':
        return None
    if kind == 'cb':
        return 0.20
    if kind == 'etf':
        return 0.10
    if st:
        return 0.05
    return LIMIT_PCT.get(board, 0.10)

def fee_for(market, side, amount):
    if market == 'HK':
        rate = HK_FEE_BUY_RATE if side == 'BUY' else HK_FEE_SELL_RATE
        return max(amount * rate, HK_FEE_MIN)
    rate = A_FEE_BUY_RATE if side == 'BUY' else A_FEE_SELL_RATE
    return max(amount * rate, A_FEE_MIN)
