# -*- coding: utf-8 -*-
"""报价/分钟线抽象 + 闸门。时间一律注入，不读真实时钟。"""
from . import params
from .db import TERMINAL

class ScriptedFeed:
    def __init__(self, bars=None):
        self.bars = bars or {}
    def bar_at(self, symbol, idx):
        lst = self.bars.get(symbol)
        if not lst or idx is None or idx >= len(lst):
            return None
        return lst[idx]
    def set_bars(self, symbol, bars):
        self.bars[symbol] = bars

class QuoteGate:
    def __init__(self, conn=None):
        self.conn = conn
        self.state = {}       # market -> LIVE/STALE/DOWN/HALTED/RECOVERING
        self._succ = {}
        self._fail = {}
        self.last_quote_ts = {}   # market -> 最近一次观测到的报价时点（原样）
        self.last_age = {}        # market -> 最近一次观测的报价年龄（秒）
        self.last_obs = {}        # market -> 最近一次观测时点（原样）
    def _set_halt(self, market, action, reason, ts):
        if self.conn is not None:
            self.conn.execute("INSERT INTO gate_events(ts,market,action,reason) VALUES(?,?,?,?)",
                              (ts, market, action, reason))
            if action == 'HALT':
                self.conn.execute("UPDATE paper_orders SET matching_halted=1, halt_reason=? WHERE market=? AND status NOT IN ('FILLED','CANCELLED','REJECTED','EXPIRED')",
                                  (reason, market))
            else:
                self.conn.execute("UPDATE paper_orders SET matching_halted=0, halt_reason=NULL WHERE market=?", (market,))
            self.conn.commit()
    def _transition(self, market, new_state, reason, ts):
        old = self.state.get(market, 'LIVE')
        self.state[market] = new_state
        if new_state in ('STALE', 'DOWN', 'HALTED') and old not in ('STALE', 'DOWN', 'HALTED'):
            self._set_halt(market, 'HALT', reason or new_state, ts)
        elif new_state == 'LIVE' and old in ('STALE', 'DOWN', 'HALTED', 'RECOVERING'):
            self._set_halt(market, 'RESUME', reason or 'recovered', ts)
    def observe_success(self, market, quote_ts, now):
        # quote_ts/now: epoch seconds 或 ISO 字符串差值由调用方给秒差时用 age 字段
        age = None
        if isinstance(quote_ts, (int, float)) and isinstance(now, (int, float)):
            age = now - quote_ts
        self.last_quote_ts[market] = quote_ts
        self.last_age[market] = age
        self.last_obs[market] = now
        if age is not None and age > params.QUOTE_STALE_SECONDS:
            self._fail[market] = self._fail.get(market, 0)
            self._succ[market] = 0
            self._transition(market, 'STALE', 'quote_age_%ss' % int(age), str(now))
            return self.state[market]
        self._fail[market] = 0
        self._succ[market] = self._succ.get(market, 0) + 1
        cur = self.state.get(market, 'LIVE')
        if cur in ('STALE', 'DOWN', 'HALTED', 'RECOVERING'):
            if self._succ[market] >= 2:
                self._transition(market, 'LIVE', 'recovered', str(now))
            else:
                self.state[market] = 'RECOVERING'
        else:
            self.state[market] = 'LIVE'
        return self.state[market]
    def observe_failure(self, market):
        self._succ[market] = 0
        self._fail[market] = self._fail.get(market, 0) + 1
        if self._fail[market] >= 3:
            self._transition(market, 'DOWN', 'consecutive_failures_%d' % self._fail[market], None)
        return self.state.get(market, 'LIVE')
    def halt(self, market, reason, ts=None):
        self._transition(market, 'HALTED', reason, ts)
    def gate_allows(self, market):
        st = self.state.get(market, 'LIVE')
        if st == 'LIVE':
            return (True, None)
        return (False, '行情闸门 %s' % st)
