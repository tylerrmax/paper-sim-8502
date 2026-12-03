# -*- coding: utf-8 -*-
"""账本复算。口径：positions 由 fills 全量复算（DELETE+INSERT 该账户行），
avg_cost 含买入费用分摊（买入成本 = qty*price + fee，按均价法结转卖出）；
与生产 engine/sim.py 的 Lot 均价语义及 pipeline.py 期末 positions 写入
（qty / 加权 avg_cost / last_price / market_value）等价。
账户现金 = principal + cash_flow(fills)；principal 优先读
daily_report 首行由 nav/(1+ret_total) 反推，取不到时用配置口径
sim_a/sim_hk=100000、sim_crypto=20000，再取不到默认 100000。
初始资金口径以试用库自身数据自洽为准。"""
PRINCIPALS = {'sim_a': 100000.0, 'sim_hk': 100000.0, 'sim_crypto': 20000.0}

def principal(conn, account):
    try:
        r = conn.execute("SELECT nav, ret_total FROM daily_report WHERE account=? AND symbol='TOTAL' ORDER BY date ASC LIMIT 1", (account,)).fetchone()
        if r and r[1] is not None and (1 + r[1]) != 0:
            return round(r[0] / (1 + r[1]), 2)
    except Exception:
        pass
    return PRINCIPALS.get(account, 100000.0)

def cash_flow(conn, account):
    total = 0.0
    for r in conn.execute("SELECT side, qty, price, fee FROM fills WHERE account=?", (account,)):
        amt = r[0] and (r[1] * r[2])
        if r[0] == 'BUY':
            total -= (r[1] * r[2] + r[3])
        else:
            total += (r[1] * r[2] - r[3])
    return total

def recompute_positions(conn, account):
    agg = {}
    for r in conn.execute("SELECT symbol, side, qty, price, fee FROM fills WHERE account=? ORDER BY id", (account,)):
        sym, side, qty, price, fee = r
        a = agg.setdefault(sym, {'qty': 0.0, 'cost': 0.0, 'last': price})
        a['last'] = price
        if side == 'BUY':
            a['cost'] += qty * price + fee
            a['qty'] += qty
        else:
            if a['qty'] > 1e-9:
                avg = a['cost'] / a['qty']
                a['cost'] -= avg * min(qty, a['qty'])
            a['qty'] -= qty
            if a['qty'] < 1e-9:
                a['qty'] = 0.0; a['cost'] = 0.0
    conn.execute("DELETE FROM positions WHERE account=?", (account,))
    for sym, a in agg.items():
        if a['qty'] > 1e-9:
            avg = a['cost'] / a['qty']
            conn.execute("INSERT INTO positions(account,symbol,qty,avg_cost,last_price,market_value) VALUES(?,?,?,?,?,?)",
                         (account, sym, a['qty'], round(avg, 6), a['last'], round(a['qty'] * a['last'], 2)))
    conn.commit()
    return agg
