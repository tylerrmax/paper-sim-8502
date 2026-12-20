# -*- coding: utf-8 -*-
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from . import instruments, params, queries
from .db import TERMINAL, get_meta, log_event

@dataclass
class GateCtx:
    # D2-UI-07 R4：默认值 fail-closed——未显式由实测 regime 供值时一律禁开，
    # 不得「缺失=允许」。正式路径（live_cycle regime 正式路径、app
    # _make_gate_ctx）均显式传值，允许时显式 True，不依赖本默认值。
    env_allows_buy: bool = False
    circuit_breaker: bool = False
    stop_broken: set = field(default_factory=set)
    high_vol: set = field(default_factory=set)
    now: datetime = None
    today: str = None

def _gc(gate_ctx, name, default=None):
    if gate_ctx is None:
        return default
    if isinstance(gate_ctx, dict):
        return gate_ctx.get(name, default)
    return getattr(gate_ctx, name, default)

class OrderService:
    def __init__(self, conn, gate_ctx=None):
        self.conn = conn
        self.gate_ctx = gate_ctx or GateCtx()

    def _now(self):
        n = _gc(self.gate_ctx, 'now') or datetime.now()
        return n
    def _today(self):
        return _gc(self.gate_ctx, 'today') or self._now().strftime('%Y-%m-%d')
    def _ts(self):
        return self._now().strftime('%Y-%m-%d %H:%M:%S')

    def _insert(self, status, kw, reason=None):
        oid = 'PO-' + uuid.uuid4().hex[:16]
        now = self._ts()
        self.conn.execute(
            "INSERT INTO paper_orders(order_id,account,symbol,market,side,order_type,limit_price,trigger_price,trigger_action,qty,filled_qty,status,validity,expire_date,source,chain_id,candidate_id,research_id,decision_id,basis_grade,fill_model_version,terminal_reason,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, kw['account'], kw['symbol'], kw['market'], kw['side'], kw['order_type'],
             kw.get('limit_price'), kw.get('trigger_price'), kw.get('trigger_action'), kw.get('qty'),
             status, kw.get('validity') or 'DAY', kw.get('expire_date'), kw.get('source') or 'MANUAL',
             kw.get('chain_id'), kw.get('candidate_id'), kw.get('research_id'), kw.get('decision_id'),
             kw.get('basis_grade'), params.FILL_MODEL_VERSION, reason, now, now))
        return oid

    def _reject(self, kw, reason, actor, to_inbox=False):
        oid = self._insert('REJECTED', kw, reason=reason)
        log_event(self.conn, oid, 'REJECTED', None, 'REJECTED', actor, reason, ts=self._ts())
        if to_inbox:
            key = '%s|%s|%s|%s' % (self._today(), kw['account'], kw['symbol'], kw['side'])
            self.conn.execute(
                "INSERT OR IGNORE INTO intent_inbox(source_key,account,symbol,side,signal_date,signal_price,block_reason,entered_at,status)"
                " VALUES(?,?,?,?,?,?,?,?, 'OPEN')",
                (key, kw['account'], kw['symbol'], kw['side'], self._today(),
                 kw.get('limit_price') or kw.get('trigger_price'), reason, self._today()))
        self.conn.commit()
        return {'ok': False, 'order_id': oid, 'status': 'REJECTED', 'reason': reason}

    def _gate_reason(self, kw):
        if kw['side'] != 'BUY':
            return None
        if not _gc(self.gate_ctx, 'env_allows_buy', False):
            return '环境闸禁开：禁止新开仓'
        if kw['symbol'] in (_gc(self.gate_ctx, 'stop_broken', set()) or set()):
            return '破母板止损：禁止买入'
        if _gc(self.gate_ctx, 'circuit_breaker', False):
            return '熔断：单日跌幅触发停手'
        return None

    def create_order(self, account, symbol, side, order_type, qty, limit_price=None,
                     trigger_price=None, trigger_action=None, validity='DAY', expire_date=None,
                     source='MANUAL', chain_id=None, candidate_id=None, research_id=None,
                     decision_id=None, basis_grade=None, actor='user', market=None):
        meta = get_meta(self.conn, symbol)
        mkt = market or (meta['market'] if meta else None)
        if account == 'sim_crypto':
            mkt = 'CRYPTO'
        kw = dict(account=account, symbol=symbol, side=side, order_type=order_type, qty=qty,
                  limit_price=limit_price, trigger_price=trigger_price, trigger_action=trigger_action,
                  validity=validity, expire_date=expire_date, source=source, chain_id=chain_id,
                  candidate_id=candidate_id, research_id=research_id, decision_id=decision_id,
                  basis_grade=basis_grade, market=mkt or 'A')
        if mkt == 'CRYPTO' or account == 'sim_crypto':
            return self._reject(kw, '加密账户/市场不在模型交易范围', actor)
        if meta is None:
            return self._reject(kw, '交易单位数据缺失', actor)
        if qty is None or qty <= 0:
            return self._reject(kw, '买入数量缺失或为 0（必须带真实数量）' if side == 'BUY' else '数量缺失或为 0', actor)
        for px, label in ((limit_price, '限价'), (trigger_price, '触发价')):
            if px is not None and not instruments.price_on_tick(meta, px):
                return self._reject(kw, '%s未对齐最小价位' % label, actor)
        ctx = {}
        if side == 'SELL':
            ctx = {'holding': queries.position_qty(self.conn, account, symbol)}
        ok, reason = instruments.validate_qty(meta, side, qty, ctx)
        if not ok:
            return self._reject(kw, reason, actor)
        if side == 'SELL':
            sellable = queries.sellable_qty(self.conn, account, symbol, self._today())
            if qty > sellable + 1e-9:
                return self._reject(kw, '可卖量不足（T+1）: 需 %s 可卖 %s' % (qty, sellable), actor)
        if side == 'BUY':
            px = limit_price or trigger_price
            if px:
                est_fee = params.fee_for(mkt, 'BUY', qty * px)
                if qty * px + est_fee > queries.available_cash(self.conn, account) + 1e-9:
                    return self._reject(kw, '资金不足（含冻结与费用估算）', actor)
        greason = self._gate_reason(kw)
        if greason:
            return self._reject(kw, greason, actor, to_inbox=True)
        status = 'PENDING' if order_type == 'COND' else 'OPEN'
        oid = self._insert(status, kw)
        log_event(self.conn, oid, 'CREATED', None, status, actor, None, ts=self._ts())
        self.conn.commit()
        return {'ok': True, 'order_id': oid, 'status': status, 'reason': None}

    def _get(self, order_id):
        r = self.conn.execute("SELECT * FROM paper_orders WHERE order_id=?", (order_id,)).fetchone()
        return dict(r) if r else None

    def cancel_order(self, order_id, actor='user', reason=None):
        o = self._get(order_id)
        if not o:
            return {'ok': False, 'order_id': order_id, 'reason': '撤单失败：订单不存在'}
        if o['status'] in TERMINAL:
            log_event(self.conn, order_id, 'CANCEL_FAILED', o['status'], o['status'], actor,
                      '撤单失败：订单已终态 %s' % o['status'], ts=self._ts())
            self.conn.commit()
            return {'ok': False, 'order_id': order_id, 'status': o['status'],
                    'reason': '撤单失败：订单已终态 %s' % o['status']}
        self.conn.execute("UPDATE paper_orders SET status='CANCELLED', terminal_reason=?, updated_at=? WHERE order_id=?",
                          (reason or 'cancelled', self._ts(), order_id))
        log_event(self.conn, order_id, 'CANCELLED', o['status'], 'CANCELLED', actor, reason, ts=self._ts())
        self.conn.commit()
        return {'ok': True, 'order_id': order_id, 'status': 'CANCELLED', 'reason': reason}

    def amend_order(self, order_id, new_qty=None, new_limit_price=None, actor='user'):
        o = self._get(order_id)
        if not o or o['status'] in TERMINAL:
            return {'ok': False, 'order_id': order_id, 'reason': '改单失败：订单不存在或已终态'}
        filled = o['filled_qty'] or 0
        tgt_qty = new_qty if new_qty is not None else o['qty']
        if tgt_qty < filled - 1e-9:
            log_event(self.conn, order_id, 'AMEND_REJECTED', o['status'], o['status'], actor, '新数量小于已成交量', ts=self._ts())
            self.conn.commit()
            return {'ok': False, 'order_id': order_id, 'status': o['status'], 'reason': '新数量小于已成交量'}
        loosening = (tgt_qty > o['qty']) or (new_limit_price is not None and o['side'] == 'BUY' and o['limit_price'] is not None and new_limit_price > o['limit_price']) or (new_limit_price is not None and o['side'] == 'SELL' and o['limit_price'] is not None and new_limit_price < o['limit_price'])
        if loosening and o['side'] == 'BUY':
            greason = self._gate_reason({'side': 'BUY', 'symbol': o['symbol']})
            if greason:
                log_event(self.conn, order_id, 'AMEND_REJECTED', o['status'], o['status'], actor, greason, ts=self._ts())
                self.conn.commit()
                return {'ok': False, 'order_id': order_id, 'status': o['status'], 'reason': greason}
            meta = get_meta(self.conn, o['symbol'])
            if meta:
                ok, reason = instruments.validate_qty(meta, o['side'], tgt_qty, {})
                if not ok:
                    log_event(self.conn, order_id, 'AMEND_REJECTED', o['status'], o['status'], actor, reason, ts=self._ts())
                    self.conn.commit()
                    return {'ok': False, 'order_id': order_id, 'status': o['status'], 'reason': reason}
        self.conn.execute("UPDATE paper_orders SET qty=?, limit_price=?, updated_at=? WHERE order_id=?",
                          (tgt_qty, new_limit_price if new_limit_price is not None else o['limit_price'], self._ts(), order_id))
        log_event(self.conn, order_id, 'AMENDED', o['status'], o['status'], actor,
                  'qty=%s limit=%s' % (tgt_qty, new_limit_price), ts=self._ts())
        self.conn.commit()
        return {'ok': True, 'order_id': order_id, 'status': o['status'], 'reason': None}

    def expire_orders(self, today):
        out = []
        for r in self.conn.execute("SELECT * FROM paper_orders WHERE status IN ('PENDING','OPEN','PARTIAL')"):
            o = dict(r)
            created = (o['created_at'] or '')[:10]
            due = False; reason = None
            if o['validity'] == 'GTD':
                if o['expire_date'] and o['expire_date'] <= today:
                    due = True
            else:
                if created and created <= today:
                    due = True
            if not due:
                continue
            if o['status'] == 'PENDING':
                reason = 'expired_untriggered'
            elif (o['filled_qty'] or 0) > 0:
                reason = 'partial_expired'
            else:
                reason = 'zero_fill'
            self.conn.execute("UPDATE paper_orders SET status='EXPIRED', terminal_reason=?, updated_at=? WHERE order_id=?",
                              (reason, self._ts(), o['order_id']))
            log_event(self.conn, o['order_id'], 'EXPIRED', o['status'], 'EXPIRED', 'system', reason, ts=self._ts())
            out.append({'order_id': o['order_id'], 'status': 'EXPIRED', 'reason': reason})
        self.conn.commit()
        return out
