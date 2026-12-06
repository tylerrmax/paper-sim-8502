# -*- coding: utf-8 -*-
"""16 个口径函数。派生量唯一实现：available_cash / frozen_funds /
sellable_qty / frozen_qty —— orders/engine 只许复用此处，禁止第二实现。"""
import json
from . import ledger, params
from .db import TERMINAL

# ---------- 派生量（唯一实现） ----------
def frozen_funds(conn, account):
    total = 0.0
    for r in conn.execute("SELECT side, qty, filled_qty, limit_price, trigger_price FROM paper_orders WHERE account=? AND status IN ('PENDING','OPEN','PARTIAL')", (account,)):
        if r[0] != 'BUY':
            continue
        px = r[3] or r[4] or 0
        total += max((r[1] or 0) - (r[2] or 0), 0) * px
    return total

def frozen_qty(conn, account, symbol, side=None):
    q = "SELECT COALESCE(SUM(qty - filled_qty),0) FROM paper_orders WHERE account=? AND symbol=? AND status IN ('PENDING','OPEN','PARTIAL')"
    args = [account, symbol]
    if side:
        q += " AND side=?"; args.append(side)
    return conn.execute(q, args).fetchone()[0] or 0.0

def available_cash(conn, account):
    return ledger.principal(conn, account) + ledger.cash_flow(conn, account) - frozen_funds(conn, account)

def position_qty(conn, account, symbol):
    r = conn.execute("SELECT qty FROM positions WHERE account=? AND symbol=?", (account, symbol)).fetchone()
    return r[0] if r else 0.0

def sellable_qty(conn, account, symbol, today=None, exclude_order_id=None):
    total = position_qty(conn, account, symbol)
    bought_today = 0.0
    if today:
        r = conn.execute("SELECT COALESCE(SUM(qty),0) FROM fills WHERE account=? AND symbol=? AND side='BUY' AND date=?", (account, symbol, today)).fetchone()
        bought_today = r[0] or 0.0
    frozen = frozen_qty(conn, account, symbol, 'SELL')
    if exclude_order_id:
        r = conn.execute("SELECT COALESCE(SUM(qty-filled_qty),0) FROM paper_orders WHERE order_id=? AND side='SELL'", (exclude_order_id,)).fetchone()
        frozen -= (r[0] or 0.0)
    return max(total - bought_today - frozen, 0.0)

def _meta(source='trial_db'):
    return {'source': source, 'granularity': 'L1'}

def _delegate(fn_name, *a, **kw):
    """J-FIX-8 查询侧透传（F-4 候选树）：内层结果的键合并至
    顶层，页面 _rows/_val 可直接取到 rows/counts 等键；同名键
    取序——available/reason 透传内层（内层胜），meta 外层胜
    （包装元信息），data 键硬性保留并指向内层 dict 本身
    （01 页三计数经 data.counts 读取，删之即静默无数据）。
    内层抛异常时维持原失败形状。"""
    try:
        from market_first.terminal import queries as tq
        fn = getattr(tq, fn_name)
        inner = fn(*a, **kw)
    except Exception as e:
        return {'available': False, 'reason': str(e), 'data': None, 'meta': _meta('terminal.queries')}
    if not isinstance(inner, dict):
        return {'available': True, 'data': inner, 'meta': _meta('terminal.queries')}
    out = dict(inner)
    out['data'] = inner
    out['meta'] = _meta('terminal.queries')
    out.setdefault('available', True)
    return out

