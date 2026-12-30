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
- 数据资产异常按六态呈现（terminal.datastate）：尚未生成 /
  缺失 / 已过期 / 损坏 / 上游不可用分开说明，单区块降级
  不拖垮整页；判定只读，资产全 READY 时呈现与原行为一致。
- 数据资产远端拉取（2026-12-06 入口接线批）：在任何页面
  读数之前、每会话只调一次 cloudpull.ensure_data()，结果
  在全局状态栏以「远端拉取」行如实呈现；拉取只负责把
  私有仓 bundle 落位本地 trial_runtime，判定与消费口径
  （datastate 六态、queries）不变，拉取失败不阻塞渲染、
  不改变任何门禁/下单语义。
后端包并行实现中：导入或取数失败时如实呈现不可用原因，
环境态取不到时按禁止新开仓呈现，绝不静默放行。
"""
from __future__ import annotations

import json
import os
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

try:
    from market_first.terminal import datastate as term_ds
except Exception:  # noqa: BLE001
    term_ds = None

try:
    from market_first.terminal import cloudpull as term_pull
except Exception:  # noqa: BLE001
    term_pull = None

try:
    from market_first.terminal import research_screen as term_rs
except Exception:  # noqa: BLE001
    term_rs = None

try:
    from market_first.terminal import store as term_store
except Exception:  # noqa: BLE001
    term_store = None

_ASSETS = {}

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
    """从后端返回中提取行列表（兼容 dict 包裹与裸 list）。

    双形态兼容（展示线唯一解包点，查验 B-1）：除顶层键外，
    还下钻 delegate 包装形态 {available, data: 内层dict} 与
    Q_CHAIN_TRACE 的 terminal 包装，在内层按同一组键查找。
    J-FIX-8 若在查询侧改为透传形态，顶层键直接命中、本函数
    行为不变——两侧修复不叠加，整合时只对账、不双改。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys + ("rows", "items", "data", "list"):
            v = data.get(k)
            if isinstance(v, list):
                return v
            if k == "data" and isinstance(v, dict):
                inner = _rows(v, *keys)
                if inner:
                    return inner
        term = data.get("terminal")
        if isinstance(term, dict):
            inner = _rows(term, *keys)
            if inner:
                return inner
    return []


def _unwrap(data):
    """取 delegate 包装的内层载荷 dict（无包装时原样返回）；
    与 _rows 同为 B-1 消费侧解包点，供标量字段读取下钻。"""
    cur = data
    for _ in range(3):
        if not isinstance(cur, dict):
            return cur
        nxt = cur.get("data")
        if not isinstance(nxt, dict):
            nxt = cur.get("terminal")
        if not isinstance(nxt, dict):
            return cur
        cur = nxt
    return cur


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


def _asset_status(key):
    """取某数据资产的六态判定（判定层不可用时返回 None）。"""
    if term_ds is None:
        return None
    try:
        return (_ASSETS or {}).get(key)
    except Exception:  # noqa: BLE001
        return None


_NOTICED = set()


def _asset_notice(*keys):
    """渲染给定资产中非 READY 的状态提示（色+文字双标）；
    同一资产在同一轮渲染中只完整提示一次（后续区块由
    _unavailable 留状态短标，避免整页重复刷屏）。有任一
    非 READY 被渲染返回 True；判定层不可用或资产全 READY
    时不渲染、返回 False（页面行为与无状态层时一致）。"""
    shown = False
    for key in keys:
        if key in _NOTICED:
            continue
        status = _asset_status(key)
        if status is None or status.ok:
            continue
        _NOTICED.add(key)
        if status.state in (term_ds.STALE, term_ds.NOT_GENERATED):
            st.warning(status.notice())
        else:
            st.error(status.notice())
        shown = True
    return shown


def _unavailable(data, assets=()):
    if isinstance(data, dict) and data.get("available") is False:
        # 区块取数失败时优先按数据资产六态呈现（区分尚未生成/
        # 缺失/已过期/损坏/上游不可用），不再笼统报「取数失败」；
        # 相关资产全 READY 时保留原通用原因（真实查询错误）。
        if assets:
            bad = [k for k in assets
                   if _asset_status(k) is not None
                   and not _asset_status(k).ok]
            if bad:
                if _asset_notice(*assets):
                    return True
                st.error("数据不可用：%s（完整说明见本页上方"
                         "资产状态提示）"
                         % _asset_status(bad[0]).headline())
                return True
        st.error("数据不可用：%s" % (data.get("reason") or MISSING))
        return True
    # delegate 包装形态下外层 available=True 不透传内层结论：
    # 以内层 available/reason 为准呈现原因（查验 B-1 / F-3），
    # 页面不再只显 —缺失— 而吞掉「试用运行器尚未运行」等原因。
    if isinstance(data, dict):
        wrappers = [data.get("data")]
        term = data.get("terminal")
        if isinstance(term, dict):
            wrappers.append(term)
            wrappers.append(term.get("data"))
        for inner in wrappers:
            if isinstance(inner, dict) \
                    and inner.get("available") is False:
                st.error("数据不可用：%s"
                         % (inner.get("reason") or MISSING))
                return True
    return False


# ------------------------------------------------------------------
# gate_ctx 组装（app 侧）：环境态来源优先级——
# ① 状态服务自供 gate/env（其 GateCtx 由实测 regime 构造）；
# ② 服务器侧实测 regime（engine.regime 正式路径，与执行侧
#    pipeline / live cycle 同源：自动计算 + 母板 B31 对账）；
# ③ 无实测来源 → fail-closed：按禁止新开仓呈现并显式标注
#    未知/不可用，绝不假绿（D2-UI-07）。
# 数据新鲜度（terminal freshness）只说明发现数据的新旧，
# 不构成开仓许可，禁止由其推导 env_allows_buy。
# ------------------------------------------------------------------

def _measured_env():
    """服务器侧实测环境态（engine.regime.load_market_env）。

    以应用的模型库连接（生产口径即 db/sim.db，含 market_data
    指数 bars）做自动计算并与母板 B31 对账；regime 模块自身
    fail-closed：对账不一致/任一侧缺失/数据过期 → degraded。
    返回 (env, allows_new_position)；模块不可用、调用异常或
    返回无 state 时返回 (None, False)——调用方按未知处理。
    本函数只读，不写任何库。"""
    try:
        from engine import regime as _regime
    except Exception:  # noqa: BLE001 - 取不到实测来源按未知
        return None, False
    try:
        env = _regime.load_market_env(con=_CONN)
        if not isinstance(env, dict) or not env.get("state"):
            return None, False
        return env, bool(_regime.allows_new_position(env))
    except Exception:  # noqa: BLE001 - 实测失败按未知，不放行
        return None, False


def _build_gate(status):
    gate = {"env_allows_buy": False, "circuit_breaker": None,
            "stop_broken": None, "high_vol": None,
            "now": datetime.now().isoformat(timespec="seconds"),
            "today": datetime.now().date().isoformat(),
            "env_ok": False, "env_note": "",
            "env_state": None, "env_source": None}
    if isinstance(status, dict) and status.get("available") is not False:
        env = status.get("gate") or status.get("env") or {}
        if isinstance(env, dict) and env:
            for k in gate:
                if env.get(k) is not None:
                    gate[k] = env[k]
            gate["env_ok"] = True
            gate["env_source"] = "status"
            return gate, status
    # 回退：状态服务未供 gate —— 只认服务器侧实测 regime，
    # 不再以 freshness / home 可用性推导开仓许可（D2-UI-07：
    # 旧回退在数据新鲜时推导出「允许新开仓」假绿，与 regime
    # 实测 blocked_new 矛盾，且同喂状态栏与 GateCtx 两处）。
    if isinstance(status, dict):
        env = status.get("gate") or status.get("env") or {}
        if isinstance(env, dict):
            for k in ("circuit_breaker", "stop_broken", "high_vol"):
                if env.get(k) is not None:
                    gate[k] = env[k]
    env, allows = _measured_env()
    gate["env_state"] = (env or {}).get("state")
    if env is not None and gate["env_state"] != "degraded":
        # 实测确定态（attack / cautious / blocked_new）：以实测为准
        gate["env_allows_buy"] = bool(allows)
        gate["env_ok"] = True
        gate["env_source"] = "regime"
    elif env is not None:
        # degraded：实测来源在，但对账不一致/缺失/数据过期
        gate["env_allows_buy"] = False
        gate["env_ok"] = False
        gate["env_source"] = "regime"
        gate["env_note"] = "环境态数据不可用（%s），按禁止新开仓呈现" \
            % (env.get("degraded_reason") or "安全降级")
    else:
        gate["env_allows_buy"] = False
        gate["env_ok"] = False
        gate["env_note"] = "环境态未知（无实测来源），按禁止新开仓呈现"
    return gate, status


def _env_state_text(gate):
    """状态栏环境态文案：允许只在实测/服务口径确定允许时出现；
    确定禁止显「禁止新开仓」；未知/不可用显式标注并注明按
    禁止呈现，绝不以「允许」字样冒充（D2-UI-07）。"""
    if gate.get("env_allows_buy"):
        return "允许新开仓"
    if gate.get("env_ok"):
        return "禁止新开仓"
    if gate.get("env_state") == "degraded":
        return "不可用（按禁止新开仓呈现）"
    return "未知（按禁止新开仓呈现）"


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

def _quote_observed(m):
    """该市场是否有真实行情观测输入：报价时点存在才算已观测。

    网页进程内 QuoteGate 从未被喂数时，state 是构造默认 LIVE、
    quote_ts 为空——无据默认态不得呈现为「实时」（查验 F-1）。
    只用于呈现判定，不参与任何门禁/下单逻辑。"""
    return isinstance(m, dict) and (
        m.get("quote_ts") is not None or m.get("quote_at") is not None)


def _data_source_notice(status):
    """数据来源身份呈现（J-FIX-15 展示线落实）：明示当前进程实际
    读的是哪一份模型交易库。env 未设时后端默认回退仓库内试用
    副本、该副本可能陈旧——须明示来源与日期，不得与读生产库
    呈现无差异（查验 F-6 / R-A4）。只读呈现：不改 A2 默认落点、
    不改任何读取路径。"""
    if mt_db is None:
        return None
    env_path = os.environ.get("PAPER_SIM_MODEL_DB")
    try:
        path = str(mt_db.TRIAL_DB)
    except Exception:  # noqa: BLE001
        path = None
    mtime = None
    if path:
        try:
            mtime = datetime.fromtimestamp(
                os.path.getmtime(path)).isoformat(timespec="seconds")
        except OSError:
            mtime = None
    dates = "日报截至 %s｜账本末笔成交 %s" % (
        (_val(status, "daily_report_asof")
         if isinstance(status, dict) else None) or MISSING,
        (_val(status, "ledger_asof")
         if isinstance(status, dict) else None) or MISSING)
    if env_path:
        return ("info",
                "数据来源：模型交易库（环境变量指定）｜%s" % dates,
                "路径：%s｜文件更新 %s"
                % (path or MISSING, mtime or MISSING))
    return ("warning",
            "⚠️ 数据来源：仓库内试用副本——此副本可能陈旧，"
            "勿与生产库混同｜%s" % dates,
            "默认回退（未设置 PAPER_SIM_MODEL_DB）｜路径：%s｜"
            "文件更新 %s" % (path or MISSING, mtime or MISSING))


def _build_info():
    """构建标识（build_info.json，同步脚本推送时写入）：commit +
    built_at。文件不存在（如本地未同步副本）时返回 None——页面
    如实显缺失，不猜测版本（2026-12-03 Cloud 验收缺项之一：
    页面无版本可核）。"""
    try:
        import json
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "build_info.json")
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("commit"):
            return d
    except Exception:  # noqa: BLE001
        pass
    return None


