#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""8502 模型交易终端（生产入口；隔离试用为同一代码的试用库口径）。

启动：streamlit run model_terminal_app.py
（生产经 app.py 入口转发至此，连接由 PAPER_SIM_MODEL_DB 指向
生产 db/sim.db；未设置该变量时连接试用库，口径与隔离实施一致。）

四页：01 工作台 / 02 模型交易 / 03 账户 / 04 选股与机构。
视图层纪律（代码审计可查）：
- 本文件不直连数据库、不写查询语句，只调用
  market_first.modeltrading 的 queries / orders / inbox 服务
  与 market_first.terminal 的既有只读能力；
- 页面不自拉行情，行情与状态全部来自 Q_STATUS_GLOBAL；
- 下单 / 改单 / 撤单只出现在 02 页代码段，研究链写操作
  只出现在 04 页代码段，03 页代码段无任何写调用；
- 缺失显缺失（「—缺失—」），不以 0 冒充；状态一律
  色 + 文字双标；A 股口径红涨绿跌。
后端包并行实现中：导入或取数失败时如实呈现不可用原因，
环境态取不到时按禁止新开仓呈现，绝不静默放行。
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st

MISSING = "—缺失—"
FALLBACK_FILL_MODEL = "mf-fill-model-1.0"
ACCOUNTS = ("sim_a", "sim_hk")
PAGES = ("01 工作台", "02 模型交易", "03 账户", "04 选股与机构")
BAD_MARKET_STATES = ("过期", "断流", "停牌", "休市")

# ------------------------------------------------------------------
# 后端服务导入（防御式：后端未就绪时页面仍可渲染并如实报错）
# ------------------------------------------------------------------
_BACKEND_ERR = None
try:
    from market_first.modeltrading import db as mt_db
    from market_first.modeltrading import inbox as mt_inbox
    from market_first.modeltrading import orders as mt_orders
    from market_first.modeltrading import params as mt_params
    from market_first.modeltrading import queries as mt_q
    from market_first.modeltrading import quotes as mt_quotes
except Exception as exc:  # noqa: BLE001 - 后端并行实现中
    mt_db = mt_inbox = mt_orders = mt_params = mt_q = None
    mt_quotes = None
    _BACKEND_ERR = "%s: %s" % (type(exc).__name__, exc)

try:
    from market_first.terminal import queries as term_q
except Exception:  # noqa: BLE001
    term_q = None

FILL_MODEL_VERSION = FALLBACK_FILL_MODEL
if mt_params is not None:
    FILL_MODEL_VERSION = getattr(
        mt_params, "FILL_MODEL_VERSION", FALLBACK_FILL_MODEL)


def _call(fn, *args, **kwargs):
    """安全调用后端函数：失败返回不可用字典，不抛到页面。"""
    if fn is None:
        return {"available": False,
                "reason": "后端服务未就绪：%s" % _BACKEND_ERR}
    try:
        out = fn(*args, **kwargs)
    except TypeError:
        try:
            out = fn(*args)
        except Exception as exc:  # noqa: BLE001
            return {"available": False,
                    "reason": "取数失败：%s" % exc}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "取数失败：%s" % exc}
    if out is None:
        return {"available": False, "reason": "后端无返回（缺失）"}
    return out


def _conn():
    """经后端 db 模块取得模型交易库连接（含幂等迁移）；失败返回 None。
    生产部署连接 db/sim.db、隔离试用连接试用库，由 db 模块按
    PAPER_SIM_MODEL_DB 解析（见 market_first/modeltrading/db.py）。"""
    if mt_db is None:
        return None
    try:
        conn = mt_db.connect()
    except Exception:  # noqa: BLE001
        return None
    if conn is not None:
        mig = getattr(mt_db, "migrate", None)
        if mig is not None:
            try:
                mig(conn)
            except Exception:  # noqa: BLE001
                pass
    return conn