# ---------- 16 口径 ----------
def Q_STATUS_GLOBAL(conn, gate, gate_ctx=None):
    markets = {}
    for m in ('A', 'HK'):
        ok, reason = gate.gate_allows(m) if gate else (True, None)
        age = gate.last_age.get(m) if gate else None
        markets[m] = {'state': gate.state.get(m, 'LIVE') if gate else 'LIVE', 'allows': ok, 'reason': reason,
                      'quote_ts': gate.last_quote_ts.get(m) if gate else None,
                      'stale_seconds': age,
                      'stale_threshold_s': params.QUOTE_STALE_SECONDS,
                      'linkage': 'normal' if ok else 'submit_disabled+matching_halted'}
    open_orders = conn.execute("SELECT COUNT(*) FROM paper_orders WHERE status IN ('PENDING','OPEN','PARTIAL')").fetchone()[0]
    ledger_asof = conn.execute("SELECT MAX(date) FROM fills").fetchone()[0]
    try:
        daily_report_asof = conn.execute("SELECT MAX(date) FROM daily_report").fetchone()[0]
    except Exception:  # noqa: BLE001 - 无 daily_report 表的老口径库如实缺失
        daily_report_asof = None
    halted = conn.execute("SELECT COUNT(*) FROM paper_orders WHERE matching_halted=1").fetchone()[0]
    out = {'available': True, 'markets': markets, 'open_orders': open_orders,
           'fill_model_version': params.FILL_MODEL_VERSION, 'ledger_asof': ledger_asof,
           'daily_report_asof': daily_report_asof,
           'data_sources': {'markets_total': 2,
                            'markets_abnormal': sum(1 for v in markets.values() if v['state'] != 'LIVE'),
                            'orders_matching_halted': halted},
           'gate_linkage': 'halted' if halted or any(not v['allows'] for v in markets.values()) else 'open',
           'meta': _meta()}
    if gate_ctx is not None:
        out['env_allows_buy'] = gate_ctx.env_allows_buy
        out['circuit_breaker'] = gate_ctx.circuit_breaker
    return out

def Q_MKT_OVERVIEW(conn, gate=None):
    return Q_STATUS_GLOBAL(conn, gate)

def Q_HOME_COUNTS(conn=None, gate=None):
    r = _delegate('home_overview')
    if not r['available']:
        return {'available': False, 'reason': r['reason'], 'meta': _meta('terminal.queries')}
    return r

def Q_RISK_ALERTS(conn, gate=None):
    alerts = []
    for r in conn.execute("SELECT order_id, symbol, terminal_reason FROM paper_orders WHERE status='REJECTED'"):
        alerts.append({'kind': 'gate_reject', 'order_id': r[0], 'symbol': r[1], 'reason': r[2]})
    for r in conn.execute("SELECT order_id, symbol, halt_reason FROM paper_orders WHERE matching_halted=1"):
        alerts.append({'kind': 'matching_halted', 'order_id': r[0], 'symbol': r[1], 'reason': r[2]})
    # 「破止损仍持仓」不在此判定：无可靠判据（审计 MT2-04 已清理原空转占位循环）。
    return {'available': True, 'alerts': alerts, 'count': len(alerts), 'meta': _meta()}

def Q_TODO(conn=None):
    return _delegate('home_overview')

def Q_ACCT_SUMMARY(conn, account, quotes=None):
    avail = available_cash(conn, account)
    frozen = frozen_funds(conn, account)
    mv = 0.0; missing = False
    for r in conn.execute("SELECT symbol, qty, last_price FROM positions WHERE account=?", (account,)):
        px = None
        if quotes and r[0] in quotes:
            px = quotes[r[0]]
        if px is None:
            missing = True; px = r[2]
        mv += r[1] * px
    cash = ledger.principal(conn, account) + ledger.cash_flow(conn, account)
    return {'available': True, 'account': account, 'cash': cash, 'available_cash': avail,
            'frozen': frozen, 'position_value': None if missing and quotes is not None else mv,
            'total_assets': (avail + frozen + mv) if not (missing and quotes is not None) else None,
            'meta': _meta()}

def Q_POSITIONS(conn, account, quotes=None, today=None):
    if today is None:
        # 兜底才读服务器时钟；调用方（下单层/验收/回放）应注入与 GateCtx 同源的 today，
        # 保证 T+1 口径与下单层同源同值（包内时间注入纪律，见 quotes.py）。
        from datetime import date as _date
        today = _date.today().isoformat()
    rows = []
    for r in conn.execute("SELECT symbol, qty, avg_cost, last_price FROM positions WHERE account=?", (account,)):
        px = (quotes or {}).get(r[0], r[3])
        sellable = sellable_qty(conn, account, r[0], today=today)
        frozen = frozen_qty(conn, account, r[0], 'SELL')
        rows.append({'symbol': r[0], 'qty': r[1], 'avg_cost': r[2], 'last_price': px,
                     'market_value': r[1] * px,
                     'sellable': sellable,
                     'frozen': frozen,
                     't1_locked': max(r[1] - sellable - frozen, 0.0)})
    return {'available': True, 'positions': rows, 'meta': _meta()}

def Q_ORDERS(conn, filters=None):
    f = filters or {}
    sql = "SELECT * FROM paper_orders WHERE 1=1"; args = []
    for k in ('account', 'symbol', 'status', 'side'):
        if f.get(k):
            sql += " AND %s=?" % k; args.append(f[k])
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY created_at, order_id", args)]
    return {'available': True, 'orders': rows, 'count': len(rows), 'meta': _meta()}