def render_status_bar(status, gate):
    st.markdown("### 全局状态栏")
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
            observed = _quote_observed(m)
            if not observed and not bad:
                # 无观测输入：默认态不冒充实时态（只改呈现，
                # 门禁与下单禁用逻辑不在此处、保持不变）
                icon = "⚪"
                disp_state = "未观测（无行情输入）"
            else:
                icon = "🔴" if bad else "🟢"
                disp_state = state
            cols[i].markdown(
                "**%s %s｜%s**  \n报价时点：%s｜已过期：%s 秒"
                % (icon, m.get("market") or MISSING, disp_state,
                   m.get("quote_ts") or m.get("quote_at") or MISSING,
                   m.get("stale_seconds")
                   if m.get("stale_seconds") is not None else MISSING))
            if bad:
                cols[i].error("行情%s：该市场数据不可信，"
                              "相关下单已禁用" % state)
    else:
        st.error("🔴 行情五态：缺失（状态服务无返回）——"
                 "按断流呈现，下单禁用")
    env_txt = _env_state_text(gate)
    cb = gate.get("circuit_breaker")
    if cb is None:
        # 网页进程无独立熔断观测输入；页面下单实际经 _GATECTX
        # （None 按未触发构造下单口径），呈现与该有效口径一致
        # 并注明来源，不再只显缺失（查验 F-4）。仅改呈现文字，
        # GateCtx 构造与下单逻辑零改动。
        cb_txt = "未触发"
    else:
        cb_txt = "已触发" if cb else "未触发"
    ds = status.get("data_sources") if isinstance(status, dict) \
        else None
    if isinstance(ds, dict):
        # 后端实际产出键名为 data_sources（汇总 dict），页面此前
        # 读单数 data_source 恒缺失（查验 F-4）：按汇总字段呈现
        ds_txt = "市场 %s 个（异常 %s）｜撮合暂停订单 %s" % (
            ds.get("markets_total")
            if ds.get("markets_total") is not None else MISSING,
            ds.get("markets_abnormal")
            if ds.get("markets_abnormal") is not None else MISSING,
            ds.get("orders_matching_halted")
            if ds.get("orders_matching_halted") is not None
            else MISSING)
    else:
        ds_txt = _val(status, "data_source", "source_summary") \
            or MISSING
    bi = _build_info()
    bi_txt = ("%s（%s）" % (str(bi["commit"])[:12],
                            bi.get("built_at") or MISSING)) \
        if bi else MISSING
    # 券商终端版式（2026-12-30）：紧凑汇总栏——短标签＋数字，
    # 环境态用色块＋短标签；行情/账本截至已在行情格与数据来源
    # 行呈现，此处只留日报截至。
    _env_chip = {
        "允许新开仓": "🟢 允许新开仓",
        "禁止新开仓": "🔴 禁止新开仓",
        "不可用（按禁止新开仓呈现）": "🟡 不可用·禁开",
        "未知（按禁止新开仓呈现）": "🟡 未知·禁开",
    }.get(env_txt, env_txt)
    st.markdown(
        "环境：**%s**｜熔断：**%s**｜%s｜日报截至 %s｜闸门：%s"
        % (_env_chip, cb_txt, ds_txt,
           _val(status, "daily_report_asof") or MISSING,
           _val(status, "gate_linkage", "linkage") or MISSING))
    # 状态栏技术细节（模型/参数版本、构建版本、数据源路
    # 径、拉取仓/分支/前缀/凭证/内容摘要）统一收进下方
    # 「详情」折叠，默认不展开；默认视图只留数字/清单/
    # 状态/动作（2026-12-29 去文字堆叠）。
    _details = ["行情五态图例：🟢 实时｜🟡 延迟｜🟠 过期｜"
                "🔴 断流｜⚫ 停牌/休市｜⚪ 未观测（无行情输入）",
                "模型/参数版本：%s｜构建版本：%s"
                % (FILL_MODEL_VERSION, bi_txt)]
    notice = _data_source_notice(status)
    if notice is not None:
        if notice[0] == "warning":
            st.warning(notice[1])
        else:
            st.caption(notice[1])
        if len(notice) > 2 and notice[2]:
            _details.append(notice[2])
    if gate.get("env_note"):
        st.error("🔴 %s" % gate["env_note"])
    pull = globals().get("_PULL")
    if isinstance(pull, dict) and pull.get("status"):
        # 远端拉取行短式（2026-12-06 接线批，2026-12-29
        # 去文字堆叠）：常驻状态 + 交付 ID；detail 只在有
        # 实值时跟行（失败原因不藏）；仓/分支/前缀/凭证
        # 在位/内容摘要/拉取时刻收进「详情」。token 值绝
        # 不出现；色 + 文字双标，失败态如实红标、空态/
        # 无凭证黄标，不冒充已拉取。
        pstatus = pull["status"]
        _pdetail = pull.get("detail") or MISSING
        pline = "远端拉取：**%s**" % pstatus
        if _pdetail != MISSING:
            pline += "｜%s" % _pdetail
        # 交付身份（2026-12-06 正式池修复批）：只读已落位
        # provenance/交付清单的实读值（datastate
        # .delivery_identity，两源一致才给出），便于页面上
        # 直接核对本次落位是哪一代交付；缺失/冲突如实显
        # 缺失，不以 prev 代当前代、不新增任何读取通道。
        _ident = None
        if term_ds is not None:
            try:
                _ident = term_ds.delivery_identity()
            except Exception:  # noqa: BLE001
                _ident = None
        _did = (_ident or {}).get("delivery_id") or MISSING
        _dig = (_ident or {}).get("content_digest") or MISSING
        if _dig != MISSING and len(str(_dig)) > 16:
            _dig = str(_dig)[:16] + "…"
        pline += "｜交付：%s" % _did
        _details.append(
            "远端拉取详情：拉取时刻：%s｜仓：%s｜分支：%s｜"
            "前缀：%s｜凭证在位：%s｜内容摘要：%s"
            % (pull.get("at") or MISSING,
               pull.get("repo") or MISSING,
               pull.get("branch") or MISSING,
               pull.get("prefix") or MISSING,
               "是" if pull.get("token_present") else "否",
               _dig))
        if pstatus in ("FETCH_FAILED", "REJECTED", "TORN_NO_PREV"):
            st.error("🔴 " + pline)
        elif pstatus in ("NO_CREDENTIALS", "REMOTE_MISSING"):
            st.warning("🟡 " + pline)
        else:
            st.markdown("🟢 " + pline)
    with st.expander("详情", expanded=False):
        for _d in _details:
            st.caption(_d)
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


# ------------------------------------------------------------------
# 远端拉取接线（2026-12-06 入口接线批，用户单独批准实施）：
# 会话级单次守卫 + 状态呈现材料。拉取本体在 cloudpull 层，
# 本层只负责「何时调、调几次、结果如何如实呈现」。
# ------------------------------------------------------------------

_PULL_SESSION_KEY = "mt_cloud_pull"


def _pull_config_echo():
    """拉取配置的无值回显：仓 slug / 分支 / 前缀 / 凭证是否
    在位（布尔）。token 值只判在位、绝不取值进呈现与日志；
    解析失败或无凭证时返回全缺失，呈现层如实显缺失。"""
    echo = {"repo": None, "branch": None, "prefix": None,
            "token_present": False}
    if term_pull is None:
        return echo
    try:
        cfg = term_pull.resolve_config()
    except Exception:  # noqa: BLE001
        return echo
    if not cfg:
        return echo
    echo["repo"] = cfg.get("data_repo")
    echo["branch"] = cfg.get("data_repo_branch")
    echo["prefix"] = cfg.get("data_repo_prefix")
    echo["token_present"] = bool(cfg.get("data_repo_token"))
    return echo


def _ensure_cloud_data_once():
    """会话级单次远端拉取：每会话只调一次
    cloudpull.ensure_data()。

    Streamlit 每次交互整脚本重跑，禁止每次重跑都打
    GitHub；结果（状态 / 说明 / 拉取时刻 / 无值配置回显）
    存 session_state 供状态栏呈现，新会话/应用重启时
    重拉。守卫键为内部保留键、无任何控件绑定，页面参数
    与调用方既不能跳过首次拉取、也不能重复触发。
    ensure_data 本身不外抛（异常一律落 status），接线层
    再加一层防御：异常落 FETCH_FAILED 如实呈现，不阻塞
    页面渲染、不改变任何门禁/下单语义。
    """
    try:
        cached = st.session_state.get(_PULL_SESSION_KEY)
    except Exception:  # noqa: BLE001
        cached = None
    if isinstance(cached, dict) and cached.get("status"):
        return cached
    if term_pull is None:
        result = {"status": "FETCH_FAILED",
                  "detail": "拉取层导入失败，远端数据未拉取"}
    else:
        try:
            result = term_pull.ensure_data()
        except Exception as exc:  # noqa: BLE001 - 接线层防御
            result = {"status": "FETCH_FAILED",
                      "detail": "接线层未预料异常：%s" % exc}
    if not isinstance(result, dict) or not result.get("status"):
        result = {"status": "FETCH_FAILED",
                  "detail": "拉取层无返回（缺失）"}
    record = {"status": result.get("status"),
              "detail": result.get("detail"),
              "at": datetime.now().isoformat(timespec="seconds")}
    record.update(_pull_config_echo())
    try:
        st.session_state[_PULL_SESSION_KEY] = record
    except Exception:  # noqa: BLE001
        pass
    return record


st.set_page_config(page_title="8502 模型交易终端",
                   layout="wide")
st.title("8502 模型交易终端")
st.caption("纸面订单模拟，不接券商；评分 PROPOSAL；结论 INSUFFICIENT。")

# 远端拉取先于一切页面读数（Q_STATUS_GLOBAL 构建与数据
# 资产六态判定都读本地落位结果，拉取必须排在它们之前）。
_PULL = _ensure_cloud_data_once()

_CONN = _conn()


def _assess_assets():
    """全数据资产六态判定（只读）；判定层缺失/异常时返回空
    字典，页面回退到原通用呈现，绝不因判定本身崩溃。"""
    if term_ds is None:
        return {}
    try:
        return term_ds.assess_all()
    except Exception:  # noqa: BLE001
        return {}


_ASSETS = _assess_assets()
_STATUS, _GATE, _QGATE = _load_status(_CONN)
_GATECTX = _make_gate_ctx(_GATE)
if isinstance(_STATUS, dict) and _STATUS.get("available") is False:
    # 状态服务取数失败时，若模型库本身处于非 READY 态，状态栏
    # 的失败原因直接改写为资产六态短标，不再透出
    # 「'NoneType' object has no attribute 'execute'」一类
    # 笼统报错；完整说明由下方资产状态提示给出。
    _mdb = _asset_status("model_db")
    if _mdb is not None and not _mdb.ok:
        _STATUS = dict(_STATUS)
        _STATUS["reason"] = ("%s（完整说明见下方资产状态提示）"
                             % _mdb.headline())
render_status_bar(_STATUS, _GATE)
# 状态栏断流/取数失败时，紧随其后给出模型库六态说明（为何
# 断流：未生成/缺失/损坏/过期），不再只剩笼统的断流二字。
_asset_notice("model_db")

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

# 数据资产状态（侧栏常驻，任一页可查；只读判定，含路径与
# 数据截至，便于区分未生成/缺失/过期/损坏/上游不可用）
with st.sidebar.expander("数据资产状态（六态）", expanded=False):
    if term_ds is None or not _ASSETS:
        st.write("状态判定层不可用（缺失）")
    else:
        for _akey in ("formal_pool", "pool_work", "trial_db",
                      "model_db", "pilot"):
            _ast = _ASSETS.get(_akey)
            if _ast is None:
                continue
            _snap_line = ""
            if _akey == "pool_work" and _ast.state in (
                    term_ds.READY, term_ds.STALE):
                # F-2/J-FIX-3：pool_work 在 READY/STALE 返回点
                # 已读 provenance——齐备/错配填声明值走身份行，
                # 缺失/损坏三字段为 None、明示溯源信息缺失
                if _ast.snapshot_version is not None:
                    _snap_line = (
                        "  \n快照：v%s｜生成：%s｜SHA：%s…"
                        % (_ast.snapshot_version,
                           _ast.snapshot_generated_at,
                           str(_ast.snapshot_sha256)[:12]))
                else:
                    _snap_line = "  \n快照：溯源信息缺失"
            st.markdown("**%s**  \n%s｜数据截至：%s｜路径：%s%s"
                        % (_ast.headline(), _ast.detail or "—",
                           _ast.data_asof or MISSING,
                           _ast.path or MISSING, _snap_line))
        st.caption("六态：就绪 READY / 尚未生成 NOT_GENERATED / "
                   "缺失 MISSING / 已过期 STALE / 损坏 INVALID / "
                   "上游不可用 SOURCE_UNAVAILABLE；判定只读，"
                   "新鲜度阈值为建议值（未裁定）")

