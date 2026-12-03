# -*- coding: utf-8 -*-
import sqlite3
from . import params
from .db import connect

NAMED = [('688305', 'BUY', 40.13, '2026-12-01'), ('002472', 'BUY', 38.31, '2026-11-27'),
         ('002812', 'BUY', 38.95, '2026-11-26')]
NAMED_REASON = '买入数量缺失或为 0（必须带真实数量）'

def seed_from_production(prod_db_path, trial_conn=None):
    conn = trial_conn or connect()
    prod = sqlite3.connect('file:%s?mode=ro' % prod_db_path, uri=True)
    prod.row_factory = sqlite3.Row
    inserted = 0
    rows = prod.execute(
        "SELECT s.date, s.account, s.symbol, s.side, s.price FROM approvals a"
        " JOIN signals s ON s.date=a.date AND s.account=a.account AND s.symbol=a.symbol AND s.side=a.side"
        " WHERE a.decision='skipped'").fetchall()
    items = [(r['date'], r['account'], r['symbol'], r['side'], r['price'], '信号被跳过（skipped）') for r in rows]
    for sym, side, price, d in NAMED:
        r = prod.execute("SELECT date, account, symbol, side, price FROM signals WHERE symbol=? AND side=? AND price=? AND date=?",
                         (sym, side, price, d)).fetchone()
        if r:
            items.append((r['date'], r['account'], r['symbol'], r['side'], r['price'], NAMED_REASON))
    for d, acct, sym, side, price, reason in items:
        key = '%s|%s|%s|%s' % (d, acct, sym, side)
        cur = conn.execute(
            "INSERT OR IGNORE INTO intent_inbox(source_key,account,symbol,side,signal_date,signal_price,block_reason,entered_at,status)"
            " VALUES(?,?,?,?,?,?,?,?, 'OPEN')", (key, acct, sym, side, d, price, reason, d))
        inserted += cur.rowcount
    conn.commit(); prod.close()
    return inserted

def dispose(conn, item_id, action, actor, reason=None, order_params=None):
    r = conn.execute("SELECT * FROM intent_inbox WHERE id=?", (item_id,)).fetchone()
    if not r:
        return {'ok': False, 'reason': '收件箱条目不存在'}
    item = dict(r)
    from datetime import datetime
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if action == 'CLOSED':
        if not reason:
            return {'ok': False, 'reason': 'CLOSED 必须填写 reason'}
        conn.execute("UPDATE intent_inbox SET status='CLOSED', disposition='CLOSED', disposed_by=?, disposed_at=?, note=? WHERE id=?",
                     (actor, now, reason, item_id))
        conn.commit()
        return {'ok': True, 'status': 'CLOSED'}
    if action == 'TO_WATCH':
        conn.execute("UPDATE intent_inbox SET status='TO_WATCH', disposition='TO_WATCH', disposed_by=?, disposed_at=?, note=? WHERE id=?",
                     (actor, now, reason, item_id))
        conn.commit()
        return {'ok': True, 'status': 'TO_WATCH'}
    if action == 'TO_ORDER':
        from .orders import OrderService, GateCtx
        p = dict(order_params or {})
        gate_ctx = p.pop('gate_ctx', None) or GateCtx(now=datetime.now())
        svc = OrderService(conn, gate_ctx)
        res = svc.create_order(account=p.get('account', item['account']), symbol=item['symbol'],
                               side=item['side'], order_type=p.get('order_type', 'LIMIT'),
                               qty=p.get('qty'), limit_price=p.get('limit_price', item['signal_price']),
                               trigger_price=p.get('trigger_price'), trigger_action=p.get('trigger_action'),
                               validity=p.get('validity', 'DAY'), source='SIGNAL', actor=actor)
        if res['ok']:
            conn.execute("UPDATE intent_inbox SET status='TO_ORDER', disposition='TO_ORDER', disposed_by=?, disposed_at=?, result_order_id=? WHERE id=?",
                         (actor, now, res['order_id'], item_id))
            conn.commit()
            return {'ok': True, 'status': 'TO_ORDER', 'order_id': res['order_id']}
        conn.execute("UPDATE intent_inbox SET disposition=?, note=? WHERE id=?",
                     ('环境拦截' if '环境闸' in (res.get('reason') or '') else '建单拒绝', res.get('reason'), item_id))
        conn.commit()
        return {'ok': False, 'status': item['status'], 'reason': res.get('reason'), 'order_id': res.get('order_id')}
    return {'ok': False, 'reason': '未知处置 %s' % action}

def expire_sweep(conn, trading_days_elapsed):
    if trading_days_elapsed < params.INBOX_MAX_TRADING_DAYS:
        return 0
    cur = conn.execute("UPDATE intent_inbox SET status='EXPIRED_CLOSED', disposition='EXPIRED_CLOSED', disposed_by='system' WHERE status='OPEN'")
    conn.commit()
    return cur.rowcount