def Q_ORDER_DETAIL(conn, order_id):
    r = conn.execute("SELECT * FROM paper_orders WHERE order_id=?", (order_id,)).fetchone()
    if not r:
        return {'available': False, 'reason': '订单不存在', 'meta': _meta()}
    ev = [dict(x) for x in conn.execute("SELECT * FROM paper_order_events WHERE order_id=? ORDER BY id", (order_id,))]
    fills = [dict(x) for x in conn.execute("SELECT * FROM fills WHERE order_id=? ORDER BY id", (order_id,))]
    return {'available': True, 'order': dict(r), 'events': ev, 'fills': fills, 'meta': _meta()}

def Q_FILLS(conn, filters=None):
    f = filters or {}
    sql = "SELECT * FROM fills WHERE 1=1"; args = []
    for k in ('account', 'symbol', 'side', 'order_id'):
        if f.get(k):
            sql += " AND %s=?" % k; args.append(f[k])
    rows = []
    fee_total = 0.0
    for r in conn.execute(sql + " ORDER BY id", args):
        d = dict(r); d['granularity'] = 'L1'; rows.append(d)
        fee_total += d.get('fee') or 0
    # fee_total 为只读汇总（页面成交页底部此前恒缺失，查验 F-4）；
    # 滑点合计不产出：滑点只烘进成交价、fills 无滑点字段，
    # 反推即造数，保持页面缺失呈现。
    return {'available': True, 'fills': rows, 'count': len(rows),
            'fee_total': round(fee_total, 4), 'meta': _meta()}

def Q_INBOX(conn):
    rows = [dict(r) for r in conn.execute("SELECT * FROM intent_inbox ORDER BY id")]
    return {'available': True, 'items': rows, 'count': len(rows), 'meta': _meta()}

def Q_DISCOVERY(conn=None):
    return _delegate('discovery_center')

def Q_SCREEN(conn=None):
    return _delegate('candidate_pool')

def Q_RESEARCH(conn=None, chain_id=None):
    if chain_id:
        return _delegate('dossier', chain_id)
    return _delegate('validation_board')

def _stats(rows):
    sells = [r for r in rows if r['side'] == 'SELL']
    wins = [r for r in sells if (r['pnl'] or 0) > 0]
    return {'fills': len(rows), 'round_trips': len(sells),
            'win_rate': (len(wins) / len(sells)) if sells else None,
            'expectancy': (sum((r['pnl'] or 0) for r in sells) / len(sells)) if sells else None,
            'fees_total': sum(r['fee'] for r in rows)}

def Q_REVIEW(conn, account):
    paper, signal, incidents = [], [], 0
    for r in conn.execute("SELECT * FROM fills WHERE account=?", (account,)):
        d = dict(r)
        # 双判据（07 册 §3.1 定版）：① = order_id 非空 AND strategy_version 以 mf-paper- 开头；
        # ② = order_id 为空 AND strategy_version 非 mf-paper-*；两者不一致判数据事故、隔离不计入。
        has_order = bool(d.get('order_id'))
        ver_paper = str(d.get('strategy_version') or '').startswith('mf-paper-')
        if has_order and ver_paper:
            paper.append(d)
        elif not has_order and not ver_paper:
            signal.append(d)
        else:
            incidents += 1
    return {'available': True, 'paper': _stats(paper), 'signal_level': _stats(signal),
            'data_incident': incidents, 'meta': _meta()}

def Q_CHAIN_TRACE(conn, any_id):
    out = {'available': True, 'key': any_id, 'meta': _meta()}
    order = conn.execute("SELECT * FROM paper_orders WHERE order_id=? OR chain_id=? OR candidate_id=? OR research_id=? OR decision_id=?",
                         (any_id,)*5).fetchone()
    if order:
        o = dict(order); out['order'] = o
        out['fills'] = [dict(r) for r in conn.execute("SELECT * FROM fills WHERE order_id=?", (o['order_id'],))]
        out['position_key'] = '%s:%s' % (o['account'], o['symbol'])
        out['candidate_id'] = o.get('candidate_id'); out['research_id'] = o.get('research_id'); out['decision_id'] = o.get('decision_id')
        return out
    r = _delegate('chain_view', any_id)
    out['terminal'] = r
    return out