# ------------------------------------------------------------------
# 判断层 J1：验证状态标记与清单环境提示位（口径 mf-tier-1.0）
#
# 语义分级（用户 2026-12-07 22:46/22:48 硬性要求）：执行参考
# 清单是页面最高语义等级——只有清单成员可带「可执行参考」
# 标记；01/04 两页其余一切呈现标的的列表与表格逐处带验证
# 状态标记，标记由 tier_ladder 的真实状态驱动（研究链 /
# 期满 / 判定 / 失效），未通过验证一律显「未验证」，状态
# 无从对应显「状态未知（按未验证处理）」，不得裸奔。
# ------------------------------------------------------------------

_J1_MARK_MEMBER = "可执行参考（已通过验证·可交付执行）"
_J1_MARK_UNKNOWN = "状态未知（按未验证处理）"


def _j1_ladder():
    if term_q is None:
        return {"available": False, "reason": "查询层未就绪"}
    return _call(getattr(term_q, "tier_ladder", None))


def _j1_mark_map(ladder):
    """candidate_id / chain_id / symbol 三键同指的标记索引。"""
    out = {}
    if isinstance(ladder, dict) and ladder.get("available"):
        for e in ladder.get("candidates") or []:
            if not isinstance(e, dict):
                continue
            for k in (e.get("candidate_id"), e.get("chain_id"),
                      e.get("symbol")):
                if k is not None:
                    out[k] = e
                    out[str(k)] = e
    return out


def _j1_mark(mmap, *keys):
    """按候选键取验证状态标记；无从对应显状态未知。"""
    for k in keys:
        if k is None:
            continue
        e = mmap.get(k) or mmap.get(str(k))
        if e is not None:
            return e.get("mark_label") or _J1_MARK_UNKNOWN
    return _J1_MARK_UNKNOWN


def _j1_env_line(status):
    """清单头部环境提示位：只转述状态服务返回的实测字段
    （gate/env 子字典或顶层 b31 / env_allows_buy）；无实测
    来源显缺失。严禁用 freshness 推导值填充（D2-UI-07 假绿
    同路禁区；本批只消费其口径，不改其回退逻辑）。
    券商终端版式（2026-12-30）：只返回值本身，不带
    「状态服务实测」等解释括号；B31 带锚日期（· 日期）。"""
    env = None
    if isinstance(status, dict):
        for k in ("gate", "env"):
            v = status.get(k)
            if isinstance(v, dict) and v:
                env = v
                break
        if env is None:
            env = status
    if isinstance(env, dict):
        b31 = env.get("b31")
        if b31 is not None:
            when = env.get("b31_date") or env.get("b31_asof") \
                or ""
            return "B31 %s%s" % (
                "是" if b31 else "否",
                " · %s" % when if when else "")
        allows = env.get("env_allows_buy")
        if allows is not None:
            return "允许新开仓" if allows else "禁止新开仓"
    return "—缺失—"


def _j1_member_row(m):
    """清单成员行（字段固定，备包 §1.3）：不利面与资格项
    同等显著；数值全部来自 tier_ladder 落字事实复算。"""
    q = m.get("qualifications") or {}
    mt = m.get("metrics") or {}
    inv = m.get("invalidation") or {}
    anc = m.get("anchor") or {}
    dt = m.get("dates") or {}
    tf = m.get("tracking_facts") or {}

    def _pct(v):
        return MISSING if v is None else "%+.2f%%" % v

    return {
        "标的": "%s %s" % (m.get("symbol") or MISSING,
                           m.get("name") or MISSING),
        "验证状态": _J1_MARK_MEMBER,
        "资格四项": "Q1 研究链 %s｜Q2 期满验证 %s｜"
                    "Q3 窗口验证 %s｜Q4 可评估 %s"
                    % (q.get("Q1") or MISSING,
                       q.get("Q2") or MISSING,
                       q.get("Q3") or MISSING,
                       q.get("Q4") or MISSING),
        "三指标": "超额 %s｜窗口最大回撤 %s｜锚破：%s"
                  % (_pct(mt.get("excess_pct")),
                     _pct(mt.get("max_drawdown_pct")),
                     "否" if mt.get("anchor_broken") is False
                     else ("是" if mt.get("anchor_broken")
                           else MISSING)),
        "锚与现价": "锚 %s（%s）｜最新收盘 %s｜锚距 %s"
                    % (anc.get("price")
                       if anc.get("price") is not None
                       else MISSING,
                       anc.get("date") or MISSING,
                       m.get("latest_close")
                       if m.get("latest_close") is not None
                       else MISSING,
                       _pct(m.get("anchor_distance_pct"))),
        "失效状态": "锚 %s；数据 %s；口径 %s；归档 %s"
                    % (inv.get("anchor") or MISSING,
                       inv.get("data") or MISSING,
                       inv.get("caliber") or MISSING,
                       inv.get("archived") or MISSING),
        "日期": "发现 %s｜T+20 期满 %s｜判定落字 %s"
                % (dt.get("discovered") or MISSING,
                   dt.get("t20_due") or MISSING,
                   dt.get("decided") or MISSING),
        "背景证据（非资格条件）":
            "累计上榜 %s 天｜机构累计净买入 %s｜最近上榜 %s"
            "（单一来源 inst_lhb_live）"
            % (tf.get("board_days")
               if tf.get("board_days") is not None else MISSING,
               _p04_money(tf.get("inst_net_total")),
               tf.get("last_board_date") or MISSING),
    }


def _j1_review_value(v):
    """复核逐项字段展示：缺失显缺失，结构化值转 JSON 文本。"""
    if v is None:
        return MISSING
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _j1_show_review_items(detail):
    """备料复核逐项明细渲染（T-2／T-3 共用组件）：首行常驻
    clean 语义注，其后 14 项逐项表（项名｜六态｜期望｜实际
    ｜解释）。detail 为 queries 层带出的复核记录派生 dict
    （items 已解析）；缺失如实显缺失，不渲染任何通过徽章。"""
    if not isinstance(detail, dict):
        st.write("复核记录：—缺失—")
        return
    st.caption("备料复核明细 · mf-review-1.1 · asof %s · "
               "复核方 %s · 结论 %s"
               % (detail.get("asof_date") or MISSING,
                  detail.get("reviewer") or MISSING,
                  detail.get("verdict") or MISSING))
    rows = []
    for it in detail.get("items") or []:
        if not isinstance(it, dict):
            continue
        rows.append({
            "项名": _j1_review_value(it.get("item")),
            "项状态": _j1_review_value(it.get("status")),
            "期望": _j1_review_value(it.get("expected")),
            "实际": _j1_review_value(it.get("actual")),
            "解释": _j1_review_value(it.get("explanation")),
        })
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch")
    else:
        st.write("逐项记录：—缺失—")


# ------------------------------------------------------------------
# P2 研究筛选快照（8502 升级 2026-12-30）：01/04 共用。
# 会话级缓存（按 asof 键）：筛选全池约数秒，同一会话同一
# asof 不重复算；asof 变了（新一天数据）自动重算。只消费
# P1 screening 模块输出，不硬编码窗口逻辑（窗口口径用户
# 2026-12-30 22:18 已裁定按 P1 口径，改口径时页面不用重改）。
# ------------------------------------------------------------------

def _p2_asof():
    """当前筛选 asof：池子最新事件日（与 01/04 的数据截至
    同源）；取不到返回 None（调用方显缺失）。"""
    try:
        lad = _j1_ladder()
        dd = lad.get("data_dates") or {}
        asof = dd.get("events")
        if asof:
            return str(asof)[:10]
    except Exception:  # noqa: BLE001
        pass
    return None


def _p2_snapshot(asof=None):
    """P1 筛选快照（会话缓存）。asof 缺省取最新事件日。"""
    if term_rs is None:
        return {"available": False, "reason": "筛选服务未就绪"}
    if asof is None:
        asof = _p2_asof()
    key = "p2_screening_%s" % (asof or "none")
    try:
        cached = st.session_state.get(key)
    except Exception:  # noqa: BLE001
        cached = None
    if isinstance(cached, dict) and cached.get("available"):
        return cached
    snap = _call(term_rs.screening_snapshot, _CONN, asof)
    if isinstance(snap, dict) and snap.get("available"):
        try:
            st.session_state[key] = snap
        except Exception:  # noqa: BLE001
            pass
    return snap if isinstance(snap, dict) else {
        "available": False, "reason": "筛选服务无返回"}


def _p2_changes(asof=None):
    """今日 vs 昨日分级对比（会话缓存）：新增/升级/降级/退出。
    新增以 first_seen_at == asof 为准；升降级为分级 rank 变化；
    退出为昨日已评级、今日无法评级。昨日快照缺失时返回空
    名单（不伪造变化）。"""
    if term_rs is None:
        return {"new": [], "upgraded": [], "downgraded": [],
                "exited": []}
    snap = _p2_snapshot(asof)
    if not isinstance(snap, dict) or not snap.get("available"):
        return {"new": [], "upgraded": [], "downgraded": [],
                "exited": []}
    asof = snap.get("asof")
    key = "p2_changes_%s" % asof
    try:
        cached = st.session_state.get(key)
    except Exception:  # noqa: BLE001
        cached = None
    if isinstance(cached, dict):
        return cached
    prev = _call(term_rs.previous_trading_day, asof, _CONN)
    changes = {"new": [], "upgraded": [], "downgraded": [],
               "exited": []}
    if prev:
        snap_prev = _p2_snapshot(prev)
        if isinstance(snap_prev, dict) and snap_prev.get("available"):
            new_ids = [r.get("candidate_id")
                       for r in snap.get("results") or []
                       if str(r.get("first_seen_at") or "")[:10]
                       == asof]
            changes = _call(term_rs.daily_changes, snap, snap_prev,
                            new_ids)
            if not isinstance(changes, dict):
                changes = {"new": [], "upgraded": [], "downgraded": [],
                           "exited": []}
    # P3：每日变化落库（best-effort，失败不影响页面；幂等，
    # 同 asof 重算覆盖）。每会话每 asof 只写一次。
    try:
        _saved_flag = "p2_changes_saved_%s" % asof
        _saved = False
        try:
            _saved = bool(st.session_state.get(_saved_flag))
        except Exception:  # noqa: BLE001
            _saved = False
        if not _saved and term_store is not None:
            _wconn = _p2_watch_conn()
            if _wconn is not None:
                term_store.save_daily_changes(
                    _wconn, asof, changes,
                    config_version=snap.get("config_version"))
            try:
                st.session_state[_saved_flag] = True
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    try:
        st.session_state[key] = changes
    except Exception:  # noqa: BLE001
        pass
    return changes


def _p2_row(r):
    """P2 研究表行（代码/名称/分级/分数/理由/风险），缺失显缺失。"""
    if not isinstance(r, dict):
        return {}
    score = r.get("total_score")
    return {
        "代码": str(r.get("symbol")) if r.get("symbol") else MISSING,
        "名称": str(r.get("name")) if r.get("name") else MISSING,
        "分级": r.get("grade") or (
            "无法评级" if r.get("rating_status") == "unrateable"
            else MISSING),
        "评分": ("%.1f" % score) if score is not None else MISSING,
        "筛选理由": r.get("reason") or MISSING,
        "主要风险": r.get("risk") or MISSING,
    }


def _p2_watch_conn():
    """观察跟踪写连接（与 04 研究链写操作同库同路径）。"""
    global term_store
    if term_store is None:
        return None
    try:
        # Streamlit 重跑可能继续持有更新前导入的模块。仅在所需接口
        # 缺失时重载，避免页面使用旧版存储接口。
        required = ("connect", "list_watch", "add_watch", "update_watch",
                    "archive_watch", "save_daily_changes", "latest_decisions")
        if any(not callable(getattr(term_store, name, None))
               for name in required):
            import importlib
            term_store = importlib.reload(term_store)
        if any(not callable(getattr(term_store, name, None))
               for name in required):
            return None
        from market_first.terminal import paths as _tp
        return term_store.connect(_tp.trial_db_path())
    except Exception:  # noqa: BLE001
        return None