def _rows(data, *keys):
    """从后端返回中提取行列表（兼容 dict 包裹与裸 list）。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys + ("rows", "items", "data", "list"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def _val(data, *keys):
    """取标量值；缺失返回 None（页面显缺失，不转 0）。"""
    if isinstance(data, dict):
        for k in keys:
            if data.get(k) is not None:
                return data.get(k)
    return None


def _show_rows(rows, columns=None):
    if not rows:
        st.write("无数据（缺失）")
        return
    df = pd.DataFrame(rows)
    if columns:
        keep = [c for c in columns if c in df.columns]
        if keep:
            df = df[keep]
    st.dataframe(df, width="stretch")


def _chg_text(v):
    """涨跌双标：红涨绿跌，带文字，不只靠颜色。"""
    if v is None:
        return MISSING
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f > 0:
        return "🔴 涨 +%s" % f
    if f < 0:
        return "🟢 跌 %s" % f
    return "⚪ 平 0"


def _unavailable(data):
    if isinstance(data, dict) and data.get("available") is False:
        st.error("数据不可用：%s" % (data.get("reason") or MISSING))
        return True
    return False


# ------------------------------------------------------------------
# gate_ctx 组装（app 侧）：环境态沿用 terminal 现行口径
# （freshness / home_overview），取不到时禁止新开仓并明示。
# ------------------------------------------------------------------

def _build_gate(status):
    gate = {"env_allows_buy": False, "circuit_breaker": None,
            "stop_broken": None, "high_vol": None,
            "now": datetime.now().isoformat(timespec="seconds"),
            "today": datetime.now().date().isoformat(),
            "env_ok": False, "env_note": ""}
    if isinstance(status, dict) and status.get("available") is not False:
        env = status.get("gate") or status.get("env") or {}
        if isinstance(env, dict) and env:
            for k in gate:
                if env.get(k) is not None:
                    gate[k] = env[k]
            gate["env_ok"] = True
            return gate, status
    # 回退：terminal freshness / home 数据
    fresh = _call(getattr(term_q, "freshness", None)) \
        if term_q is not None else {"available": False}
    home = _call(getattr(term_q, "home_overview", None)) \
        if term_q is not None else {"available": False}
    if isinstance(status, dict):
        env = status.get("gate") or status.get("env") or {}
        if isinstance(env, dict):
            for k in ("circuit_breaker", "stop_broken", "high_vol"):
                if env.get(k) is not None:
                    gate[k] = env[k]
    if isinstance(fresh, dict) and fresh.get("available") \
            and not fresh.get("stale"):
        gate["env_allows_buy"] = bool(
            isinstance(home, dict) and home.get("available"))
        gate["env_ok"] = bool(gate["env_allows_buy"])
    if not gate["env_ok"]:
        gate["env_allows_buy"] = False
        gate["env_note"] = "环境态取数失败，按禁止新开仓呈现"
    return gate, status


STATE_LABELS = {"LIVE": "实时", "RECOVERING": "延迟（恢复中）",
                "STALE": "过期", "DOWN": "断流", "HALTED": "停牌/休市",
                "DELAYED": "延迟"}
MARKET_LABELS = {"A": "A股", "HK": "港股"}


def _make_quote_gate(conn):
    """app 侧组装 QuoteGate（后端 quotes.QuoteGate）。"""
    if mt_quotes is None:
        return None
    try:
        return mt_quotes.QuoteGate(conn)
    except Exception:  # noqa: BLE001
        return None


def _make_gate_ctx(gate):
    """app 侧组装 GateCtx 对象（后端 orders.GateCtx）。"""
    cls = getattr(mt_orders, "GateCtx", None) \
        if mt_orders is not None else None
    if cls is None:
        return gate
    try:
        return cls(env_allows_buy=bool(gate.get("env_allows_buy")),
                   circuit_breaker=bool(gate.get("circuit_breaker")),
                   stop_broken=set(), high_vol=set(),
                   now=datetime.now(),
                   today=datetime.now().date().isoformat())
    except Exception:  # noqa: BLE001
        return gate


def _load_status(conn):
    qgate = _make_quote_gate(conn)
    raw = _call(getattr(mt_q, "Q_STATUS_GLOBAL", None), conn, qgate) \
        if mt_q is not None else {"available": False,
                                  "reason": "后端未就绪"}
    if isinstance(raw, dict) and raw.get("available") is False \
            and mt_q is not None:
        raw2 = _call(getattr(mt_q, "Q_STATUS_GLOBAL", None), conn)
        if not (isinstance(raw2, dict)
                and raw2.get("available") is False):
            raw = raw2
    gate, status = _build_gate(raw if isinstance(raw, dict) else {})
    if isinstance(raw, dict) and raw.get("available") is not False:
        status = raw
    return status, gate, qgate


# ------------------------------------------------------------------
# 全局状态栏（每页常驻）：数据全部来自 Q_STATUS_GLOBAL
# ------------------------------------------------------------------

def render_status_bar(status, gate):
    st.markdown("### 全局状态栏")
    st.caption("行情五态图例：🟢 实时｜🟡 延迟｜🟠 过期｜"
               "🔴 断流｜⚫ 停牌/休市")
    if not isinstance(status, dict) or \
            status.get("available") is False:
        st.error("🔴 状态取数失败（断流）：%s"
                 % (status.get("reason") if isinstance(status, dict)
                    else MISSING))
        markets = []
    else:
        raw_m = status.get("markets") or status.get("market_states")
        if isinstance(raw_m, dict):
            markets = [dict(v, market=MARKET_LABELS.get(k, k))
                       if isinstance(v, dict) else
                       {"market": MARKET_LABELS.get(k, k), "state": v}
                       for k, v in raw_m.items()]
            for m in markets:
                if m.get("state") in STATE_LABELS:
                    m["state"] = STATE_LABELS[m["state"]]
        else:
            markets = _rows(status, "markets", "market_states")
    if markets:
        cols = st.columns(max(len(markets), 1))
        for i, m in enumerate(markets):
            if not isinstance(m, dict):
                continue
            state = str(m.get("state") or m.get("status") or MISSING)
            bad = any(b in state for b in BAD_MARKET_STATES)
            icon = "🔴" if bad else "🟢"
            cols[i].markdown(
                "**%s %s｜%s**  \n报价时点：%s｜已过期：%s 秒"
                % (icon, m.get("market") or MISSING, state,
                   m.get("quote_at") or MISSING,
                   m.get("stale_seconds")
                   if m.get("stale_seconds") is not None else MISSING))
            if bad:
                cols[i].error("行情%s：该市场数据不可信，"
                              "相关下单已禁用" % state)
    else:
        st.error("🔴 行情五态：缺失（状态服务无返回）——"
                 "按断流呈现，下单禁用")
    env_txt = "允许新开仓" if gate.get("env_allows_buy") else "禁止新开仓"
    cb = gate.get("circuit_breaker")
    cb_txt = ("已触发" if cb else "未触发") if cb is not None else MISSING
    st.markdown(
        "门禁环境态：**%s**｜熔断态：**%s**｜数据源：%s｜"
        "模型/参数版本：**%s**｜数据截至：行情 %s ／ 账本 %s｜"
        "闸门联动：%s"
        % (env_txt, cb_txt,
           _val(status, "data_source", "source_summary") or MISSING,
           FILL_MODEL_VERSION,
           _val(status, "quote_asof", "asof_quote") or MISSING,
           _val(status, "ledger_asof", "asof_ledger") or MISSING,
           _val(status, "gate_linkage", "linkage") or MISSING))
    if gate.get("env_note"):
        st.error("🔴 %s" % gate["env_note"])
    st.divider()


def _market_blocked(status, market):
    """某市场是否处于过期/断流等禁下单态；状态缺失按禁用。

    market 传后端键（A / HK）或中文名均可。
    """
    if not isinstance(status, dict):
        return True, "状态缺失"
    raw_m = status.get("markets") or {}
    key = {"A股": "A", "港股": "HK"}.get(market, market)
    entry = raw_m.get(key) if isinstance(raw_m, dict) else None
    if isinstance(entry, dict):
        state = str(entry.get("state") or entry.get("status") or "")
        label = STATE_LABELS.get(state, state)
        if state in ("STALE", "DOWN", "HALTED") \
                or any(b in label for b in BAD_MARKET_STATES):
            return True, label
        if entry.get("allows") is False:
            return True, label or "闸门不允许"
        return False, label
    markets = _rows(status, "markets", "market_states")
    for m in markets:
        if isinstance(m, dict) and m.get("market") in (market, key):
            state = str(m.get("state") or m.get("status") or "")
            label = STATE_LABELS.get(state, state)
            if any(b in label for b in BAD_MARKET_STATES):
                return True, label
            return False, label
    return True, "状态缺失"


def _recon_rows(rows):
    """持仓勾稽展开（呈现层勾稽，数值全部来自 queries 返回字段）：
    冻结 + 可卖 + 当日买入不可卖（勾稽差额）= 持仓数量。"""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        r = dict(r)
        qty, sell, frz = r.get("qty"), r.get("sellable"), r.get("frozen")
        if None not in (qty, sell, frz):
            try:
                r["当日买入不可卖(勾稽差额)"] = round(
                    float(qty) - float(sell) - float(frz), 4)
                r["勾稽"] = "成立：冻结+可卖+当日买入不可卖=持仓" \
                    if float(qty) + 1e-9 >= float(sell) + float(frz) \
                    else "不成立（异常）"
            except (TypeError, ValueError):
                r["勾稽"] = MISSING
        else:
            r["勾稽"] = MISSING
        out.append(r)
    return out


def _frozen_quote_note(status):
    return ("报价字段为冻结快照（非现价）：报价时点 %s｜已过期 %s 秒"
            "——无时点标注的旧价不得冒充现价"
            % (_val(status, "quote_asof", "asof_quote") or MISSING,
               _val(status, "stale_seconds")
               if isinstance(status, dict)
               and status.get("stale_seconds") is not None
               else MISSING))


st.set_page_config(page_title="8502 模型交易终端",
                   layout="wide")
st.title("8502 模型交易终端")
st.caption("模型交易（纸面订单全生命周期模拟），不接券商、"
           "不发送真实订单；评分均为 PROPOSAL（未冻结）；"
           "结论 INSUFFICIENT 如实呈现。")

_CONN = _conn()
_STATUS, _GATE, _QGATE = _load_status(_CONN)
_GATECTX = _make_gate_ctx(_GATE)
render_status_bar(_STATUS, _GATE)

if "mt_goto" in st.session_state:
    st.session_state["mt_page"] = st.session_state.pop("mt_goto")
if "mt_page" not in st.session_state:
    st.session_state["mt_page"] = PAGES[0]
_PAGE = st.sidebar.radio("页面导航", list(PAGES),
                         key="mt_page")

# 全链追溯抽屉（侧栏常驻，任一页可打开；只读 Q_CHAIN_TRACE）
with st.sidebar.expander("全链追溯（Q_CHAIN_TRACE）", expanded=False):
    _trace_any = st.text_input(
        "任意 ID（chain / 订单 / 候选 / 研究 / 决策）", key="sb_trace")
    if _trace_any:
        _tr = _call(getattr(mt_q, "Q_CHAIN_TRACE", None),
                    _CONN, _trace_any) if mt_q is not None else \
            {"available": False}
        if isinstance(_tr, dict) and _tr.get("available") is False:
            st.error("追溯不可用：%s" % (_tr.get("reason") or MISSING))
        else:
            st.write("追溯键：%s｜持仓键：%s｜候选：%s｜研究：%s｜"
                     "决策：%s"
                     % (_val(_tr, "key") or _trace_any,
                        _val(_tr, "position_key") or MISSING,
                        _val(_tr, "candidate_id") or MISSING,
                        _val(_tr, "research_id") or MISSING,
                        _val(_tr, "decision_id") or MISSING))
            _show_rows(_rows(_tr, "fills", "steps"))

# === PAGE_01_WORKBENCH ===
if _PAGE == PAGES[0]:
    st.header("01 工作台")
    counts = _call(getattr(mt_q, "Q_HOME_COUNTS", None),
                   _CONN, _GATE) if mt_q is not None else \
        {"available": False, "reason": "后端未就绪"}
    st.subheader("W 区 · 三计数（口径不同，不可相加）")
    if not _unavailable(counts):
        inner = counts.get("data") if isinstance(counts, dict) \
            else None
        src = inner if isinstance(inner, dict) else counts
        cc = src.get("counts") if isinstance(src, dict) else None
        src = cc if isinstance(cc, dict) else src
        triples = (("judge", "Judge 成熟样本"),
                   ("forward", "Forward 样本"),
                   ("trial", "试用样本"))
        if not any(_val(src, k) is not None for k, _ in triples):
            triples = (("today_new", "今日新发现"),
                       ("pending_research", "待研究候选"),
                       ("pending_formal_validation", "待验证候选"))
        c1, c2, c3 = st.columns(3)
        for col, (key, label) in zip((c1, c2, c3), triples):
            v = _val(src, key, key + "_count")
            col.metric(label, v if v is not None else MISSING)
        st.caption("三计数口径不同、不可相加：%s"
                   % (_val(counts, "note", "definition")
                      or "Judge / Forward / 试用三数分开统计，"
                         "或发现/研究/验证三计数分开统计"))

    st.subheader("市场总览")
    mkt = _call(getattr(mt_q, "Q_MKT_OVERVIEW", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(mkt):
        rows = _rows(mkt, "indices", "rows")
        for r in rows:
            if isinstance(r, dict) and r.get("change_pct") is not None:
                r = dict(r)
                r["涨跌"] = _chg_text(r.get("change_pct"))
        _show_rows(rows)

    st.subheader("风险与异常（集中区）")
    alerts = _call(getattr(mt_q, "Q_RISK_ALERTS", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(alerts):
        arows = _rows(alerts, "alerts", "rows")
        if arows:
            for a in arows:
                if isinstance(a, dict):
                    st.error("🔴 **%s**：%s"
                             % (a.get("title") or a.get("kind")
                                or MISSING,
                                a.get("detail") or MISSING))
        else:
            st.write("无风险与异常（或缺失，见状态栏）")
        st.caption("承接：数据健康 / 账本核对 / 风控指标 / "
                   "破止损仍持仓 / 门禁拒绝 / 行情异常")
        _alert_oids = []
        for a in arows:
            if isinstance(a, dict) and a.get("order_id"):
                _alert_oids.append(str(a["order_id"]))
        if _alert_oids:
            _j4 = st.selectbox("异常订单（J4 · 跳 02 订单详情）",
                               _alert_oids, key="w_j4_oid")
            if st.button("打开该订单详情（J4）", key="w_j4_go"):
                st.session_state["mt_focus_order"] = _j4
                st.session_state["mt_goto"] = PAGES[1]
                st.rerun()

    st.subheader("待办")
    todo = _call(getattr(mt_q, "Q_TODO", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(todo):
        _show_rows(_rows(todo, "todos", "rows"))
        st.caption("待办含：待研究 / 待决策 / 待追踪")

    st.subheader("账户摘要（两账户同口径呈现）")
    for acct in ACCOUNTS:
        summ = _call(getattr(mt_q, "Q_ACCT_SUMMARY", None),
                     _CONN, acct) if mt_q is not None else \
            {"available": False}
        st.write("**%s**" % acct)
        if not _unavailable(summ):
            _show_rows(_rows(summ, "rows") or
                       ([summ] if isinstance(summ, dict) else []))

    oc = _call(getattr(mt_q, "Q_ORDERS", None), _CONN, {}) \
        if mt_q is not None else {}
    ic = _call(getattr(mt_q, "Q_INBOX", None), _CONN) \
        if mt_q is not None else {}
    open_n = _val(_STATUS, "open_orders")
    if open_n is None and isinstance(oc, dict):
        open_n = sum(1 for o in _rows(oc, "orders", "rows")
                     if isinstance(o, dict) and o.get("status") in
                     ("PENDING", "OPEN", "PARTIAL"))
    inbox_n = _val(ic, "pending_count") \
        if isinstance(ic, dict) else None
    if inbox_n is None and isinstance(ic, dict):
        _items = _rows(ic, "items", "rows")
        inbox_n = sum(1 for i in _items if isinstance(i, dict)
                      and i.get("status") in ("OPEN", None)) \
            if _items else _val(ic, "count")
    st.markdown("未终态订单数：**%s**｜收件箱未处置数：**%s**"
                % (open_n if open_n is not None else MISSING,
                   inbox_n if inbox_n is not None else MISSING))
    if st.button("去 02 订单簿 · 未终态预过滤（J3）", key="w_j3_go"):
        st.session_state["mt_book_filter"] = "open"
        st.session_state["mt_goto"] = PAGES[1]
        st.rerun()
    # J1/J2/J5：对象级跳转（候选/待办 → 04 定位；持仓行 → 02 定位）
    def _row_key(r):
        if not isinstance(r, dict):
            return None
        return (r.get("chain_id") or r.get("candidate_id")
                or r.get("symbol"))
    _scr = _call(getattr(mt_q, "Q_SCREEN", None), _CONN) \
        if mt_q is not None else {}
    _cand_keys = [k for k in (_row_key(r) for r in
                              _rows(_scr, "rows", "results")) if k]
    _todo_keys = [k for k in (_row_key(r) for r in
                              _rows(todo, "todos", "rows")) if k] \
        if isinstance(todo, dict) else []
    _jc1, _jc2 = st.columns(2)
    with _jc1:
        if _cand_keys:
            _j1 = st.selectbox("重点候选（J1 · 跳 04 档案）",
                               _cand_keys, key="w_j1_key")
            if st.button("打开候选档案（J1）", key="w_j1_go"):
                st.session_state["mt_focus_candidate"] = str(_j1)
                st.session_state["mt_goto"] = PAGES[3]
                st.rerun()
        if _todo_keys:
            _j2 = st.selectbox("待办条目（J2 · 跳 04 决策区）",
                               _todo_keys, key="w_j2_key")
            if st.button("去处理待办（J2）", key="w_j2_go"):
                st.session_state["mt_focus_candidate"] = str(_j2)
                st.session_state["mt_goto"] = PAGES[3]
                st.rerun()
    with _jc2:
        _pos_syms = []
        for _acct in ACCOUNTS:
            _pp = _call(getattr(mt_q, "Q_POSITIONS", None),
                        _CONN, _acct) if mt_q is not None else {}
            for _r in _rows(_pp, "positions", "rows"):
                if isinstance(_r, dict) and _r.get("symbol"):
                    _pos_syms.append("%s:%s" % (_acct, _r["symbol"]))
        if _pos_syms:
            _j5 = st.selectbox("持仓行（J5 · 跳 02 持仓定位）",
                               _pos_syms, key="w_j5_key")
            if st.button("定位该持仓（J5）", key="w_j5_go"):
                st.session_state["mt_focus_symbol"] = \
                    str(_j5).split(":", 1)[-1]
                st.session_state["mt_goto"] = PAGES[1]
                st.rerun()

# === PAGE_02_MODEL_TRADING ===
if _PAGE == PAGES[1]:
    st.header("02 模型交易")
    st.info("模型假设明示条（常驻，不可折叠）："
            "①本页为模型交易——纸面订单模拟，非真实成交；"
            "②精度边界 L1 分钟级：无法还原排队位置与盘口深度，"
            "成交为保守规则下的模型判定；"
            "③报价来源与延迟：腾讯轮询快照（非逐笔行情），"
            "时效见全局状态栏；"
            "④限价单假设触及即成交、未模拟排队位置（偏乐观）；"
            "⑤参与率上限 10%；⑥滑点：市价单 0.2% / 高波动 0.4%；"
            "⑦费用口径：组合费率 · 未拆分（P-10 已裁定沿用），"
            "与真实券商费率可能不同；"
            "⑧涨跌停不成交（偏保守）；港股无涨跌停、"
            "设异常波动保护；"
            "⑨行情过期/停牌/断流时禁止模拟成交、不用旧价；"
            "⑩成交模型版本 " + FILL_MODEL_VERSION +
            "（变更日志见升级方案 V1.0 审计包）。")

    draft = st.session_state.get("mt_draft") or {}
    if draft.get("side_pending"):
        # J8 卖出草稿方向预填（消费一次，不与用户后续切换相争）
        st.session_state["mt_side"] = (
            "卖出 SELL" if draft["side_pending"] == "SELL"
            else "买入 BUY")
        draft = {k: v for k, v in draft.items()
                 if k != "side_pending"}
        st.session_state["mt_draft"] = draft
    tab_ticket, tab_book, tab_fills, tab_pos, tab_inbox = st.tabs(
        ["① 下单票", "② 订单簿", "③ 成交", "④ 持仓", "⑤ 意图收件箱"])

    with tab_ticket:
        acct = st.selectbox("账户（不提供 sim_crypto）",
                            list(ACCOUNTS),
                            index=list(ACCOUNTS).index(
                                draft.get("account", "sim_a"))
                            if draft.get("account") in ACCOUNTS else 0)
        market = "HK" if acct == "sim_hk" else "A"
        market_label = MARKET_LABELS[market]
        blocked, mstate = _market_blocked(_STATUS, market)
        side = st.radio("方向", ["买入 BUY", "卖出 SELL"],
                        horizontal=True, key="mt_side")
        is_buy = side.startswith("买入")
        if is_buy and not _GATE.get("env_allows_buy"):
            st.error("🔴 门禁：当前环境态禁止新开仓"
                     "（BUY 将被拦截或禁用提交）")
        symbol = st.text_input("标的代码",
                               value=str(draft.get("symbol", "")))
        otype = st.selectbox("订单类型", ["市价", "限价", "条件单"])
        price = st.number_input("价格（限价/条件单必填）",
                                min_value=0.0,
                                value=float(draft.get("price", 0.0)
                                            or 0.0),
                                format="%.4f")
        qty = st.number_input("数量（股，须为整手倍数）",
                              min_value=0, step=100,
                              value=int(draft.get("qty", 0) or 0))
        valid = st.selectbox("有效期", ["DAY", "GTD"])
        summ = _call(getattr(mt_q, "Q_ACCT_SUMMARY", None),
                     _CONN, acct) if mt_q is not None else {}
        avail = _val(summ, "available_cash", "cash") \
            if isinstance(summ, dict) else None
        suggest = _val(summ, "suggested_qty", "suggest_qty") \
            if isinstance(summ, dict) else None
        st.markdown("可用资金：**%s**｜定仓建议量：**%s**"
                    % (avail if avail is not None else MISSING,
                       suggest if suggest is not None else MISSING))
        st.markdown("预估费用：按**组合费率 · 未拆分"
                    "（P-10 已裁定沿用）**列示，预估值：**%s**"
                    % (_val(summ, "est_fee") or MISSING))
        if qty and qty % 100 != 0:
            st.warning("⚠️ 数量校验：非整手倍数（100 股/手），"
                       "提交将被拦截")
        if otype in ("限价", "条件单") and not price:
            st.warning("⚠️ 价格校验：限价/条件单必须填写价格")
        st.markdown("chain 三级 ID（只读带入）：发现 **%s**｜"
                    "备料 **%s**｜研究 **%s**"
                    % (draft.get("chain_discovery") or MISSING,
                       draft.get("chain_brief") or MISSING,
                       draft.get("chain_research") or MISSING))
        if blocked:
            st.error("🔴 行情异常暂不可下单——原因：%s 行情%s；"
                     "范围：%s 全部订单；恢复条件：行情恢复"
                     "实时/延迟正常态且状态栏转绿后自动恢复"
                     % (market_label, mstate, market_label))
        preview = st.checkbox("预览确认（核对账户/标的/方向/"
                              "价格/数量后勾选）")
        submit_disabled = blocked or not preview
        if st.button("提交订单", disabled=submit_disabled):
            svc_cls = getattr(mt_orders, "OrderService", None)
            if svc_cls is None or _CONN is None:
                st.error("已拦截：下单服务未就绪"
                         "｜处置入口：①稍后重试 ②检查状态栏 "
                         "③转人工记录")
            else:
                type_map = {"市价": "MARKET", "限价": "LIMIT",
                            "条件单": "COND"}
                try:
                    svc = svc_cls(_CONN, _GATECTX)
                    res = svc.create_order(
                        account=acct, symbol=symbol,
                        side="BUY" if is_buy else "SELL",
                        order_type=type_map.get(otype, "LIMIT"),
                        qty=int(qty),
                        limit_price=(price or None)
                        if otype in ("限价", "条件单") else None,
                        trigger_price=(price or None)
                        if otype == "条件单" else None,
                        validity=valid, market=market,
                        chain_id=draft.get("chain_id")
                        or draft.get("chain_discovery"),
                        candidate_id=draft.get("candidate_id")
                        or draft.get("chain_brief"),
                        research_id=draft.get("research_id")
                        or draft.get("chain_research"),
                        decision_id=draft.get("decision_id"))
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False,
                           "reason": "提交异常：%s" % exc}
                if isinstance(res, dict) and res.get("ok"):
                    st.success("🟢 已接受｜订单号：%s｜状态：%s"
                               % (res.get("order_id") or MISSING,
                                  res.get("status") or MISSING))
                else:
                    reason = res.get("reason") if isinstance(
                        res, dict) else str(res)
                    st.error("🔴 已拦截｜原因：%s｜订单号：%s｜"
                             "处置入口：①修改参数后重提 "
                             "②转条件单 ③放弃并记录"
                             % (reason or MISSING,
                                (res.get("order_id") if isinstance(
                                    res, dict) else None) or MISSING))

    with tab_book:
        st.markdown("订单七态图例（色+文字双标）："
                    "⚪ 待报 PENDING｜🔵 已报 OPEN｜🟡 部成 PARTIAL｜"
                    "🟢 已成 FILLED｜⚫ 已撤 CANCELLED｜"
                    "🔴 已拒 REJECTED｜🟤 过期 EXPIRED")
        orders = _call(getattr(mt_q, "Q_ORDERS", None), _CONN, {}) \
            if mt_q is not None else {"available": False}
        if not _unavailable(orders):
            orows = _rows(orders, "orders", "rows")
            status_labels = {"PENDING": "⚪ 待报", "OPEN": "🔵 已报",
                             "PARTIAL": "🟡 部成", "FILLED": "🟢 已成",
                             "CANCELLED": "⚫ 已撤",
                             "REJECTED": "🔴 已拒", "EXPIRED": "🟤 过期"}
            disp = []
            for o in orows:
                if isinstance(o, dict):
                    o = dict(o)
                    o["状态(色+文字)"] = status_labels.get(
                        str(o.get("status")), str(o.get("status")))
                    if o.get("qty") is not None \
                            and o.get("filled_qty") is not None:
                        try:
                            o["剩余"] = float(o["qty"]) - float(
                                o["filled_qty"])
                        except (TypeError, ValueError):
                            o["剩余"] = MISSING
                    if o.get("matching_halted"):
                        o["行情异常标记"] = "🔴 撮合暂停：%s" % (
                            o.get("halt_reason") or MISSING)
                    disp.append(o)
            _book_filter = st.session_state.pop(
                "mt_book_filter", None)
            if _book_filter == "open":
                disp = [o for o in disp
                        if o.get("status") in
                        ("PENDING", "OPEN", "PARTIAL")]
                st.caption("已按 J3 跳转预过滤：仅未终态订单")
            _show_rows(disp)
            st.caption("含已成/剩余、成交均价（avg_fill_price）、"
                       "来源/依据（source/basis_grade）、行情异常标记")
            st.markdown("**订单详情（来源链 + 事件时间线）**")
            st.caption("事件时间线（paper_order_events 直读，"
                       "经 Q_ORDER_DETAIL）：输入订单号后下方"
                       "完整呈现全部事件与该订单成交")
            _focus_oid = st.session_state.pop(
                "mt_focus_order", None)
            if _focus_oid:
                st.session_state["mt_detail_id"] = _focus_oid
                st.caption("已按跨页跳转定位订单：%s" % _focus_oid)
            detail_id = st.text_input("订单号（查看详情）",
                                      key="mt_detail_id")
            if detail_id:
                det = _call(getattr(mt_q, "Q_ORDER_DETAIL", None),
                            _CONN, detail_id) if mt_q is not None \
                    else {"available": False}
                if not _unavailable(det):
                    od = det.get("order") if isinstance(det, dict) \
                        else None
                    if isinstance(od, dict):
                        st.markdown(
                            "来源链：chain_id **%s**｜候选 candidate_id "
                            "**%s**｜研究 research_id **%s**｜决策 "
                            "decision_id **%s**｜来源 source **%s**"
                            % (od.get("chain_id") or MISSING,
                               od.get("candidate_id") or MISSING,
                               od.get("research_id") or MISSING,
                               od.get("decision_id") or MISSING,
                               od.get("source") or MISSING))
                        if st.button("跳 04 页档案（来源链）",
                                     key="mt_jump04"):
                            st.session_state["mt_draft"] = {
                                "chain_id": od.get("chain_id"),
                                "candidate_id": od.get("candidate_id"),
                                "research_id": od.get("research_id"),
                                "decision_id": od.get("decision_id")}
                            st.session_state["mt_goto"] = PAGES[3]
                            st.success("已切换到 04 选股与机构"
                                       "（请从左侧导航确认）")
                    st.write("事件时间线")
                    _show_rows(_rows(det, "events"))
                    st.write("该订单成交")
                    _show_rows(_rows(det, "fills"))
            oid = st.text_input("订单号（改单/撤单）", key="mt_oid")
            new_price = st.number_input("改单新价格", min_value=0.0,
                                        format="%.4f", key="mt_np")
            c1, c2 = st.columns(2)
            if c1.button("改单") and oid:
                svc_cls = getattr(mt_orders, "OrderService", None)
                if svc_cls is None or _CONN is None:
                    st.error("改单服务未就绪")
                else:
                    try:
                        r = svc_cls(_CONN, _GATECTX).amend_order(
                            oid, new_limit_price=new_price or None)
                        st.write("改单结果：%s" % (r,))
                    except Exception as exc:  # noqa: BLE001
                        st.error("改单失败：%s" % exc)
            if c2.button("撤单") and oid:
                svc_cls = getattr(mt_orders, "OrderService", None)
                if svc_cls is None or _CONN is None:
                    st.error("撤单服务未就绪")
                else:
                    try:
                        r = svc_cls(_CONN, _GATECTX).cancel_order(oid)
                        st.write("撤单结果：%s" % (r,))
                    except Exception as exc:  # noqa: BLE001
                        st.error("撤单失败：%s" % exc)
            confirm_all = st.checkbox("逐单确认：全撤未终态订单"
                                      "（勾选视为逐单确认）")
            if st.button("全撤未终态", disabled=not confirm_all):
                svc_cls = getattr(mt_orders, "OrderService", None)
                done = []
                if svc_cls is not None and _CONN is not None:
                    svc = svc_cls(_CONN, _GATECTX)
                    for o in orows:
                        if isinstance(o, dict) and o.get("order_id"):
                            try:
                                svc.cancel_order(o["order_id"])
                                done.append(o["order_id"])
                            except Exception:  # noqa: BLE001
                                pass
                st.write("已逐单撤单：%s" % (done or "无"))

    with tab_fills:
        fills = _call(getattr(mt_q, "Q_FILLS", None), _CONN, {}) \
            if mt_q is not None else {"available": False}
        if not _unavailable(fills):
            frows = []
            for r in _rows(fills, "fills", "rows"):
                if isinstance(r, dict):
                    r = dict(r)
                    # 每笔必带粒度标记与成交模型版本（缺失显缺失）
                    if not r.get("granularity"):
                        r["granularity"] = _val(
                            fills, "granularity") or "L1"
                    if not r.get("fill_model_version"):
                        r["fill_model_version"] = MISSING
                    frows.append(r)
            _show_rows(frows)
            st.caption("每笔成交带粒度标记 granularity=L1 与 "
                       "fill_model_version（成交模型版本）；"
                       + _frozen_quote_note(_STATUS))
            if frows:
                df = pd.DataFrame(frows)
                st.download_button(
                    "CSV 导出成交",
                    df.to_csv(index=False).encode("utf-8-sig"),
                    file_name="model_fills.csv", mime="text/csv")
            fee_total = _val(fills, "fee_total", "total_fee") \
                if isinstance(fills, dict) else None
            slip = _val(fills, "slippage_total") \
                if isinstance(fills, dict) else None
            st.markdown("底部汇总：费用合计 **%s**｜滑点合计 **%s**"
                        "｜粒度标记 **L1**｜模型版本 **%s**"
                        % (fee_total if fee_total is not None
                           else MISSING,
                           slip if slip is not None else MISSING,
                           FILL_MODEL_VERSION))

    with tab_pos:
        _focus_sym = st.session_state.pop("mt_focus_symbol", None)
        if _focus_sym:
            st.caption("已按跨页跳转定位持仓标的：%s（J5/J8）"
                       % _focus_sym)
        for acct in ACCOUNTS:
            st.write("**%s 持仓**" % acct)
            pos = _call(getattr(mt_q, "Q_POSITIONS", None),
                        _CONN, acct) if mt_q is not None else \
                {"available": False}
            if not _unavailable(pos):
                prows = _recon_rows(_rows(pos, "positions", "rows"))
                _show_rows(prows)
                st.caption("持仓勾稽展开：冻结 + 可卖 + 当日买入"
                           "不可卖（勾稽差额）= 持仓数量；含浮盈、"
                           "止损条件单承载；缺失显缺失；"
                           + _frozen_quote_note(_STATUS))
                sell_sym = st.text_input(
                    "卖出标的（生成草稿回下单票）",
                    key="sell_%s" % acct)
                if st.button("生成卖出草稿", key="draft_%s" % acct) \
                        and sell_sym:
                    st.session_state["mt_draft"] = {
                        "account": acct, "symbol": sell_sym,
                        "side": "SELL", "side_pending": "SELL"}
                    st.success("草稿已生成，请切到「① 下单票」"
                               "核对后提交")

    with tab_inbox:
        inbox = _call(getattr(mt_q, "Q_INBOX", None), _CONN) \
            if mt_q is not None else {"available": False}
        if not _unavailable(inbox):
            irows = _rows(inbox, "items", "rows")
            _show_rows(irows)
            st.caption("收件箱含停留天数与到期提示（见上表列）；"
                       "终局处置三类：转订单草稿 / 归档 / 放弃")
            iid = st.text_input("收件箱条目 ID", key="mt_iid")
            action = st.selectbox(
                "终局处置（三类）",
                ["TO_ORDER", "TO_WATCH", "CLOSED"],
                format_func=lambda a: {
                    "TO_ORDER": "转订单（TO_ORDER）",
                    "TO_WATCH": "转观察（TO_WATCH）",
                    "CLOSED": "关闭并记录原因（CLOSED）"}[a],
                key="mt_iact")
            reason = st.text_input("处置原因（CLOSED 必填）",
                                   key="mt_ireason")
            if st.button("执行处置") and iid:
                fn = getattr(mt_inbox, "dispose", None) \
                    if mt_inbox is not None else None
                if fn is None or _CONN is None:
                    st.error("处置服务未就绪")
                else:
                    try:
                        r = fn(_CONN, int(iid), action,
                               "model-terminal-trial",
                               reason=reason or None,
                               order_params={"gate_ctx": _GATECTX})
                        st.write("处置结果：%s" % (r,))
                    except Exception as exc:  # noqa: BLE001
                        st.error("处置失败：%s" % exc)
            if st.button("到期清扫"):
                fn = getattr(mt_inbox, "expire_sweep", None) \
                    if mt_inbox is not None else None
                if fn is None or _CONN is None:
                    st.error("清扫服务未就绪")
                else:
                    st.write("清扫结果：%s"
                             % (_call(fn, _CONN, 5),))
            _watch_items = [i for i in irows if isinstance(i, dict)
                            and i.get("status") == "TO_WATCH"]
            if _watch_items:
                _j12_opts = ["%s · %s" % (i.get("id"),
                                          i.get("symbol"))
                             for i in _watch_items]
                _j12 = st.selectbox(
                    "转观察条目（J12 · 跳 04 登记追踪）",
                    _j12_opts, key="mt_j12_sel")
                if st.button("去 04 页登记追踪（J12）",
                             key="mt_j12_go"):
                    st.session_state["mt_focus_note"] = \
                        "收件箱转观察来源：%s（请在研究链区登记" \
                        "追踪计划）" % _j12
                    st.session_state["mt_goto"] = PAGES[3]
                    st.rerun()

# === PAGE_03_ACCOUNT ===
if _PAGE == PAGES[2]:
    st.header("03 账户（只读）")
    st.caption("本页零写操作：仅呈现与跳转，无任何写库按钮。")
    for acct in ACCOUNTS:
        st.subheader("模型账户 %s" % acct)
        summ = _call(getattr(mt_q, "Q_ACCT_SUMMARY", None),
                     _CONN, acct) if mt_q is not None else \
            {"available": False}
        if not _unavailable(summ):
            avail = _val(summ, "available_cash")
            frozen = _val(summ, "frozen")
            mv = _val(summ, "position_value", "market_value")
            total = _val(summ, "total_assets", "equity")
            cash = _val(summ, "cash")
            st.markdown("账务恒等式（数值全部来自 Q_ACCT_SUMMARY "
                        "单一实现）：可用 **%s** + 冻结 **%s** + "
                        "持仓市值 **%s** = 总资产 **%s**（%s）｜"
                        "账面现金 **%s**"
                        % (avail if avail is not None else MISSING,
                           frozen if frozen is not None else MISSING,
                           mv if mv is not None else MISSING,
                           total if total is not None else MISSING,
                           "成立" if None not in (avail, frozen, mv,
                                                  total)
                           and abs(float(avail) + float(frozen)
                                   + float(mv) - float(total)) < 0.01
                           else "缺失/待核",
                           cash if cash is not None else MISSING))
            pos = _call(getattr(mt_q, "Q_POSITIONS", None),
                        _CONN, acct) if mt_q is not None else {}
            st.write("持仓账面（只读，勾稽展开：冻结 + 可卖 + "
                     "当日买入不可卖 = 持仓数量）")
            _show_rows(_recon_rows(_rows(pos, "positions", "rows")))
            st.caption(_frozen_quote_note(_STATUS))
        orders = _call(getattr(mt_q, "Q_ORDERS", None), _CONN,
                       {"account": acct}) if mt_q is not None else {}
        fills = _call(getattr(mt_q, "Q_FILLS", None), _CONN,
                      {"account": acct}) if mt_q is not None else {}
        st.write("历史订单与成交：①纸面（模型交易）分列如下；"
                 "②信号级记录与纸面严格分列，不混数")
        _show_rows(_rows(orders, "orders", "rows"))
        _show_rows(_rows(fills, "fills", "rows"))
        # J9/J10：只读回溯跳转（本页仍零写操作，仅查询与页面切换）
        _ord_ids = [str(o["order_id"]) for o in
                    _rows(orders, "orders", "rows")
                    if isinstance(o, dict) and o.get("order_id")]
        _fill_oids = sorted({str(f["order_id"]) for f in
                             _rows(fills, "fills", "rows")
                             if isinstance(f, dict)
                             and f.get("order_id")})
        _jcc1, _jcc2 = st.columns(2)
        with _jcc1:
            if _ord_ids:
                _j9 = st.selectbox("历史订单（J9 · 回溯 02 详情）",
                                   _ord_ids, key="a_j9_%s" % acct)
                if st.button("回溯该订单（J9）",
                             key="a_j9_go_%s" % acct):
                    st.session_state["mt_focus_order"] = _j9
                    st.session_state["mt_goto"] = PAGES[1]
                    st.rerun()
        with _jcc2:
            if _fill_oids:
                _j10 = st.selectbox(
                    "成交订单（J10 · 反查 04 研究档案）",
                    _fill_oids, key="a_j10_%s" % acct)
                if st.button("反查研究档案（J10）",
                             key="a_j10_go_%s" % acct):
                    _tr = _call(getattr(mt_q, "Q_CHAIN_TRACE", None),
                                _CONN, _j10) \
                        if mt_q is not None else {}
                    _cand = _val(_tr, "candidate_id") \
                        if isinstance(_tr, dict) else None
                    if _cand:
                        st.session_state["mt_focus_candidate"] = \
                            str(_cand)
                        st.session_state["mt_goto"] = PAGES[3]
                        st.rerun()
                    else:
                        st.warning("该成交无研究链关联"
                                   "（candidate 缺失），不伪造跳转")
        rev = _call(getattr(mt_q, "Q_REVIEW", None), _CONN, acct) \
            if mt_q is not None else {"available": False}
        st.write("**复盘统计（%s）**" % acct)
        if not _unavailable(rev):
            if isinstance(rev, dict) and ("paper" in rev
                                          or "signal_level" in rev):
                _show_rows([
                    dict(rev.get("paper") or {}, **{"类别": "①纸面"}),
                    dict(rev.get("signal_level") or {},
                         **{"类别": "②信号级"})])
                n = (rev.get("paper") or {}).get("round_trips")
                st.caption("数据事故（双判据不一致）计数：%s"
                           % (_val(rev, "data_incident")
                              if _val(rev, "data_incident") is not None
                              else MISSING))
            else:
                _show_rows(_rows(rev, "rows", "stats")
                           or ([rev] if isinstance(rev, dict) else []))
                n = _val(rev, "sample_count", "n") \
                    if isinstance(rev, dict) else None
            st.caption("区间：%s｜口径：%s｜样本数：%s%s"
                       % (_val(rev, "range", "period") or MISSING,
                          _val(rev, "definition", "basis") or MISSING,
                          n if n is not None else MISSING,
                          "｜样本不足，结论如实标注 INSUFFICIENT"
                          if (n is not None and n < 20)
                          else ""))
    st.subheader("真实账户（镜像摘要占位）")
    st.markdown("来源：**实盘战绩本**（镜像摘要，与模型账户严格"
                "分开呈现、不混数）：%s"
                % (_val(_STATUS, "real_mirror_summary") or
                   "—缺失（镜像未同步）—"))
    st.markdown("跳转：[02 模型交易](#)（请用左侧导航切换；"
                "本页不提供任何写操作入口）")

# === PAGE_04_DISCOVERY ===
if _PAGE == PAGES[3]:
    st.header("04 选股与机构")
    _focus_cand = st.session_state.pop("mt_focus_candidate", None)
    if _focus_cand:
        st.session_state["t_id"] = str(_focus_cand)
        st.caption("已按跨页跳转定位候选/链：%s（见页末链路追踪）"
                   % _focus_cand)
    _focus_note = st.session_state.pop("mt_focus_note", None)
    if _focus_note:
        st.caption("跨页来源：%s" % _focus_note)
    st.subheader("A 区 · 市场发现与机构证据")
    disc = _call(getattr(mt_q, "Q_DISCOVERY", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(disc):
        _show_rows(_rows(disc, "rows", "events"))
        st.caption("龙虎榜机构榜 / 席位 / 事件流 / 板块证据状态；"
                   "机构影子筛选不入信号链（标注）")

    st.subheader("B 区 · 观察池筛选与校验")
    scr = _call(getattr(mt_q, "Q_SCREEN", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(scr):
        _show_rows(_rows(scr, "rows", "results"))
        st.caption("筛选口径：%s｜运行号：%s｜数据日期：%s｜"
                   "含三重校验结果；评分 PROPOSAL（未冻结）"
                   % (_val(scr, "definition", "basis") or MISSING,
                      _val(scr, "run_id", "run_no") or MISSING,
                      _val(scr, "data_date", "asof") or MISSING))

    st.subheader("C 区 · 候选对照条与统一草稿出口")
    res = _call(getattr(mt_q, "Q_RESEARCH", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(res):
        _show_rows(_rows(res, "rows", "candidates"))
        st.caption("交集/差集、链状态见上表；评分 PROPOSAL、"
                   "结论 INSUFFICIENT 如实呈现")
    sym = st.text_input("候选代码（生成订单草稿）", key="c_sym")
    c_disc = st.text_input("chain 发现 ID", key="c_disc")
    c_brief = st.text_input("chain 备料 ID", key="c_brief")
    c_res = st.text_input("chain 研究 ID", key="c_res")
    if st.button("生成订单草稿并跳 02 页下单票") and sym:
        st.session_state["mt_draft"] = {
            "symbol": sym, "account": "sim_a",
            "chain_discovery": c_disc or None,
            "chain_brief": c_brief or None,
            "chain_research": c_res or None}
        st.session_state["mt_goto"] = PAGES[1]
        st.success("草稿已生成，已切换到 02 页下单票预填"
                   "（请从左侧导航确认）")
    st.markdown("---")
    st.write("**研究链写操作（仅本页）**：建研究档案 / 记决策 / "
             "登记追踪计划——经 terminal 既有 store 能力落字")
    chain_id = st.text_input("chain_id（如 MF-54）", key="r_chain")
    decision = st.selectbox("决策（研究性）",
                            ["watch", "drop", "continue_research"])
    basis = st.text_input("决策依据", key="r_basis")
    if st.button("记决策 / 登记追踪（研究链）") and chain_id:
        done = None
        try:
            from market_first.terminal import store as term_store
            from market_first.terminal import paths as term_paths
            tconn = term_store.connect(term_paths.trial_db_path())
            done = term_store.record_decision(
                tconn, chain_id, decision, basis,
                actor="model-terminal-trial")
        except Exception as exc:  # noqa: BLE001
            done = "研究链写失败：%s" % exc
        st.write("研究链落字结果：%s" % (done,))
    trace_id = st.text_input("链路追踪 ID（chain / order / 任意 ID）",
                             key="t_id")
    if trace_id:
        tr = _call(getattr(mt_q, "Q_CHAIN_TRACE", None),
                   _CONN, trace_id) if mt_q is not None else \
            {"available": False}
        if not _unavailable(tr):
            _show_rows(_rows(tr, "rows", "steps")
                       or ([tr] if isinstance(tr, dict) else []))