# === PAGE_01_WORKBENCH ===
if _PAGE == PAGES[0]:
    st.header("01 工作台")
    st.subheader("机会与验证链")
    _asset_notice("pool_work", "trial_db")
    _lad1 = _j1_ladder()
    _j1_map_01 = _j1_mark_map(_lad1)
    if not _unavailable(_lad1, assets=("pool_work", "trial_db")):
        _dd1 = _lad1.get("data_dates") or {}
        _env1 = _j1_env_line(_STATUS)
        _icon1 = "🟡" if "—缺失—" in _env1 else (
            "🔴" if ("B31 否" in _env1 or "禁止新开仓" in _env1)
            else "🟢")
        st.markdown("%s %s｜数据截至：发现 %s / "
                    "备料 %s / 行情 %s"
                    % (_icon1, _env1,
                       _dd1.get("events") or MISSING,
                       _dd1.get("briefs_asof") or MISSING,
                       _dd1.get("bars") or MISSING))
        # ---- P2 今日研究重点（每日落点）：数据异常、今日新增、
        # 优先研究（A 前 10）、持续观察（B）、昨日变化、待完成
        # 研究事项。只消费 P1 筛选输出；首屏只留可操作内容。
        st.subheader("今日研究重点")
        _snap = _p2_snapshot()
        if isinstance(_snap, dict) and _snap.get("available"):
            _asof = _snap.get("asof")
            _cnt = _snap.get("counts") or {}
            _chg = _p2_changes(_asof)
            _a_list = (_snap.get("by_grade") or {}).get("A") or []
            _b_list = (_snap.get("by_grade") or {}).get("B") or []
            _rc1, _rc2, _rc3, _rc4 = st.columns(4)
            _rc1.metric("数据截至", _asof or MISSING)
            _rc2.metric("今日新增候选", len(_chg.get("new") or []))
            _rc3.metric("优先研究（A）", _cnt.get("A", 0))
            _rc4.metric("持续观察（B）", _cnt.get("B", 0))
            _fresh = _call(getattr(term_q, "freshness", None)) \
                if term_q is not None else {}
            if isinstance(_fresh, dict) and _fresh.get("available") \
                    and _fresh.get("stale"):
                st.warning("⚠️ 数据已过期：最新事件日 %s 早于"
                           "期望交易日 %s（以下为过期数据）"
                           % (_fresh.get("latest_event_date")
                              or MISSING,
                              _fresh.get(
                                  "expected_latest_trading_day")
                              or MISSING))
            st.markdown("**优先研究名单（A · 前 10）**")
            if _a_list:
                st.dataframe(pd.DataFrame(
                    [_p2_row(r) for r in _a_list[:10]]),
                    width="stretch")
                _a_keys = ["MF-%s" % r.get("candidate_id")
                           for r in _a_list[:10]
                           if r.get("candidate_id") is not None]
                if _a_keys:
                    _a_pick = st.selectbox(
                        "优先候选（跳 04 个股研究档案）",
                        _a_keys, key="w_p2_a_pick")
                    if st.button("打开个股研究档案",
                                 key="w_p2_a_go"):
                        st.session_state["mt_focus_candidate"] = \
                            str(_a_pick)
                        st.session_state["mt_goto"] = PAGES[3]
                        st.rerun()
            else:
                st.write("暂无 A 级候选（优先研究名单为空是"
                         "合法结果）。")
            st.markdown("**持续观察名单（B）**")
            if _b_list:
                st.dataframe(pd.DataFrame(
                    [_p2_row(r) for r in _b_list[:10]]),
                    width="stretch")
            else:
                st.write("暂无 B 级候选。")
            st.markdown("**昨日候选变化**")
            _ch1, _ch2, _ch3, _ch4 = st.columns(4)
            _ch1.metric("新增", len(_chg.get("new") or []))
            _ch2.metric("升级", len(_chg.get("upgraded") or []))
            _ch3.metric("降级", len(_chg.get("downgraded") or []))
            _ch4.metric("退出", len(_chg.get("exited") or []))
            _chg_rows = []
            for _k, _label in (("new", "新增"),
                               ("upgraded", "升级"),
                               ("downgraded", "降级"),
                               ("exited", "退出")):
                for _c in _chg.get(_k) or []:
                    _chg_rows.append({
                        "代码": _c.get("symbol") or MISSING,
                        "名称": _c.get("name") or MISSING,
                        "变化": _label,
                        "分级": "%s → %s" % (
                            _c.get("prev_grade") or "—",
                            _c.get("grade") or "无法评级"),
                    })
            if _chg_rows:
                st.dataframe(pd.DataFrame(_chg_rows),
                             width="stretch")
            else:
                st.write("昨日无分级变化。")
            st.markdown("**待完成研究事项**")
            _wconn = _p2_watch_conn()
            _watched = set()
            _decided = set()
            if _wconn is not None:
                try:
                    _watched = {w.get("chain_id") for w in
                                term_store.list_watch(
                                    _wconn, status="watching")}
                    _decided = set(
                        term_store.latest_decisions(
                            _wconn).keys())
                except Exception:  # noqa: BLE001
                    pass
            _pend = [r for r in (_a_list + _b_list)
                     if ("MF-%s" % r.get("candidate_id"))
                     not in _watched
                     and ("MF-%s" % r.get("candidate_id"))
                     not in _decided]
            if _pend:
                st.dataframe(pd.DataFrame(
                    [_p2_row(r) for r in _pend[:10]]),
                    width="stretch")
                st.caption("未加入观察且未记研究决策的 A/B 候选"
                           "（去 04 ④区加入观察或记判断）。")
            else:
                st.write("无待完成研究事项（A/B 候选均已观察"
                         "或已决策）。")
        else:
            st.warning("研究筛选暂不可用：%s"
                       % (_snap.get("reason") if isinstance(
                           _snap, dict) else MISSING))
        _comp1 = _lad1.get("completion") or {}
        _cnt1 = _lad1.get("counts") or {}
        _mem1 = _lad1.get("members") or []
        _mem_txt = ""
        if _mem1:
            _mem_txt = "：%s（明细见 04 页顶部执行参考清单）" \
                % "、".join("%s %s" % (m.get("symbol"),
                                       m.get("name"))
                            for m in _mem1)
        st.markdown("**执行参考清单：%s 只**%s"
                    % (_cnt1.get("members")
                       if _cnt1.get("members") is not None
                       else MISSING, _mem_txt))
        _c1 = _lad1.get("counts") or {}
        st.markdown("**验证链进度**：发现 %s → 备料研究 %s → "
                    "期满验证 %s → 可交付 %s"
                    % (_c1.get("discovered")
                       if _c1.get("discovered") is not None else MISSING,
                       _c1.get("research_complete")
                       if _c1.get("research_complete") is not None
                       else MISSING,
                       _c1.get("matured")
                       if _c1.get("matured") is not None else MISSING,
                       _c1.get("members")
                       if _c1.get("members") is not None else MISSING))
        _comp_items = (
            ("valid_prep", "有效备料"),
            ("complete_dossiers", "完整研究档案"),
            ("formal_reviews", "正式复核"),
            ("t20_writeback_done", "T+20 回写完成"),
            ("all_qualified", "满足全部资格"),
            ("in_decision_view", "进入决策视野"))
        _cc = st.columns(3)
        for _i, (_k, _label) in enumerate(_comp_items):
            _v = _comp1.get(_k)
            _cc[_i % 3].metric(
                _label, _v if _v is not None else MISSING)
        with st.expander("说明", expanded=False):
            st.caption("口径 mf-tier-1.0；验证链完成度与发现量"
                       "（候选 %s 只）分开统计；Forward 样本 %s 条"
                       % (_cnt1.get("total_candidates")
                          if _cnt1.get("total_candidates") is not None
                          else MISSING,
                          _lad1.get("forward_samples")
                          if _lad1.get("forward_samples") is not None
                          else MISSING))
            st.caption("三计数口径不同、不可相加；规则判定记录"
                       " ≠ 验证通过。")
            st.caption("待办验证状态按 mf-tier-1.0 派生，未通过"
                       "验证者标「未验证」。")
        for _w in _lad1.get("warnings") or []:
            st.warning("⚠️ 派生与判定记录不一致（%s）：%s"
                       % (_w.get("chain_id") or MISSING,
                          _w.get("detail") or MISSING))

    counts = _call(getattr(mt_q, "Q_HOME_COUNTS", None),
                   _CONN, _GATE) if mt_q is not None else \
        {"available": False, "reason": "后端未就绪"}
    st.subheader("三计数")
    _asset_notice("pool_work", "trial_db")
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
        _rc_tot = _val(src, "total_chains")
        _rc_pr = _val(src, "pending_research")
        _rc_pv = _val(src, "pending_formal_validation")
        _rc_fd = _val(src, "formal_decided")
        if None not in (_rc_tot, _rc_pr, _rc_pv, _rc_fd):
            _rc_cols = st.columns(4)
            _rc_cols[0].metric("待研究", _rc_pr)
            _rc_cols[1].metric("待验证", _rc_pv)
            _rc_cols[2].metric("已有规则判定记录", _rc_fd)
            _rc_cols[3].metric("候选总数", _rc_tot)

    st.subheader("市场总览")
    mkt = _call(getattr(mt_q, "Q_MKT_OVERVIEW", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(mkt, assets=("model_db",)):
        rows = _rows(mkt, "indices", "rows")
        for r in rows:
            if isinstance(r, dict) and r.get("change_pct") is not None:
                r = dict(r)
                r["涨跌"] = _chg_text(r.get("change_pct"))
        _show_rows(rows)

    st.subheader("风险与异常")
    alerts = _call(getattr(mt_q, "Q_RISK_ALERTS", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(alerts, assets=("model_db",)):
        arows = _rows(alerts, "alerts", "rows")
        if arows:
            for a in arows:
                if isinstance(a, dict):
                    st.error("🔴 **%s**：%s"
                             % (a.get("title") or a.get("kind")
                                or MISSING,
                                a.get("detail") or a.get("reason")
                                or MISSING))
        else:
            st.write("无异常")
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
    _asset_notice("pool_work", "trial_db")
    todo = _call(getattr(mt_q, "Q_TODO", None), _CONN) \
        if mt_q is not None else {"available": False}
    if not _unavailable(todo):
        _trows = []
        for _r in _rows(todo, "todos", "rows"):
            if isinstance(_r, dict):
                _r = dict(_r)
                _r["验证状态"] = _j1_mark(
                    _j1_map_01, _r.get("chain_id"),
                    _r.get("candidate_id"), _r.get("symbol"))
                # 同类排查（2026-12-07）：待办行若带代码/名称，
                # 键序前置到表首两列（_show_rows 按 dict 序渲染），
                # 与 04 页 B 区同口径；无此二键的行原样不动。
                _head = {}
                for _k in ("symbol", "name"):
                    if _k in _r:
                        _head[_k] = _r.pop(_k)
                if _head:
                    _head.update(_r)
                    _r = _head
            _trows.append(_r)
        _show_rows(_trows)

    st.subheader("账户摘要")
    for acct in ACCOUNTS:
        summ = _call(getattr(mt_q, "Q_ACCT_SUMMARY", None),
                     _CONN, acct) if mt_q is not None else \
            {"available": False}
        st.write("**%s**" % acct)
        if not _unavailable(summ, assets=("model_db",)):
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
            _j1 = st.selectbox(
                "重点候选（J1 · 跳 04 档案）", _cand_keys,
                key="w_j1_key",
                format_func=lambda k: "%s｜%s" % (
                    k, _j1_mark(_j1_map_01, k)))
            if st.button("打开候选档案（J1）", key="w_j1_go"):
                st.session_state["mt_focus_candidate"] = str(_j1)
                st.session_state["mt_goto"] = PAGES[3]
                st.rerun()
        if _todo_keys:
            _j2 = st.selectbox(
                "待办条目（J2 · 跳 04 决策区）", _todo_keys,
                key="w_j2_key",
                format_func=lambda k: "%s｜%s" % (
                    k, _j1_mark(_j1_map_01, k)))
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
    st.caption("本轮（8502 升级 P2）交易操作暂时折叠：下单 / 改单 /"
               " 撤单 / 卖出草稿均收进各 tab 内的折叠区，历史记录"
               "（订单簿、成交、持仓、意图收件箱）照常可见；"
               "交易逻辑未动。")
    with st.expander("模型假设明示条", expanded=False):
        st.info("模型假设明示条："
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
        with st.expander("下单操作（暂时折叠）", expanded=False):
            _asset_notice("model_db")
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
            est_fee = _val(summ, "est_fee") \
                if isinstance(summ, dict) else None
            est_note = ""
            if est_fee is None and mt_params is not None \
                    and price and qty:
                # 按当前输入试算（冻结费率 params.fee_for，只读呈现、
                # 不落库、不影响下单校验）：有价（限价/条件单）才可
                # 试算；市价单无价保持缺失。定仓建议量无仓位规则
                # 口径输入，不产出、保持缺失（见交付文档分级）。
                try:
                    est_fee = mt_params.fee_for(
                        market, "BUY" if is_buy else "SELL",
                        float(price) * int(qty))
                    est_note = "（按当前输入价格×数量与冻结费率试算）"
                except Exception:  # noqa: BLE001
                    est_fee = None
            st.markdown("预估费用：**%s**%s"
                        % (est_fee if est_fee is not None else MISSING,
                           est_note))
            if qty and qty % 100 != 0:
                st.warning("⚠️ 数量校验：非整手倍数（100 股/手），"
                           "提交将被拦截")
            if otype in ("限价", "条件单") and not price:
                st.warning("⚠️ 价格校验：限价/条件单必须填写价格")
            st.markdown("chain 三级 ID：发现 **%s**｜"
                        "备料 **%s**｜研究 **%s**"
                        % (draft.get("chain_discovery") or MISSING,
                           draft.get("chain_brief") or MISSING,
                           draft.get("chain_research") or MISSING))
            if blocked:
                st.error("🔴 行情异常，暂不可下单：%s 行情%s"
                         % (market_label, mstate))
            preview = st.checkbox("预览确认（核对账户/标的/方向/"
                                  "价格/数量后勾选）")
            submit_disabled = blocked or not preview
            if st.button("提交订单", disabled=submit_disabled):
                svc_cls = getattr(mt_orders, "OrderService", None)
                if svc_cls is None or _CONN is None:
                    st.error("已拦截：下单服务未就绪")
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
                        st.error("🔴 已拦截｜原因：%s｜订单号：%s"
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
        if not _unavailable(orders, assets=("model_db",)):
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
            st.markdown("**订单详情（来源链 + 事件时间线）**")
            st.caption("事件时间线 · paper_order_events")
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
                            st.success("已切换到 04 选股与机构")
                    st.write("事件时间线")
                    _show_rows(_rows(det, "events"))
                    st.write("该订单成交")
                    _show_rows(_rows(det, "fills"))
            with st.expander("改单 / 撤单 / 全撤（暂时折叠）", expanded=False):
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
        if not _unavailable(fills, assets=("model_db",)):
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
            st.caption(_frozen_quote_note(_STATUS))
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
            if not _unavailable(pos, assets=("model_db",)):
                prows = _recon_rows(_rows(pos, "positions", "rows"))
                _show_rows(prows)
                st.caption("勾稽：冻结 + 可卖 + 当日买入不可卖"
                           " = 持仓数量")
                st.caption(_frozen_quote_note(_STATUS))
                with st.expander("卖出草稿（暂时折叠）", expanded=False):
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
        if not _unavailable(inbox, assets=("model_db",)):
            irows = _rows(inbox, "items", "rows")
            _show_rows(irows)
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
    with st.expander("说明", expanded=False):
        st.caption("本页只读，无写操作。纸面与信号级严格分列，"
                   "不混数。")
    _asset_notice("model_db")
    for acct in ACCOUNTS:
        st.subheader("模型账户 %s" % acct)
        summ = _call(getattr(mt_q, "Q_ACCT_SUMMARY", None),
                     _CONN, acct) if mt_q is not None else \
            {"available": False}
        if not _unavailable(summ, assets=("model_db",)):
            avail = _val(summ, "available_cash")
            frozen = _val(summ, "frozen")
            mv = _val(summ, "position_value", "market_value")
            total = _val(summ, "total_assets", "equity")
            cash = _val(summ, "cash")
            st.markdown("账务恒等式：可用 **%s** + 冻结 **%s** + "
                        "持仓市值 **%s** = 总资产 **%s**（%s）｜"
                        "现金 **%s**"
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
            st.write("持仓账面")
            _show_rows(_recon_rows(_rows(pos, "positions", "rows")))
            st.caption("勾稽展开：冻结 + 可卖 + 当日买入不可卖"
                       " = 持仓数量")
            st.caption(_frozen_quote_note(_STATUS))
        orders = _call(getattr(mt_q, "Q_ORDERS", None), _CONN,
                       {"account": acct}) if mt_q is not None else {}
        fills = _call(getattr(mt_q, "Q_FILLS", None), _CONN,
                      {"account": acct}) if mt_q is not None else {}
        st.write("历史订单与成交")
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
        if not _unavailable(rev, assets=("model_db",)):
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
            st.caption("区间 %s｜口径 %s｜样本数 %s%s"
                       % (_val(rev, "range", "period") or MISSING,
                          _val(rev, "definition", "basis") or MISSING,
                          n if n is not None else MISSING,
                          "｜样本不足（INSUFFICIENT）"
                          if (n is not None and n < 20)
                          else ""))
    st.subheader("真实账户（镜像摘要占位）")
    st.markdown("实盘战绩本（镜像）：%s"
                % (_val(_STATUS, "real_mirror_summary") or
                   "—缺失（镜像未同步）—"))

# === PAGE_04_DISCOVERY ===
# 04 页 A/B/C 三区展示整改（2026-12-06 批次，只动本页）：布局、
# 字段组织、展示状态与交互；取数仍走既有 queries（Q_DISCOVERY /
# Q_SCREEN / Q_RESEARCH），写操作仍只有研究链 record_decision
# 一条既有路径，无新增写入、无字段回写后端。展示口径：
# - 缺失一律显「—缺失—」，不用 None / 0 冒充；筛选结果为空与
#   暂无可用数据分开呈现，不静默隐藏缺失数据；
# - 机构净买入是发现证据，不等于买入信号，页面不作此暗示，
#   也不参与 B 区排序；
# - 涨跌幅无前收数据源（观察池查询只给最新收盘），不计算、
#   不展示涨跌；收盘缺失时不展示任何价格表现；缺板块不判断
#   板块共振；缺数据质量记录不标记证据完整；
# - 趋势突破型与低位潜力型分别标注、各自评分逻辑独立，
#   未分类候选不套用任一评分（评分 PROPOSAL 未冻结）；
# - 草稿出口只接受观察池内候选的选择：chain 三级 ID 由候选
#   链路自动填充（发现链 / 研究档案以 chain_id 贯穿、备料以
#   candidate_id 索引，与 02 页下单票只读带入口径一致），不
#   接受手工填写；身份 / 备料 / 研究档案 / 研究决策任一不
#   满足即阻断并说明原因；观察（watch）与放弃（drop）决策
#   不得转成草稿；草稿不代表交易批准或实际下单。
_P04_STATE_RANK = {"研究中": 0, "待验证": 1, "新发现": 2,
                   "待备料": 3, "观察中": 4, "已归档": 5}
_P04_TYPE_LABELS = {"breakout": "趋势突破型",
                    "low_base": "低位潜力型",
                    "unclassified": "未分类（待备料）"}


def _p04_cell(v):
    """展示单元格：缺失统一显缺失标记，不显 None / NaN。"""
    if v is None:
        return MISSING
    if isinstance(v, float) and pd.isna(v):
        return MISSING
    return v


def _p04_money(v):
    """金额展示（元，千分位）；缺失显缺失，不转 0。"""
    if v is None:
        return MISSING
    try:
        return "{:,.0f}".format(float(v))
    except (TypeError, ValueError):
        return str(v)


def _p04_frame(rows, spec):
    """按 (源字段, 列标题, 格式化函数) 清单组织展示行；
    源字段缺失或值为空一律显缺失标记。"""
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        item = {}
        for src, title, fmt in spec:
            v = r.get(src)
            item[title] = fmt(v) if fmt else _p04_cell(v)
        out.append(item)
    return out


def _p04_show(rows, spec, empty_text="暂无可用数据"):
    if not rows:
        st.write(empty_text)
        return
    st.dataframe(pd.DataFrame(_p04_frame(rows, spec)),
                 width="stretch")


def _p04_completeness(row):
    """完整性派生（只读候选行内真实字段，不产生新判定）：
    无备料记录 / 已备料无质量记录 / 已备料含 DQ 与覆盖状态，
    三态分开呈现；无数据质量证明不标记证据完整。"""
    if row.get("brief_status") is None:
        return "待备料（无备料记录）"
    dq = row.get("dq_status")
    cov = row.get("coverage_status")
    if dq is None and cov is None:
        return "已备料（无数据质量记录）"
    parts = []
    if dq is not None:
        parts.append("DQ:%s" % dq)
    if cov is not None:
        parts.append("覆盖:%s" % cov)
    return "已备料｜" + "｜".join(parts)


def _p04_evidence(row):
    """机构发现证据派生（只读 discovery_reason 原文归类）。"""
    reason = row.get("discovery_reason")
    if not reason:
        return "无发现记录"
    if "机构" in str(reason):
        return "机构席位净买入触发"
    return "其他触发"


def _p04_sorted(rows):
    """B 区排序（三段稳定排序，依据均为行内真实字段）：
    研究进度（研究中＞待验证＞新发现＞待备料＞观察中＞已归档）
    → 行情日期新→旧 → 候选编号小→大。机构净买入不参与排序。"""
    out = list(rows)
    out.sort(key=lambda r: r.get("candidate_id")
             if isinstance(r.get("candidate_id"), (int, float))
             else 0)
    out.sort(key=lambda r: str(r.get("data_date") or ""),
             reverse=True)
    out.sort(key=lambda r: _P04_STATE_RANK.get(
        str(r.get("display_state")), 99))
    return out


def _p04_draft_blockers(row, research_ok):
    """草稿生成前校验（纯读判定，不写任何数据）：返回阻断
    原因列表，空列表才允许生成。校验候选身份、备料关联、
    研究档案关联与研究决策状态；观察 / 放弃决策不转草稿。"""
    blockers = []
    if not row or not row.get("chain_id") \
            or row.get("candidate_id") is None \
            or not row.get("symbol"):
        blockers.append("候选身份不完整")
        return blockers
    if row.get("brief_status") is None:
        blockers.append("备料未生成")
    if not research_ok:
        blockers.append("研究档案未建立")
    dec = row.get("decision")
    if dec == "watch":
        blockers.append("研究决策：观察")
    elif dec == "drop":
        blockers.append("研究决策：放弃")
    return blockers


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

    # 判断层 J1 第一屏（23:00 布局裁定）：①环境与状态一行
    # ②交付清单（执行参考清单，页面最高位）③验证链进度一条；
    # A/B/C 降为其后的支撑证据层（默认折叠）。
    _lad = _j1_ladder()
    _j1_map = _j1_mark_map(_lad)
    _dd = _lad.get("data_dates") or {}
    _cnt = _lad.get("counts") or {}
    _env_txt = _j1_env_line(_STATUS)
    if "—缺失—" in _env_txt:
        _env_icon = "🟡"
    elif "B31 否" in _env_txt or "禁止新开仓" in _env_txt:
        _env_icon = "🔴"
    else:
        _env_icon = "🟢"
    st.markdown("%s %s｜数据截至：发现 %s / "
                "备料 %s / 行情 %s"
                % (_env_icon, _env_txt,
                   _p04_cell(_dd.get("events")),
                   _p04_cell(_dd.get("briefs_asof")),
                   _p04_cell(_dd.get("bars"))))
    st.subheader("执行参考清单")
    with st.expander("说明", expanded=False):
        st.caption("口径 mf-tier-1.0。")
        st.caption("达标：研究链完整＋T+20 窗口验证过线＋判定"
                   "记录落字；单个候选达标不代表策略有效；"
                   "成熟 forward 样本 %s 条。"
                   % (_lad.get("forward_samples")
                      if _lad.get("forward_samples") is not None
                      else MISSING))
        st.caption("草稿不代表交易批准或实际下单；02 页下单票"
                   "仍须人工核对。")
        st.caption("机构累计净买入等为背景证据、非资格条件；"
                   "评分 PROPOSAL（未冻结）。")
    _asset_notice("pool_work", "trial_db")
    if not _unavailable(_lad, assets=("pool_work", "trial_db")):
        st.caption("非买入信号")
        _mem = _lad.get("members") or []
        if _mem:
            st.dataframe(
                pd.DataFrame([_j1_member_row(m) for m in _mem]),
                width="stretch")
            for _m in _mem:
                with st.expander(
                        "依据入口 · %s %s（复核记录）"
                        % (_m.get("symbol") or MISSING,
                           _m.get("name") or MISSING),
                        expanded=False):
                    _j1_show_review_items(
                        (_m.get("refs") or {}).get("review_detail"))
        else:
            st.markdown("**当前 0 只。**")
            _blk = None
            if (_cnt.get("discovered") or 0) > 0 and not \
                    _cnt.get("research_complete"):
                _blk = "二级·研究链"
            elif (_cnt.get("research_complete") or 0) > 0 \
                    and not _cnt.get("matured"):
                _blk = "三级·期满验证"
            elif (_cnt.get("matured") or 0) > 0:
                _blk = "四级·达标判定"
            if _blk:
                _top = {}
                for _e in _lad.get("candidates") or []:
                    if isinstance(_e, dict) \
                            and not _e.get("member"):
                        _c = (_e.get("rejection")
                              or {}).get("code")
                        if _c:
                            _top[_c] = _top.get(_c, 0) + 1
                _top_s = "、".join(
                    "%s ×%d" % kv for kv in sorted(
                        _top.items(), key=lambda kv: -kv[1])[:2])
                st.markdown("卡点：%s"
                            % (_top_s or MISSING))
            _pn = _lad.get("pilot_note")
            if isinstance(_pn, dict) and _pn.get("point"):
                st.caption("最近到期：%s %s 于 %s（%s）"
                           % (_pn.get("chain_id") or MISSING,
                              _pn.get("point"),
                              _pn.get("due") or MISSING,
                              _pn.get("note") or MISSING))
        for _w in _lad.get("warnings") or []:
            st.warning("⚠️ 派生与判定记录不一致（%s）：%s"
                       % (_w.get("chain_id") or MISSING,
                          _w.get("detail") or MISSING))
        _rej_rows = [{
            "chain_id": e.get("chain_id"),
            "symbol": e.get("symbol"),
            "name": e.get("name"),
            "mark_label": e.get("mark_label"),
            "code": (e.get("rejection") or {}).get("code"),
            "mark_detail": e.get("mark_detail"),
            "review": e.get("review"),
        } for e in _lad.get("candidates") or []
            if isinstance(e, dict) and not e.get("member")]
        if _rej_rows:
            with st.expander("剔除名单（共 %d 只）"
                             % len(_rej_rows)):
                _p04_show(_rej_rows, [
                    ("chain_id", "链", None),
                    ("symbol", "代码", None),
                    ("name", "名称", None),
                    ("mark_label", "验证状态", None),
                    ("code", "原因码", None),
                    ("mark_detail", "卡点说明", None),
                ])
                for _rr in _rej_rows:
                    if _rr.get("code") != "review_not_clean":
                        continue
                    with st.expander(
                            "复核卡点明细 · %s（review_not_clean）"
                            % (_rr.get("chain_id") or MISSING),
                            expanded=False):
                        _rd = _rr.get("review")
                        if isinstance(_rd, dict):
                            st.write("复核结论：%s（非 MATCH 项如下）"
                                     % (_rd.get("verdict")
                                        or MISSING))
                            _nm = [it for it in
                                   _rd.get("items") or []
                                   if isinstance(it, dict)
                                   and it.get("status") != "MATCH"]
                            _j1_show_review_items(
                                dict(_rd, items=_nm))
                        else:
                            st.write("复核记录：—缺失—（无复核记录）")
    st.markdown("**验证链进度**：发现 %s → 备料研究 %s → "
                "期满验证 %s → 可交付 %s"
                % (_cnt.get("discovered")
                   if _cnt.get("discovered") is not None
                   else MISSING,
                   _cnt.get("research_complete")
                   if _cnt.get("research_complete")
                   is not None else MISSING,
                   _cnt.get("matured")
                   if _cnt.get("matured") is not None
                   else MISSING,
                   _cnt.get("members")
                   if _cnt.get("members") is not None
                   else MISSING))

    # ---- P2 ① 机构动态（核心页首区）：最近净买入 / 净卖出 /
    # 连续净买入 / 异常 + 当日发现事件表（原 A 区内容）。
    with st.expander("① 机构动态", expanded=True):
        _asset_notice("pool_work", "formal_pool")
        _snap4 = _p2_snapshot()
        if isinstance(_snap4, dict) and _snap4.get("available"):
            _dyn = _call(term_rs.dynamics_summary,
                         _snap4.get("results") or []) \
                if term_rs is not None else {}
            if isinstance(_dyn, dict):
                _d1, _d2, _d3, _d4 = st.columns(4)
                _tb = (_dyn.get("top_net_buy") or [{}])[0]
                _ts = (_dyn.get("top_net_sell") or [{}])[0]
                _d1.metric("今日净买入最大",
                           _p04_money(_tb.get("latest_net"))
                           if _tb.get("latest_net") is not None
                           else MISSING)
                _d2.metric("今日净卖出最大",
                           _p04_money(_ts.get("latest_net"))
                           if _ts.get("latest_net") is not None
                           else MISSING)
                _d3.metric("连续净买≥2天",
                           _dyn.get("consecutive_count", 0))
                _d4.metric("异常",
                           _dyn.get("anomaly_count", 0))
                if _dyn.get("top_net_buy"):
                    st.dataframe(pd.DataFrame([
                        {"代码": d.get("symbol") or MISSING,
                         "名称": d.get("name") or MISSING,
                         "分级": d.get("grade") or MISSING,
                         "最新一日净买入（元）":
                             _p04_money(d.get("latest_net")),
                         "最新日": d.get("latest_date") or MISSING}
                        for d in _dyn["top_net_buy"]]),
                        width="stretch")
        disc = _call(getattr(mt_q, "Q_DISCOVERY", None), _CONN) \
            if mt_q is not None else {"available": False}
        disc_rows = []
        if not _unavailable(disc, assets=("pool_work", "formal_pool")):
            disc_rows = _rows(disc, "rows", "events")
            _disc_in = _unwrap(disc)
            st.caption("发现日期：%s｜事件 %s 条（新候选 %s / 更新 %s）"
                       "｜累计发现事件 %s 条｜候选共 %s 只"
                       % (_p04_cell(_val(_disc_in, "date")),
                          _p04_cell(_val(_disc_in, "events")),
                          _p04_cell(_val(_disc_in, "new_candidates")),
                          _p04_cell(_val(_disc_in,
                                          "updated_candidates")),
                          _p04_cell(_val(_disc_in, "total_events")),
                          _p04_cell(_val(_disc_in,
                                          "total_candidates"))))
            st.caption("⚠️ 未验证 — 不可执行")
            for _e in disc_rows:
                if isinstance(_e, dict):
                    _e["_verify_mark"] = _j1_mark(
                        _j1_map, _e.get("candidate_id"),
                        _e.get("chain_id"))
            _p04_show(disc_rows, [
                ("symbol", "代码", None),
                ("name", "名称", None),
                ("market", "市场", None),
                ("discovered_at", "发现日期",
                 lambda v: str(v)[:10] if v else MISSING),
                ("inst_net", "机构净买入（元）", _p04_money),
                ("trigger_condition", "触发原因", None),
                ("source_id", "证据来源", None),
                ("obtained_via", "获取方式", None),
                ("is_new", "新候选",
                 lambda v: MISSING if v is None
                 else ("是" if v else "否")),
                ("_verify_mark", "验证状态", None),
            ])
            if disc_rows:
                with st.expander("① 机构动态详情（原始字段：ID / "
                                 "时间戳 / 证据 JSON 等内部字段）"):
                    _show_rows(disc_rows)

    # ---- P2 ② 候选筛选（核心页第二区）：原 B 区观察池筛选
    # 为底（6 筛选 / 排序 / caption 原样保留），新增 P1 列
    # （分级/评分/筛选理由/主要风险）与 5 个新增筛选（市场/
    # 行业/日期/分级/净额/持续天数，行业复用原所属板块筛选）。
    with st.expander("② 候选筛选", expanded=True):
        _asset_notice("pool_work", "trial_db")
        scr = _call(getattr(mt_q, "Q_SCREEN", None), _CONN) \
            if mt_q is not None else {"available": False}
        pool_rows = []
        if not _unavailable(scr, assets=("pool_work", "trial_db")):
            pool_rows = [dict(r) for r in _rows(scr, "rows", "results")
                         if isinstance(r, dict)]
            _scr_in = _unwrap(scr)
            # A 区最新发现日事件的机构净买入按 candidate_id 关联到
            # 候选行（仅当日有事件的候选有值，其余如实缺失）；派生
            # 展示字段只存于本页副本，不回写后端返回对象之外。
            _inst_by_cand = {}
            for _e in disc_rows:
                if isinstance(_e, dict) \
                        and _e.get("candidate_id") is not None \
                        and _e.get("inst_net") is not None:
                    _inst_by_cand[_e["candidate_id"]] = _e["inst_net"]
            # P2：P1 筛选结果按 candidate_id 合并（分级/评分/
            # 理由/风险/市场/最新净买入/连续净买天数）；筛选
            # 不可用时字段留缺失，不阻塞观察池展示。
            _scr4 = _p2_snapshot()
            _scr_by_id = {}
            if isinstance(_scr4, dict) and _scr4.get("available"):
                for _sr in _scr4.get("results") or []:
                    if isinstance(_sr, dict):
                        _scr_by_id[_sr.get("candidate_id")] = _sr
            for _r in pool_rows:
                _r["_inst_latest"] = _inst_by_cand.get(
                    _r.get("candidate_id"))
                _r["_type_label"] = _P04_TYPE_LABELS.get(
                    str(_r.get("opportunity_type")),
                    _p04_cell(_r.get("opportunity_type")))
                _r["_sector_label"] = _r.get("sector") or MISSING
                _r["_completeness"] = _p04_completeness(_r)
                _r["_review_label"] = _r.get("review_verdict") \
                    or MISSING
                _r["_evidence"] = _p04_evidence(_r)
                _r["_verify_mark"] = _j1_mark(
                    _j1_map, _r.get("candidate_id"),
                    _r.get("chain_id"))
                _tf = (_j1_map.get(_r.get("candidate_id")) or {}) \
                    .get("tracking_facts") or {}
                _r["_board_days"] = _tf.get("board_days")
                _r["_inst_total"] = _tf.get("inst_net_total")
                _r["_last_board"] = _tf.get("last_board_date")
                _r["_chg"] = None
                _sr = _scr_by_id.get(_r.get("candidate_id"))
                if isinstance(_sr, dict):
                    _lv2 = _sr.get("level2") or {}
                    _act = _lv2.get("activity") or {}
                    _con = _lv2.get("consecutive") or {}
                    _r["_p2_grade"] = _sr.get("grade")
                    _r["_p2_score"] = _sr.get("total_score")
                    _r["_p2_reason"] = _sr.get("reason")
                    _r["_p2_risk"] = _sr.get("risk")
                    _r["_p2_market"] = _sr.get("market")
                    _r["_p2_latest_net"] = _act.get("latest_net")
                    _r["_p2_net_buy_days"] = \
                        _con.get("net_buy_days")
                    _r["_p2_grade_label"] = _sr.get("grade") or (
                        "无法评级" if _sr.get("rating_status")
                        == "unrateable" else MISSING)
                else:
                    _r["_p2_grade_label"] = MISSING

            def _p04_filter(label, key, field):
                opts = sorted({_r.get(field) for _r in pool_rows
                               if _r.get(field) is not None})
                if not opts:
                    return None
                return st.multiselect(label, opts, default=opts,
                                      key=key)

            _fc1, _fc2, _fc3, _fc4, _fc5, _fc6 = st.columns(6)
            with _fc1:
                _f_type = _p04_filter("机会类型", "b_f_type",
                                      "_type_label")
            with _fc2:
                _f_sector = _p04_filter("所属板块", "b_f_sector",
                                        "_sector_label")
            with _fc3:
                _f_state = _p04_filter("研究状态", "b_f_state",
                                       "display_state")
            with _fc4:
                _f_comp = _p04_filter("数据完整性", "b_f_comp",
                                      "_completeness")
            with _fc5:
                _f_ev = _p04_filter("机构发现证据", "b_f_ev",
                                    "_evidence")
            with _fc6:
                _f_rev = _p04_filter("备料复核", "b_f_rev",
                                     "_review_label")
            # P2 新增筛选（第二排）：分级 / 市场 / 行情日期 /
            # 最新一日净买入下限 / 连续净买天数下限。行业复用
            # 上排「所属板块」筛选，不重复建控件。
            _fc7, _fc8, _fc9, _fc10, _fc11 = st.columns(5)
            with _fc7:
                _f_grade = _p04_filter("分级（P1）", "b_f_grade",
                                       "_p2_grade_label")
            with _fc8:
                _f_market = _p04_filter("市场", "b_f_market",
                                        "_p2_market")
            with _fc9:
                _f_date = _p04_filter("行情日期", "b_f_date",
                                      "data_date")
            with _fc10:
                _f_min_net = st.number_input(
                    "最新净买入下限（万元）", min_value=0.0,
                    value=0.0, step=100.0, key="b_f_min_net")
            with _fc11:
                _f_min_days = st.number_input(
                    "连续净买天数下限（天）", min_value=0,
                    value=0, step=1, key="b_f_min_days")
            shown = []
            for _r in pool_rows:
                if _f_type is not None \
                        and _r.get("_type_label") not in _f_type:
                    continue
                if _f_sector is not None \
                        and _r.get("_sector_label") not in _f_sector:
                    continue
                if _f_state is not None \
                        and _r.get("display_state") not in _f_state:
                    continue
                if _f_comp is not None \
                        and _r.get("_completeness") not in _f_comp:
                    continue
                if _f_ev is not None \
                        and _r.get("_evidence") not in _f_ev:
                    continue
                if _f_rev is not None \
                        and _r.get("_review_label") not in _f_rev:
                    continue
                if _f_grade is not None \
                        and _r.get("_p2_grade_label") not in _f_grade:
                    continue
                if _f_market is not None \
                        and _r.get("_p2_market") not in _f_market:
                    continue
                if _f_date is not None \
                        and _r.get("data_date") not in _f_date:
                    continue
                if _f_min_net and _f_min_net > 0 \
                        and (_r.get("_p2_latest_net") is None
                             or _r.get("_p2_latest_net")
                             < _f_min_net * 10000.0):
                    continue
                if _f_min_days and _f_min_days > 0 \
                        and (_r.get("_p2_net_buy_days") is None
                             or _r.get("_p2_net_buy_days")
                             < _f_min_days):
                    continue
                shown.append(_r)
            shown = _p04_sorted(shown)
            st.caption("筛选后 %d / 共 %d 只｜排序：研究进度 → "
                       "行情日期 → 候选编号"
                       % (len(shown), len(pool_rows)))
            if shown:
                st.dataframe(pd.DataFrame(_p04_frame(shown, [
                    # 实拍缺陷修复（2026-12-07）：代码/名称置于
                    # 表首两列，交易员第一眼即可辨认标的；两列
                    # 恒以字符串呈现（UI-08 全字符串口径，保
                    # 前导零且与 pyarrow 序列化兼容）。
                    ("symbol", "代码",
                     lambda v: MISSING if v is None else str(v)),
                    ("name", "名称",
                     lambda v: MISSING if v is None else str(v)),
                    ("_p2_grade_label", "分级", None),
                    ("_p2_score", "评分",
                     lambda v: MISSING if v is None
                     else ("%.1f" % v)),
                    ("chain_id", "链", None),
                    ("_type_label", "机会类型", None),
                    ("_inst_latest", "机构净买入·最新发现日（元）",
                     _p04_money),
                    ("_sector_label", "所属板块", None),
                    ("latest_close", "最新收盘价",
                     lambda v: MISSING if v is None else str(v)),
                    ("_chg", "涨跌幅", None),
                    ("data_date", "行情日期", None),
                    ("_completeness", "完整性", None),
                    ("display_state", "研究状态", None),
                    ("decision", "研究决策", None),
                    ("_review_label", "备料复核", None),
                    ("_verify_mark", "验证状态", None),
                    ("_board_days", "累计上榜天数", None),
                    ("_inst_total", "机构累计净买入（元）", None),
                    ("_last_board", "最近上榜日期", None),
                    ("_p2_reason", "筛选理由", None),
                    ("_p2_risk", "主要风险", None),
                ])), width="stretch")
            elif pool_rows:
                st.warning("筛选结果为空：候选数据存在（共 %d 个），"
                           "当前筛选未匹配任何候选——与「暂无可用"
                           "数据」不同，请调整筛选"
                           % len(pool_rows))
            else:
                st.write("暂无可用数据")
            st.caption("运行号：%s｜备料 asof：%s｜"
                       "行情截至：%s｜发现截至：%s"
                       % (_val(_scr_in, "run_id", "run_no") or MISSING,
                          _val(_scr_in, "asof_date", "asof")
                          or MISSING,
                          _val(_scr_in, "bars_asof") or MISSING,
                          _val(_scr_in, "events_asof") or MISSING))

    # ---- P2 ③ 个股研究（新）：候选档案。候选下拉 + 档案：
    # 表头（代码/名称/分级/总分/板块/市场）、筛选理由与主要
    # 风险（P1 输出）、机构变化 / 价格走势 / 行业表现 / 风险
    # / 证据来源（五维拆解 + 原始机构事件表，评分可追溯到
    # 原始证据）。01 A 名单「打开个股研究档案」落到这里时
    # 自动展开并预选该候选。
    # 注意：04 页顶已把 mt_focus_candidate pop 为 _focus_cand
    # （并写入链路追踪 t_id），此处直接用 _focus_cand；再读
    # session_state 必然读空（01 跳转会失效）。
    _focus = _focus_cand
    _snap4b = _p2_snapshot()
    _res4 = []
    if isinstance(_snap4b, dict) and _snap4b.get("available"):
        _res4 = [r for r in _snap4b.get("results") or []
                 if isinstance(r, dict)]
    _res_by_chain = {}
    for _r in _res4:
        if _r.get("candidate_id") is not None:
            _res_by_chain["MF-%s" % _r.get("candidate_id")] = _r
    _auto3 = bool(_focus and _focus in _res_by_chain)
    with st.expander("③ 个股研究", expanded=_auto3):
        if not _res4:
            st.write("暂无筛选结果：研究筛选不可用或池为空。")
        else:
            _chains3 = list(_res_by_chain.keys())

            def _fmt3(cid):
                _rr = _res_by_chain.get(cid) or {}
                _g = _rr.get("grade") or "无法评级"
                _s = _rr.get("total_score")
                return "%s %s（%s%s）" % (
                    _rr.get("symbol") or MISSING,
                    _rr.get("name") or "",
                    _g,
                    (" %.1f" % _s) if _s is not None else "")

            _idx3 = _chains3.index(_focus) if _auto3 else 0
            _pick3 = st.selectbox("候选", _chains3, index=_idx3,
                                  format_func=_fmt3,
                                  key="w_p2_dossier_pick")
            _r3 = _res_by_chain.get(_pick3) or {}
            st.markdown("**%s %s** ｜ 分级 %s ｜ 评分 %s ｜ "
                        "板块 %s ｜ 市场 %s"
                        % (_r3.get("symbol") or MISSING,
                           _r3.get("name") or "",
                           _r3.get("grade") or (
                               "无法评级" if _r3.get(
                                   "rating_status") == "unrateable"
                               else MISSING),
                           ("%.1f" % _r3.get("total_score"))
                           if _r3.get("total_score") is not None
                           else MISSING,
                           _r3.get("sector") or MISSING,
                           _r3.get("market") or MISSING))
            st.write("筛选理由：%s" % (_r3.get("reason") or MISSING))
            st.write("主要风险：%s" % (_r3.get("risk") or MISSING))
            _lv2 = _r3.get("level2") or {}
            _lv3 = _r3.get("level3") or {}
            _wins = _lv2.get("windows") or {}
            _win_rows = []
            for _w in (1, 3, 5, 10):
                _wd = _wins.get(_w) or _wins.get(str(_w)) or {}
                _net = _wd.get("net")
                _cov = _wd.get("coverage_days")
                _exp = _wd.get("expected_days")
                _win_rows.append({
                    "窗口": "最近 %d 个交易日" % _w,
                    "机构净买入（元）": _p04_money(_net),
                    "覆盖": ("%s/%s 天" % (_cov, _exp))
                    if _cov is not None else MISSING,
                })
            st.markdown("**机构变化**")
            st.dataframe(pd.DataFrame(_win_rows),
                         width="stretch")
            _con3 = _lv2.get("consecutive") or {}
            _act3 = _lv2.get("activity") or {}
            _bsc = _lv2.get("buy_sell_change") or {}
            _c1, _c2, _c3, _c4 = st.columns(4)
            _c1.metric("连续净买天数",
                       _con3.get("net_buy_days")
                       if _con3.get("net_buy_days") is not None
                       else MISSING)
            _c2.metric("连续上榜天数",
                       _con3.get("appear_days")
                       if _con3.get("appear_days") is not None
                       else MISSING)
            _c3.metric("最新一日净买入",
                       _p04_money(_act3.get("latest_net")))
            _c4.metric("买卖变化（近3日-前3日）",
                       _p04_money(_bsc.get("change")))
            _trend = _lv3.get("trend") or {}
            _ind = _lv3.get("industry") or {}
            st.markdown("**价格走势**")
            st.dataframe(pd.DataFrame([{
                "收盘": _trend.get("close")
                if _trend.get("close") is not None else MISSING,
                "MA20": _trend.get("ma20")
                if _trend.get("ma20") is not None else MISSING,
                "MA60": _trend.get("ma60")
                if _trend.get("ma60") is not None else MISSING,
                "20日收益": _trend.get("ret_20d")
                if _trend.get("ret_20d") is not None else MISSING,
                "趋势分": _trend.get("score")
                if _trend.get("score") is not None else MISSING,
            }]), width="stretch")
            st.markdown("**行业表现**")
            st.dataframe(pd.DataFrame([{
                "板块": _r3.get("sector") or MISSING,
                "板块中位收益": _ind.get("sector_median_ret")
                if _ind.get("sector_median_ret") is not None
                else MISSING,
                "池中位收益": _ind.get("pool_median_ret")
                if _ind.get("pool_median_ret") is not None
                else MISSING,
                "行业分": _ind.get("score")
                if _ind.get("score") is not None else MISSING,
            }]), width="stretch")
            st.markdown("**风险**")
            _flags = _lv3.get("risk_flags") or []
            _contr = _lv3.get("contrary") or []
            if _flags or _contr:
                st.write("风险信号：%s" % ("；".join(
                    str(x) for x in _flags) if _flags else "无"))
                st.write("反向证据：%s" % ("；".join(
                    str(x) for x in _contr) if _contr else "无"))
            else:
                st.write("无风险信号与反向证据。")
            st.markdown("**证据来源（评分可追溯）**")
            _cfg3 = _call(getattr(term_rs, "load_config", None)) \
                if term_rs is not None else None
            _wts = {}
            if isinstance(_cfg3, dict):
                _wts = _cfg3.get("weights") or {}
            if not _wts:
                _wts = {"net_buy_strength": 30,
                        "persistence": 25,
                        "trend_relative_strength": 20,
                        "industry": 15, "data_quality": 10}
            _dim_rows = []
            for _dn, _dd in (_r3.get("dimensions") or {}).items():
                _ev = _dd.get("evidence") if isinstance(_dd, dict) \
                    else None
                # evidence 为 dict（窗口/数值明细），进表前须序
                # 列化为字符串，否则 pyarrow 无法序列化该列。
                if isinstance(_ev, dict):
                    try:
                        _ev = json.dumps(_ev, ensure_ascii=False,
                                         default=str)
                    except Exception:  # noqa: BLE001
                        _ev = str(_ev)
                elif _ev is None:
                    _ev = MISSING
                else:
                    _ev = str(_ev)
                _dim_rows.append({
                    "维度": _dn,
                    "权重": _wts.get(_dn, MISSING),
                    "分数": ("%.1f" % _dd.get("score"))
                    if isinstance(_dd, dict)
                    and _dd.get("score") is not None else MISSING,
                    "证据摘要": _ev,
                })
            if _dim_rows:
                st.dataframe(pd.DataFrame(_dim_rows),
                             width="stretch")
            _ev_rows = _call(term_rs.inst_daily_rows, _CONN,
                             _r3.get("symbol"), 10) \
                if term_rs is not None else []
            if _ev_rows:
                st.dataframe(pd.DataFrame([
                    {"日期": e.get("date") or MISSING,
                     "机构买入（元）": _p04_money(e.get("inst_buy")),
                     "机构卖出（元）": _p04_money(e.get("inst_sell")),
                     "机构净买入（元）": _p04_money(e.get("inst_net")),
                     "trade_id": e.get("trade_id") or MISSING,
                     "来源": e.get("source") or MISSING}
                    for e in _ev_rows]), width="stretch")
                st.caption("原始机构事件（inst_lhb_daily）——"
                           "每条评分的证据入口。")
            else:
                st.write("原始机构事件：—缺失—")

    # ---- P2 ④ 观察跟踪（新）：加入观察 / 记录判断 / 设置
    # 复查日期 / 归档。最小可用：观察标记与判断记录落库
    # （store.research_watch，与既有研究链写同库同路径）；
    # 判断历史版本化留 P3。
    with st.expander("④ 观察跟踪", expanded=False):
        _wconn = _p2_watch_conn()
        if _wconn is None or term_store is None:
            st.write("观察跟踪不可用：存储层未就绪。")
        else:
            # flash 消息：写操作后 rerun 刷新列表，成功提示经
            # session_state 跨 rerun 保留一次（否则 rerun 后
            # 提示即消失）。
            _flash = st.session_state.pop("w_p2_watch_flash", None)
            if _flash:
                st.success(_flash)
            try:
                _watch_rows = term_store.list_watch(_wconn)
            except Exception:  # noqa: BLE001
                st.write("观察清单暂不可用。")
                _watch_rows = []
            if _watch_rows:
                st.dataframe(pd.DataFrame([
                    {"链": w.get("chain_id") or MISSING,
                     "代码": w.get("symbol") or MISSING,
                     "名称": w.get("name") or MISSING,
                     "分级": w.get("grade") or MISSING,
                     "评分": ("%.1f" % w.get("total_score"))
                     if w.get("total_score") is not None
                     else MISSING,
                     "状态": w.get("status") or MISSING,
                     "判断": w.get("judgment") or MISSING,
                     "复查日期": w.get("review_date") or MISSING,
                     "更新时间": w.get("updated_at") or MISSING}
                    for w in _watch_rows]), width="stretch")
            else:
                st.write("观察清单为空。")
            st.markdown("**加入观察**")
            if _res4:
                _w_chains = list(_res_by_chain.keys())

                def _fmtw(cid):
                    _rr = _res_by_chain.get(cid) or {}
                    _g = _rr.get("grade") or "无法评级"
                    return "%s %s（%s）" % (
                        _rr.get("symbol") or MISSING,
                        _rr.get("name") or "", _g)

                _w_pick = st.selectbox("候选", _w_chains,
                                       format_func=_fmtw,
                                       key="w_p2_watch_pick")
                _w_judg = st.text_input("判断", key="w_p2_watch_judg")
                _w_rev = st.text_input("复查日期（YYYY-MM-DD）",
                                       key="w_p2_watch_rev")
                if st.button("加入观察", key="w_p2_watch_add"):
                    _wr = _res_by_chain.get(_w_pick) or {}
                    term_store.add_watch(
                        _wconn, _w_pick,
                        candidate_id=_wr.get("candidate_id"),
                        symbol=_wr.get("symbol"),
                        name=_wr.get("name"),
                        grade=_wr.get("grade"),
                        total_score=_wr.get("total_score"),
                        judgment=_w_judg or None,
                        review_date=_w_rev or None)
                    st.session_state["w_p2_watch_flash"] = \
                        "已加入观察：%s" % _w_pick
                    st.rerun()
            st.markdown("**记录判断 / 设置复查日期 / 归档**")
            if _watch_rows:
                _item_ids = [w.get("chain_id") for w in _watch_rows
                             if w.get("chain_id")]
                _item = st.selectbox("观察项", _item_ids,
                                     key="w_p2_watch_item")
                _u_judg = st.text_input("判断",
                                        key="w_p2_watch_upd_judg")
                _u_rev = st.text_input("复查日期（YYYY-MM-DD）",
                                       key="w_p2_watch_upd_rev")
                if st.button("更新观察", key="w_p2_watch_upd"):
                    term_store.update_watch(
                        _wconn, _item,
                        judgment=_u_judg or None,
                        review_date=_u_rev or None)
                    st.session_state["w_p2_watch_flash"] = \
                        "已更新观察：%s" % _item
                    st.rerun()
                if st.button("归档所选观察",
                             key="w_p2_watch_arch"):
                    term_store.archive_watch(_wconn, _item)
                    st.session_state["w_p2_watch_flash"] = \
                        "已归档：%s" % _item
                    st.rerun()

    with st.expander("复核记录与候选对照", expanded=False):
        res = _call(getattr(mt_q, "Q_RESEARCH", None), _CONN) \
            if mt_q is not None else {"available": False}
        review_rows = []
        if not _unavailable(res, assets=("trial_db", "pool_work",
                                         "pilot")):
            review_rows = _rows(res, "rows", "candidates")
            _res_in = _unwrap(res)
            st.caption("正式晋升判定：%s｜%s"
                       % (_val(_res_in, "judge_status") or MISSING,
                          _val(_res_in, "judge_note") or MISSING))
            st.caption("正式判定记录 %s 条"
                       % (_p04_cell(_val(_res_in,
                                          "formal_decisions"))))
            # C 区复核表同类补齐（2026-12-07 实拍缺陷同批排查）：
            # 复核行本身只有 chain/candidate_id、无代码/名称，
            # 按 chain_id 从 B 区观察池行（候选原件）只读关联
            # 代码/名称展示列；池内无对应行时如实缺失，不猜测。
            _sym_by_chain = {}
            for _r in pool_rows:
                if isinstance(_r, dict) and _r.get("chain_id"):
                    _sym_by_chain[_r["chain_id"]] = _r
            for _e in review_rows:
                if isinstance(_e, dict):
                    _e["_verify_mark"] = _j1_mark(
                        _j1_map, _e.get("candidate_id"),
                        _e.get("chain_id"))
                    _src = _sym_by_chain.get(_e.get("chain_id")) \
                        or {}
                    _e["_symbol"] = _src.get("symbol")
                    _e["_name"] = _src.get("name")
            _VERDICT_RANK = {"blocked_upstream": 0,
                             "unreviewable": 1,
                             "unexplained": 2,
                             "explained": 3,
                             "clean": 4}
            _rev_sorted = sorted(
                review_rows,
                key=lambda r: _VERDICT_RANK.get(
                    str(r.get("verdict")) if isinstance(r, dict)
                    else "", 5)
                if isinstance(r, dict) else 5)
            _p04_show(_rev_sorted, [
                ("chain_id", "链", None),
                ("candidate_id", "候选 ID",
                 lambda v: MISSING if v is None else str(v)),
                ("_symbol", "代码",
                 lambda v: MISSING if v is None else str(v)),
                ("_name", "名称",
                 lambda v: MISSING if v is None else str(v)),
                ("verdict", "复核结论", None),
                ("reviewer", "复核方", None),
                ("reviewed_at", "复核时间",
                 lambda v: str(v)[:19] if v else MISSING),
                ("discrepancies", "差异项数",
                 lambda v: MISSING if v is None
                 else str(len(v) if isinstance(v, list) else v)),
                ("_verify_mark", "验证状态", None),
            ])
            for _e in _rev_sorted:
                if not isinstance(_e, dict):
                    continue
                with st.expander(
                        "复核明细 · %s · %s"
                        % (_e.get("chain_id") or MISSING,
                           _e.get("verdict") or MISSING),
                        expanded=False):
                    _j1_show_review_items({
                        "verdict": _e.get("verdict"),
                        "reviewer": _e.get("reviewer"),
                        "reviewed_at": _e.get("reviewed_at"),
                        "asof_date": _val(_res_in, "asof_date",
                                          "asof"),
                        "items": _e.get("items"),
                        "discrepancies": _e.get("discrepancies"),
                    })
            _pool_chains = {r.get("chain_id") for r in pool_rows
                            if r.get("chain_id")}
            _rev_chains = {r.get("chain_id") for r in review_rows
                           if isinstance(r, dict) and r.get("chain_id")}
            if _pool_chains and _rev_chains:
                _inter = sorted(_pool_chains & _rev_chains)
                _only_pool = sorted(_pool_chains - _rev_chains)
                _only_rev = sorted(_rev_chains - _pool_chains)
                st.markdown("**候选对照**：交集 %d｜池内未复核 %d｜"
                            "复核不在池 %d"
                            % (len(_inter), len(_only_pool),
                               len(_only_rev)))
                with st.expander("候选对照明细（交集 / 差集链清单）"):
                    def _marked(chains):
                        return "、".join(
                            "%s（%s）" % (c, _j1_mark(_j1_map, c))
                            for c in chains)
                    st.write("交集：%s" % (_marked(_inter) or "无"))
                    st.write("池内未复核：%s"
                             % (_marked(_only_pool) or "无"))
                    st.write("复核不在池：%s"
                             % (_marked(_only_rev) or "无"))
            else:
                st.write("候选对照：暂无数据")
    _asset_notice("pilot")
    st.markdown("**统一订单草稿出口**")
    if pool_rows:
        _by_chain = {}
        for _r in pool_rows:
            if _r.get("chain_id"):
                _by_chain[_r["chain_id"]] = _r

        def _pick_label(_cid):
            _r = _by_chain.get(_cid) or {}
            return "%s · %s %s（%s｜%s）" % (
                _cid, _r.get("symbol") or MISSING,
                _r.get("name") or MISSING,
                _r.get("display_state") or MISSING,
                _j1_mark(_j1_map, _r.get("candidate_id"), _cid))

        sel_chain = st.selectbox(
            "选择候选", list(_by_chain),
            format_func=_pick_label, key="c_pick")
        sel = _by_chain.get(sel_chain) or {}
        doss = _call(getattr(mt_q, "Q_RESEARCH", None),
                     _CONN, sel_chain) \
            if mt_q is not None and sel_chain \
            else {"available": False}
        _doss_in = _unwrap(doss) if isinstance(doss, dict) \
            else {}
        research_ok = isinstance(_doss_in, dict) \
            and _doss_in.get("available") is not False \
            and ("dossier" in _doss_in or "mf41" in _doss_in)
        blockers = _p04_draft_blockers(sel, research_ok)
        st.markdown("chain 三级 ID："
                    "发现链 **%s**｜备料 **%s**｜研究档案 **%s**"
                    % (sel_chain or MISSING,
                       str(sel.get("candidate_id"))
                       if sel.get("candidate_id") is not None
                       else MISSING,
                       sel_chain if research_ok else MISSING))
        if blockers:
            st.warning("⚠️ 草稿生成前校验未通过：%s"
                       % "；".join(blockers))
        else:
            st.success("🟢 草稿生成前校验通过")
        if st.button("生成订单草稿并跳 02 页下单票"):
            if blockers:
                st.error("已阻断，未生成草稿：%s"
                         % "；".join(blockers))
            else:
                st.session_state["mt_draft"] = {
                    "symbol": sel.get("symbol"),
                    "account": "sim_a",
                    "chain_discovery": sel_chain,
                    "chain_brief": str(sel.get("candidate_id")),
                    "chain_research": sel_chain}
                st.session_state["mt_goto"] = PAGES[1]
                st.success("草稿已生成，已切换到 02 页下单票")
    else:
        st.info("暂无可用候选数据")
    st.markdown("---")
    st.write("**研究链写操作**")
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
    st.markdown("**链路追踪**")
    trace_id = st.text_input("链路追踪 ID（chain / order / 任意 ID）",
                             key="t_id")
    if trace_id:
        tr = _call(getattr(mt_q, "Q_CHAIN_TRACE", None),
                   _CONN, trace_id) if mt_q is not None else \
            {"available": False}
        if not _unavailable(tr):
            _show_rows(_rows(tr, "rows", "steps")
                       or ([tr] if isinstance(tr, dict) else []))
