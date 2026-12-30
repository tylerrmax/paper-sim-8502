#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 研究筛选：三级筛选、候选分级、可解释评分（用户 2026-12-30 21:45 定方案）。

层级（方案 §2）：
- 第一层 数据过滤：P0 已落地（去重三态 mf-dedup-2.0、来源/规则版本
  落字、三日态区分），本模块复用，不重写。
- 第二层 机构筛选：净买入（机构专用席位买入额 − 卖出额）、连续
  净买入、近期活跃度、买卖变化 -> 机构候选池。
- 第三层 综合研究：行业强度、相对强度、趋势、风险及反向证据
  -> 优先研究名单。

评分（方案 §4）：可解释的研究优先级评分，满分 100。
维度与初始权重（待验证配置，见 config/research_screening.yaml）：
机构净买入强度 30、机构行为持续性 25、股价趋势与相对强度 20、
行业表现 15、数据质量 10。缺失关键数据时标记无法评级，不给分。
分级 A/B/C/D 只表示研究优先级，不代表买入建议或收益保证。

硬规则（方案 §2 重点规则）：
- 机构净买入 = 机构专用席位买入额 − 卖出额。
- 近 1、3、5、10 个交易日净买入同时算；窗口按交易日定义并记
  覆盖天数；缺失记 None 不记 0（P0 已验证 10 日窗口常因上榜
  天数不足为 None）。
- 区分连续净买入与连续上榜（复用 engine.inst_lhb.consecutive_detail）。
- 单日与多日累计不重复计：窗口净买入只读 inst_lhb_daily（一行
  一 (date, symbol)，P0 聚合已取 1d 优先），按不同日期求和；
  池事件聚合另走 dedup_inst_events 三态去重（mf-dedup-2.0），
  同一事件只贡献一次净额；两路不混加，绝不重复抬高评分。
- 无法确认重复身份的记录单独标注（dedup uncertain），不虚增确定性。
- 机构席位记录数不得当作机构家数（只记 seat_*_records 条数，
  不换算家数、不展示家数）。
- 龙虎榜只反映披露范围内的席位活动，不代表全部机构资金（理由/
  风险与证据中明示口径）。
- 同一底层数据源的多个接口不能算独立验证：live/stored 同源
  （independence_group 均为 eastmoney_dc），独立来源数恒为 1，
  不得算两次验证。

边界：
- 本模块只产研究证据与优先级分数，不产任何交易指令；输出经
  research.assert_no_instruction_keys 拦截（禁 buy/sell 等裸键，
  本模块证据键一律用 inst_buy/inst_sell/net_buy 等全名）。
- 不改交易功能、不改 mf-tier-1.0、不改页面（P2）。
- compute() 类函数为纯计算（除 run_priority_report 的落库外）；
  数据不足时子项记 None，不记 0 充数；维度缺失时总分在可用维度
  上按权重重归一（并明示缺失维度），不以缺失冒充低分。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import date, timedelta

CONFIG_VERSION = "mf-screen-1.0"
DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "research_screening.yaml")

WINDOWS = (1, 3, 5, 10)

# 评分维度（与配置 weights 键一致）
DIMENSIONS = ("net_buy_strength", "persistence",
              "trend_relative_strength", "industry", "data_quality")

GRADES = ("A", "B", "C", "D")


def _now_iso():
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def load_config(path=None):
    """读研究筛选配置（YAML），校验后返回 dict。

    校验：version 须为 mf-screen-1.0；weights 五维齐全且合计 100；
    grades/exclusions/risk_flags/trend/data_quality 键齐全。
    缺失/非法抛 ValueError（fail-closed，不用默认权重静默跑）。
    """
    import yaml
    p = path or DEFAULT_CONFIG_PATH
    with open(p, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if cfg.get("version") != CONFIG_VERSION:
        raise ValueError(
            "research screening config version mismatch: %r (want %r)"
            % (cfg.get("version"), CONFIG_VERSION))
    weights = cfg.get("weights") or {}
    if set(weights) != set(DIMENSIONS):
        raise ValueError(
            "weights must cover exactly %s, got %s"
            % (sorted(DIMENSIONS), sorted(weights)))
    total = sum(float(v) for v in weights.values())
    if abs(total - 100.0) > 1e-9:
        raise ValueError("weights must sum to 100, got %r" % total)
    for key in ("net_buy_bands", "persistence_bands",
                "relative_strength_bands", "industry_bands", "grades",
                "exclusions", "risk_flags", "trend", "data_quality"):
        if key not in cfg:
            raise ValueError("research screening config missing key: %s"
                             % key)
    return cfg


def _band_score(bands, value):
    """按分档取分：bands 按 min 降序；返回首个 value >= min 的 score；
    全部不满足返回 bands 最后一档 score - 15（兜底低分，档外更低），
    但不得低于 0。value 为 None 时返回 None（缺失不记分）。"""
    if value is None:
        return None
    ordered = sorted(bands, key=lambda b: float(b["min"]), reverse=True)
    for b in ordered:
        if value >= float(b["min"]):
            return float(b["score"])
    return max(0.0, float(ordered[-1]["score"]) - 15.0)


# ---------------------------------------------------------------------------
# 交易日与窗口净买入（第二层输入）
# ---------------------------------------------------------------------------
def _is_trading_day(d, market="SH"):
    """日历判定（market_first.calendar.is_trading_day(market, date)）；
    未知返回 None。"""
    try:
        from market_first import calendar as _cal
        return _cal.is_trading_day(market, d)
    except Exception:  # noqa: BLE001 - 日历不可用时返回 None 走回退
        return None


def trading_days_upto(asof, n, market="SH", sim_conn=None):
    """asof（含）往前 N 个交易日（升序）。

    优先用 market_first.calendar；日历未知/未覆盖时回退到
    inst_lhb_fetch_days 成功日序列（数据自带的交易日序列）。
    返回不足 N 个时如实返回已有个数（调用方按覆盖记 None）。
    asof 可为 date 或 'YYYY-MM-DD' 字符串。
    """
    if isinstance(asof, str):
        asof_d = date.fromisoformat(asof[:10])
    else:
        asof_d = asof
    out = []
    d = asof_d
    calendar_usable = False
    for _ in range(60):
        r = _is_trading_day(d, market)
        if r is None:
            break
        calendar_usable = True
        if r is True:
            out.append(d)
            if len(out) >= n:
                break
        d -= timedelta(days=1)
    if calendar_usable:
        return sorted(out)
    # 日历未知：回退 fetch_days 成功日
    if sim_conn is not None:
        try:
            rows = sim_conn.execute(
                "SELECT date FROM inst_lhb_fetch_days"
                " WHERE state<>'failed' AND date<=?"
                " ORDER BY date DESC LIMIT ?",
                (asof_d.isoformat(), n)).fetchall()
            return sorted(r[0] for r in rows)
        except sqlite3.Error:
            return []
    return sorted(out)


def window_net_buy(sim_conn, symbol, asof, window, trading_days=None,
                   market="SH"):
    """单窗口净买入。返回 dict：
    net（元；覆盖满窗口才有值，否则 None）、coverage_days（该标的
    在窗口内有 inst_lhb_daily 行的天数）、expected_days（窗口交易
    日数）、covered_dates、expected_dates、window。

    规则：窗口 = asof 往前 window 个交易日；覆盖须满 window 天
    才有 net（缺失记 None 不记 0）；单日/多日不重复计——
    inst_lhb_daily 一行一 (date, symbol)，按不同日期求和。
    """
    if trading_days is None:
        trading_days = trading_days_upto(asof, window, market,
                                         sim_conn=sim_conn)
    expected = [d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
                for d in trading_days]
    expected = expected[-window:]
    covered = []
    net = 0.0
    for d in expected:
        row = sim_conn.execute(
            "SELECT inst_net FROM inst_lhb_daily WHERE symbol=? AND date=?",
            (symbol, d)).fetchone()
        if row is not None and row[0] is not None:
            covered.append(d)
            net += float(row[0])
    full = len(covered) == len(expected) and len(expected) == window
    return {
        "window": window,
        "net": net if full else None,
        "coverage_days": len(covered),
        "expected_days": len(expected),
        "covered_dates": covered,
        "expected_dates": expected,
        "full_coverage": full,
    }


def compute_window_net_buys(sim_conn, symbol, asof, windows=WINDOWS,
                            market="SH"):
    """近 1/3/5/10 个交易日净买入（同时算）。返回 {window: {...}}。

    各窗口独立按交易日定义；10 日窗口常因上榜天数不足为 None，
    属实（不以 5d/3d 值冒充 10d）。
    """
    out = {}
    max_w = max(windows)
    all_days = trading_days_upto(asof, max_w, market, sim_conn=sim_conn)
    for w in windows:
        out[w] = window_net_buy(sim_conn, symbol, asof, w,
                                trading_days=all_days, market=market)
    return out


def longest_available_window(window_net_buys):
    """最长可用窗口（net 非 None 的最大 window）及其 net；全无返回
    (None, None)。"""
    for w in sorted(window_net_buys, reverse=True):
        net = window_net_buys[w].get("net")
        if net is not None:
            return w, net
    return None, None


# ---------------------------------------------------------------------------
# 第二层：机构筛选
# ---------------------------------------------------------------------------
def compute_level2(sim_conn, symbol, asof, config, market="SH",
                   calendar=None):
    """第二层机构筛选。返回 dict（含 evidence，可直接进报告）：

    windows：1/3/5/10 交易日净买入（各带 net/coverage/full_coverage）
    longest_window / longest_net：最长可用窗口及其净买入
    consecutive：consecutive_detail（连续净买/连续上榜 + 确定性）
    activity：近期活跃度（近 10 交易日上榜天数、上榜率、最新净买）
    buy_sell：最新一日买卖拆分与买卖变化（3d 环比）
    has_net_buy_evidence：近 10 交易日是否有一日净买入 > 0
    data_anomaly：净买入数据异常（inst_buy/inst_sell < 0 等）+ 明细
    """
    windows = compute_window_net_buys(sim_conn, symbol, asof,
                                      market=market)
    lw, lnet = longest_available_window(windows)

    # 连续天数（复用 engine.inst_lhb，区分连续净买与连续上榜）
    try:
        from engine import inst_lhb as _lhb
        consec = _lhb.consecutive_detail(sim_conn, symbol,
                                         upto_date=str(asof)[:10],
                                         calendar=calendar)
    except Exception as e:  # noqa: BLE001 - 连续计算失败记入 evidence
        consec = {"appear_days": 0, "appear_certain": False,
                  "net_buy_days": 0, "net_buy_certain": False,
                  "missing_dates": [], "calendar_ok": False,
                  "uncertainty": "consecutive_error: %s" % e}

    # 近期活跃度：近 10 交易日上榜天数（以 inst_lhb_daily 行为准）
    days10 = trading_days_upto(asof, 10, market, sim_conn=sim_conn)
    listed_days = 0
    latest_net = None
    latest_date = None
    latest_buy = None
    latest_sell = None
    for d in days10:
        ds = d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
        row = sim_conn.execute(
            "SELECT inst_net, inst_buy, inst_sell FROM inst_lhb_daily"
            " WHERE symbol=? AND date=?", (symbol, ds)).fetchone()
        if row is not None:
            listed_days += 1
            latest_net = float(row[0]) if row[0] is not None else None
            latest_buy = float(row[1]) if row[1] is not None else None
            latest_sell = float(row[2]) if row[2] is not None else None
            latest_date = ds
    activity = {
        "listed_days_10d": listed_days,
        "listed_rate_10d": (listed_days / len(days10) if days10 else None),
        "trading_days_10d": len(days10),
        "latest_date": latest_date,
        "latest_net": latest_net,
        "latest_inst_buy": latest_buy,
        "latest_inst_sell": latest_sell,
    }

    # 买卖变化：近 3 日净买 vs 再前 3 日净买（各须满覆盖，否则 None）
    change = _net_buy_change(sim_conn, symbol, asof, market)

    # 近 10 交易日是否有一日净买入 > 0（D 排除判定用）
    has_evidence = False
    anomaly = {"anomaly": False, "details": []}
    for d in days10:
        ds = d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
        row = sim_conn.execute(
            "SELECT inst_buy, inst_sell, inst_net FROM inst_lhb_daily"
            " WHERE symbol=? AND date=?", (symbol, ds)).fetchone()
        if row is None:
            continue
        b, s, n = row
        if b is not None and float(b) < 0:
            anomaly["anomaly"] = True
            anomaly["details"].append("%s inst_buy<0" % ds)
        if s is not None and float(s) < 0:
            anomaly["anomaly"] = True
            anomaly["details"].append("%s inst_sell<0" % ds)
        if n is not None and float(n) > 0:
            has_evidence = True

    return {
        "windows": windows,
        "longest_window": lw,
        "longest_net": lnet,
        "consecutive": consec,
        "activity": activity,
        "buy_sell_change": change,
        "has_net_buy_evidence": has_evidence,
        "data_anomaly": anomaly,
    }


def _net_buy_change(sim_conn, symbol, asof, market="SH"):
    """买卖变化：近 3 交易日净买 − 再前 3 交易日净买。
    任一 3 日段不满覆盖即 None（缺失不记 0）。"""
    days = trading_days_upto(asof, 6, market, sim_conn=sim_conn)
    if len(days) < 6:
        return {"change": None, "recent_3d": None, "prior_3d": None,
                "reason": "insufficient_trading_days"}
    recent = days[-3:]
    prior = days[-6:-3]

    def _sum(ds):
        total = 0.0
        for d in ds:
            s = d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
            row = sim_conn.execute(
                "SELECT inst_net FROM inst_lhb_daily"
                " WHERE symbol=? AND date=?", (symbol, s)).fetchone()
            if row is None or row[0] is None:
                return None
            total += float(row[0])
        return total

    r = _sum(recent)
    p = _sum(prior)
    if r is None or p is None:
        return {"change": None, "recent_3d": r, "prior_3d": p,
                "reason": "partial_coverage"}
    return {"change": r - p, "recent_3d": r, "prior_3d": p,
            "reason": None}


# ---------------------------------------------------------------------------
# 质量判定接线（P0 交接项 #1：逐事件 assess）
# ---------------------------------------------------------------------------
def quality_facts_for_event(event_row, asof):
    """为一条 discovery_event 组装 quality.classify_quality 的 facts
   （纯计算，不写库）。event_row 为 discovery_events 行 dict。

    - has_conflict：False（inst 单源，live/stored 同源不算双源，
      无从冲突；双源核验缺省不构成冲突）。
    - is_missing：False（事件行存在）。
    - is_stale：事件 data_date 早于 asof 当日（以 data_date 为准；
      缺 data_date 时按 discovered_at 日期，仍缺则视为 stale 方向
      收敛——缺失不冒充新鲜）。
    - coverage_complete：inst_buy/inst_sell/inst_net 齐全且
      trade_id 非空；缺 trade_id 即不完整（身份不确定，PARTIAL）。
    - verified：False（单源 inst_lhb_live，未双源核验）。
    - independent_sources：1（live/stored 同属 eastmoney_dc，
      只计 1，不得算两次验证）。
    """
    from market_first.quality import classify_quality
    ev = event_row.get("evidence_json")
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except (ValueError, TypeError):
            ev = {}
    if not isinstance(ev, dict):
        ev = {}
    data_date = event_row.get("data_date") or ev.get("data_date")
    if not data_date:
        disc = str(event_row.get("discovered_at") or "")[:10]
        data_date = disc or None
    asof_s = str(asof)[:10]
    is_stale = bool(data_date) and data_date < asof_s
    if not data_date:
        is_stale = True
    complete = (ev.get("inst_buy") is not None
                and ev.get("inst_sell") is not None
                and ev.get("inst_net") is not None
                and ev.get("trade_id") not in (None, ""))
    facts = {
        "has_conflict": False,
        "is_missing": False,
        "is_stale": is_stale,
        "coverage_complete": complete,
        "verified": False,
        "is_backfill": False,
        "independent_sources": 1,
    }
    return {"facts": facts, "status": classify_quality(facts),
            "data_date": data_date}


def assess_candidate_events(pool_conn, candidate_id, asof):
    """逐事件 assess 接线（写库）：对候选的 inst 来源事件逐条
    quality.assess_event，写回 quality_status 并落质量事件。
    返回 {event_id: status}。调用方决定何时跑（P1 校验在测试库；
    生产侧按需跑，不在只读验算中调用）。"""
    from market_first.quality import assess_event
    rows = pool_conn.execute(
        "SELECT id FROM discovery_events WHERE candidate_id=?"
        " AND source_id LIKE 'inst%' ORDER BY id",
        (candidate_id,)).fetchall()
    out = {}
    for (eid,) in rows:
        row = pool_conn.execute(
            "SELECT * FROM discovery_events WHERE id=?",
            (eid,)).fetchone()
        d = dict(row) if row is not None else {}
        qf = quality_facts_for_event(d, asof)
        out[eid] = assess_event(pool_conn, eid, qf["facts"],
                                actor="p1_screening")
    return out


# ---------------------------------------------------------------------------
# 第三层：综合研究（趋势 / 相对强度 / 行业 / 风险与反向证据）
# ---------------------------------------------------------------------------
def _ret_20d(bars):
    """bars（[(date, o, h, l, c, v), ...] 升序）20 日收益；
    不足 21 根返回 None。"""
    if not bars or len(bars) < 21:
        return None
    closes = [float(b[4]) for b in bars]
    if closes[-21] == 0:
        return None
    return closes[-1] / closes[-21] - 1.0


def _window_volatility(bars, n=20):
    """近 n 根日收益标准差（ddof=1）；收益数 < 2 返回 None。"""
    if not bars or len(bars) < 3:
        return None
    closes = [float(b[4]) for b in bars[-n:]]
    rets = []
    for i in range(1, len(closes)):
        if closes[i - 1] != 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var)


def compute_trend_subscore(bars, config):
    """趋势子分（0-100）+ 证据。复用 TrendPatternModule（MA20/
    MA60/形态分），按配置 trend 分档计分；bars < 30 根返回 None。"""
    if not bars or len(bars) < 30:
        return {"score": None, "reason": "insufficient_bars",
                "bars": len(bars) if bars else 0}
    from market_first.research import TrendPatternModule
    out = TrendPatternModule().compute({}, bars, {})
    f = out.get("factors") or {}
    if not f.get("available"):
        return {"score": None, "reason": "trend_unavailable",
                "bars": len(bars)}
    cfg = config["trend"]
    score = 0.0
    closes = [float(b[4]) for b in bars]
    close = closes[-1]
    ma20 = f.get("ma20")
    ma60 = f.get("ma60")
    if ma20 is not None and close > ma20:
        score += float(cfg["close_above_ma20"])
    if ma60 is not None:
        if ma20 is not None and ma20 > ma60:
            score += float(cfg["ma20_above_ma60"])
    else:
        score += float(cfg["ma20_above_ma60"]) / 2.0
    ret20 = _ret_20d(bars)
    if ret20 is not None:
        score += float(_band_score(cfg["ret_20d_bands"], ret20) or 0.0)
    return {
        "score": max(0.0, min(100.0, score)),
        "close": close,
        "ma20": ma20,
        "ma60": ma60,
        "close_vs_ma20_pct": f.get("close_vs_ma20_pct"),
        "ret_20d": ret20,
        "pattern_points": f.get("pattern_points"),
        "pattern_flags": f.get("pattern_flags"),
        "bars": len(bars),
    }


def compute_relative_strength_subscore(bars, benchmark_ret_20d, config):
    """相对强度子分（0-100）+ 证据：候选 20 日收益 − 基准 20 日
    收益（百分点）按配置分档。benchmark 为 None 时返回 None
    （缺失不记分）；benchmark 来源由调用方在 evidence 注明
    （池内中位数 / 沪深300 等）。"""
    ret20 = _ret_20d(bars)
    if ret20 is None or benchmark_ret_20d is None:
        return {"score": None, "reason": "missing_benchmark_or_bars",
                "ret_20d": ret20,
                "benchmark_ret_20d": benchmark_ret_20d}
    excess_pp = (ret20 - float(benchmark_ret_20d)) * 100.0
    return {
        "score": _band_score(config["relative_strength_bands"], excess_pp),
        "ret_20d": ret20,
        "benchmark_ret_20d": float(benchmark_ret_20d),
        "excess_pp": excess_pp,
    }


def compute_industry_subscore(sector, sector_median_ret_20d,
                              pool_median_ret_20d, config):
    """行业子分（0-100）+ 证据：同板块候选中位数 20 日收益 −
    全池中位数 20 日收益（百分点）按配置分档。板块未知或同板块
    样本不足（<3 只）时返回 None。"""
    if not sector or sector in (None, "UNKNOWN"):
        return {"score": None, "reason": "sector_unknown",
                "sector": sector}
    if sector_median_ret_20d is None or pool_median_ret_20d is None:
        return {"score": None, "reason": "missing_sector_return",
                "sector": sector}
    excess_pp = (float(sector_median_ret_20d)
                 - float(pool_median_ret_20d)) * 100.0
    return {
        "score": _band_score(config["industry_bands"], excess_pp),
        "sector": sector,
        "sector_median_ret_20d": float(sector_median_ret_20d),
        "pool_median_ret_20d": float(pool_median_ret_20d),
        "excess_pp": excess_pp,
    }


def compute_data_quality_subscore(level2, bars, sector_known,
                                  quality_statuses, config):
    """数据质量子分（0-100，起 100 扣分）+ 证据。扣分项见配置
    data_quality；任一窗口缺失、连续不确定、身份不确定、
    bars 不足、关键事件质量非 VALID、板块未知均扣分（不遮掩）。"""
    cfg = config["data_quality"]
    score = float(cfg["start"])
    deductions = []
    windows = level2.get("windows") or {}
    for w in WINDOWS:
        if windows.get(w, {}).get("net") is None:
            score -= float(cfg["missing_window_each"])
            deductions.append("window_%dd_missing" % w)
    consec = level2.get("consecutive") or {}
    if not (consec.get("appear_certain") and consec.get("net_buy_certain")):
        score -= float(cfg["uncertain_streak"])
        deductions.append("streak_uncertain")
    if not bars or len(bars) < 30:
        score -= float(cfg["bars_insufficient"])
        deductions.append("bars_insufficient")
    if not sector_known:
        score -= float(cfg["sector_unknown"])
        deductions.append("sector_unknown")
    if quality_statuses:
        non_valid = [s for s in quality_statuses if s != "VALID"]
        if non_valid:
            score -= float(cfg["quality_not_valid"])
            deductions.append("quality_not_valid:%s" % ",".join(
                sorted(set(non_valid))))
    return {
        "score": max(0.0, score),
        "deductions": deductions,
        "quality_statuses": list(quality_statuses or []),
    }


def compute_level3(candidate, bars, level2, sector, benchmark_ret_20d,
                   sector_median_ret_20d, pool_median_ret_20d,
                   quality_statuses, config, dedup_info=None):
    """第三层综合研究。返回 dict：
    trend / relative_strength / industry / data_quality 各子分
    （score 或 None + 证据）、risk_flags（风险提示列表）、
    contrary（反向证据：最新净卖出、趋势破位等）。

    risk_flags 触发条件（配置 risk_flags）：
    - high_volatility：20 日窗口日收益标准差 > 阈值
    - abnormal_gain：20 日涨幅 > 阈值
    - inst_net_sell：最新一日 inst_net < 0
    - data_missing：任一窗口 None / bars < 30 / 板块未知
    """
    trend = compute_trend_subscore(bars, config)
    rel = compute_relative_strength_subscore(bars, benchmark_ret_20d,
                                             config)
    industry = compute_industry_subscore(sector, sector_median_ret_20d,
                                         pool_median_ret_20d, config)
    sector_known = bool(sector) and sector != "UNKNOWN"
    dq = compute_data_quality_subscore(level2, bars, sector_known,
                                       quality_statuses, config)

    risk_flags = []
    vol = _window_volatility(bars, 20)
    ret20 = _ret_20d(bars)
    if vol is not None and vol > float(
            config["risk_flags"]["high_volatility_daily_std"]):
        risk_flags.append({"flag": "high_volatility",
                           "value": vol,
                           "threshold": float(config["risk_flags"][
                               "high_volatility_daily_std"])})
    if ret20 is not None and ret20 > float(
            config["risk_flags"]["abnormal_gain_20d"]):
        risk_flags.append({"flag": "abnormal_gain",
                           "value": ret20,
                           "threshold": float(config["risk_flags"][
                               "abnormal_gain_20d"])})
    latest_net = (level2.get("activity") or {}).get("latest_net")
    if latest_net is not None and latest_net < 0:
        risk_flags.append({"flag": "inst_net_sell",
                           "value": latest_net})
    missing = []
    for w in WINDOWS:
        if (level2.get("windows") or {}).get(w, {}).get("net") is None:
            missing.append("window_%dd" % w)
    if not bars or len(bars) < 30:
        missing.append("bars")
    if not sector_known:
        missing.append("sector")
    if missing:
        risk_flags.append({"flag": "data_missing", "missing": missing})

    contrary = []
    if latest_net is not None and latest_net < 0:
        contrary.append("latest_day_inst_net_sell")
    if trend.get("score") is not None and trend["score"] < 40:
        contrary.append("trend_weak")
    if ret20 is not None and ret20 < -0.10:
        contrary.append("ret_20d_below_-10pct")

    return {
        "trend": trend,
        "relative_strength": rel,
        "industry": industry,
        "data_quality": dq,
        "risk_flags": risk_flags,
        "contrary": contrary,
        "volatility_20d": vol,
        "ret_20d": ret20,
        "dedup": dedup_info or {},
    }


# ---------------------------------------------------------------------------
# 评分、分级、理由与风险
# ---------------------------------------------------------------------------
def _fmt_money(v):
    """金额格式化为万元（1 位小数），None -> '—'。"""
    if v is None:
        return "—"
    return "%.1f万元" % (float(v) / 10000.0)


def compute_dimension_scores(level2, level3, config):
    """五维子分（0-100 或 None）+ 证据。返回 {dim: {score, evidence}}。

    - net_buy_strength：最长可用窗口净买入按 net_buy_bands；<=0 记 0；
      全窗口缺失记 None。
    - persistence：连续净买天数按 persistence_bands。
    - trend_relative_strength：趋势子分与相对强度子分的均值（仅
      取可用者；两者皆无记 None）。
    - industry：行业子分（或 None）。
    - data_quality：数据质量子分（恒可算，起 100 扣分）。
    """
    weights = config["weights"]
    dims = {}

    lw, lnet = level2.get("longest_window"), level2.get("longest_net")
    if lnet is None:
        dims["net_buy_strength"] = {
            "score": None,
            "evidence": {"longest_window": lw, "longest_net": None,
                         "windows": level2.get("windows")}}
    elif lnet <= 0:
        dims["net_buy_strength"] = {
            "score": 0.0,
            "evidence": {"longest_window": lw, "longest_net": lnet,
                         "windows": level2.get("windows")}}
    else:
        dims["net_buy_strength"] = {
            "score": _band_score(config["net_buy_bands"], lnet),
            "evidence": {"longest_window": lw, "longest_net": lnet,
                         "windows": level2.get("windows")}}

    consec = level2.get("consecutive") or {}
    nbd = consec.get("net_buy_days")
    dims["persistence"] = {
        "score": (_band_score(config["persistence_bands"], nbd)
                  if nbd is not None else None),
        "evidence": {
            "net_buy_days": nbd,
            "net_buy_certain": consec.get("net_buy_certain"),
            "appear_days": consec.get("appear_days"),
            "appear_certain": consec.get("appear_certain"),
            "missing_dates": consec.get("missing_dates"),
            "calendar_ok": consec.get("calendar_ok"),
            "uncertainty": consec.get("uncertainty"),
        },
    }

    t = (level3.get("trend") or {}).get("score")
    r = (level3.get("relative_strength") or {}).get("score")
    avail = [x for x in (t, r) if x is not None]
    dims["trend_relative_strength"] = {
        "score": (sum(avail) / len(avail) if avail else None),
        "evidence": {"trend_score": t,
                     "relative_strength_score": r,
                     "trend": level3.get("trend"),
                     "relative_strength": level3.get("relative_strength")},
    }

    ind = (level3.get("industry") or {}).get("score")
    dims["industry"] = {
        "score": ind,
        "evidence": {"industry": level3.get("industry")},
    }

    dq = (level3.get("data_quality") or {}).get("score")
    dims["data_quality"] = {
        "score": dq,
        "evidence": {"data_quality": level3.get("data_quality")},
    }
    return dims


def priority_score(level2, level3, config):
    """总分（0-100）+ 五维拆解 + 分级 + 理由 + 风险 + 可追溯证据。

    总分 = 可用维度按权重加权平均（权重重归一），并明示缺失维度；
    关键数据缺失（无机构净买入数据）时 rating_status='unrateable'，
    total_score=None，不给分。
    返回 dict（可直接进 research_reports factors/evidence）。
    """
    dims = compute_dimension_scores(level2, level3, config)
    weights = config["weights"]
    avail_w = 0.0
    weighted = 0.0
    missing_dims = []
    for dim in DIMENSIONS:
        s = dims[dim]["score"]
        if s is None:
            missing_dims.append(dim)
        else:
            avail_w += float(weights[dim])
            weighted += float(weights[dim]) * float(s)
    total = (weighted / avail_w) if avail_w > 0 else None

    # 关键数据缺失判定：无机构净买入数据（最长窗口与最新日皆无值，
    # 且近 10 日无任何 inst 行）-> 无法评级
    act = level2.get("activity") or {}
    has_any_inst = (
        level2.get("longest_net") is not None
        or act.get("latest_net") is not None
        or (act.get("listed_days_10d") or 0) > 0)
    if not has_any_inst:
        rating_status = "unrateable"
        total = None
    else:
        rating_status = "rated"

    grade, grade_reason, exclusion = grade_candidate(
        total, level2, level3, config, rating_status)
    reason = build_reason(level2, level3, rating_status)
    risk = build_risk(level2, level3, rating_status)

    return {
        "total_score": total,
        "rating_status": rating_status,
        "grade": grade,
        "grade_reason": grade_reason,
        "exclusion_reason": exclusion,
        "dimensions": dims,
        "dimensions_available": [d for d in DIMENSIONS
                                 if d not in missing_dims],
        "dimensions_missing": missing_dims,
        "weights": dict(weights),
        "config_version": config.get("version"),
        "reason": reason,
        "risk": risk,
        "risk_flags": level3.get("risk_flags") or [],
        "contrary": level3.get("contrary") or [],
    }


def grade_candidate(total, level2, level3, config, rating_status="rated"):
    """分级 A/B/C/D。返回 (grade, grade_reason, exclusion_reason)。

    - unrateable：grade=None（不分级），原因记关键数据缺失。
    - D：任一排除条件命中（配置 exclusions），记排除原因。
    - A：总分 >= a_min_score 且连续净买 >= a_min_net_buy_days 且
      最新一日非净卖出。
    - B：总分 >= b_min_score。
    - C：其余未排除者。
    """
    if rating_status == "unrateable":
        return None, "关键数据缺失：无机构净买入数据，无法评级", None
    exc = config.get("exclusions") or {}
    consec = level2.get("consecutive") or {}
    act = level2.get("activity") or {}
    latest_net = act.get("latest_net")
    if exc.get("no_net_buy_evidence") and not level2.get(
            "has_net_buy_evidence"):
        return "D", "排除：近 10 个交易日无一日机构净买入 > 0", \
            "no_net_buy_evidence"
    if exc.get("data_anomaly") and (level2.get("data_anomaly") or {}).get(
            "anomaly"):
        return "D", "排除：净买入数据异常（%s）" % ";".join(
            (level2["data_anomaly"] or {}).get("details") or []), \
            "data_anomaly"
    if exc.get("quality_blocking"):
        # quality_statuses 由调用方经 level3.data_quality.evidence 传入；
        # 此处用 level3 的 quality_statuses（见 compute_level3 入参）
        qs = ((level3.get("data_quality") or {}).get("quality_statuses")
              or [])
        if any(s in ("CONFLICT", "MISSING") for s in qs):
            return "D", "排除：关键事件质量状态为 %s" % ",".join(
                sorted(set(s for s in qs
                           if s in ("CONFLICT", "MISSING")))), \
                "quality_blocking"
    g = config.get("grades") or {}
    if total is not None and total >= float(g.get("a_min_score", 70)):
        nbd = consec.get("net_buy_days") or 0
        if nbd >= int(g.get("a_min_net_buy_days", 2)) and not (
                latest_net is not None and latest_net < 0):
            return "A", "总分 %.1f，连续净买 %d 天，最新一日非净卖出" % (
                total, nbd), None
    if total is not None and total >= float(g.get("b_min_score", 50)):
        return "B", "总分 %.1f，有机构净买入证据，持续性或其他证据不足" % total, \
            None
    return "C", "总分 %s，单次异动、证据弱或风险较高" % (
        ("%.1f" % total) if total is not None else "—"), None


def build_reason(level2, level3, rating_status="rated"):
    """一句筛选理由（数字均来自实算证据）。"""
    if rating_status == "unrateable":
        return "近 10 个交易日无机构净买入数据，无法评级。"
    lw = level2.get("longest_window")
    lnet = level2.get("longest_net")
    consec = level2.get("consecutive") or {}
    act = level2.get("activity") or {}
    nbd = consec.get("net_buy_days")
    latest_net = act.get("latest_net")
    parts = []
    if lnet is not None and lw is not None:
        parts.append("近 %d 个交易日机构净买入 %s" % (lw, _fmt_money(lnet)))
    else:
        parts.append("近 10 个交易日无完整窗口净买入数据")
    if nbd is not None:
        parts.append("连续净买 %d 天" % nbd)
    if latest_net is not None:
        parts.append("最新一日净买 %s" % _fmt_money(latest_net))
    return "，".join(parts) + "。"


def build_risk(level2, level3, rating_status="rated"):
    """一条主要风险（按优先级取首个风险提示）。"""
    if rating_status == "unrateable":
        return "主要风险：关键数据缺失，无法判断机构动向可信度。"
    flags = level3.get("risk_flags") or []
    by_flag = {f.get("flag"): f for f in flags if isinstance(f, dict)}
    if "inst_net_sell" in by_flag:
        return "主要风险：机构最新一日净卖出 %s，动向可能反转。" % _fmt_money(
            by_flag["inst_net_sell"].get("value"))
    if "abnormal_gain" in by_flag:
        return "主要风险：近 20 日涨幅 %.1f%%，已大幅上涨，追高风险高。" % (
            float(by_flag["abnormal_gain"].get("value") or 0) * 100.0)
    if "high_volatility" in by_flag:
        return "主要风险：近 20 日波动率高（日收益标准差 %.2f%%），波动风险大。" % (
            float(by_flag["high_volatility"].get("value") or 0) * 100.0)
    contrary = level3.get("contrary") or []
    if "trend_weak" in contrary:
        return "主要风险：股价趋势偏弱，收盘在 MA20 之下，机构动向未获趋势支持。"
    if "ret_20d_below_-10pct" in contrary:
        return "主要风险：近 20 日跌幅超 10%，趋势走弱，机构动向与价格背离。"
    if "data_missing" in by_flag:
        return "主要风险：数据缺失（%s），结论可信度受限。" % "、".join(
            by_flag["data_missing"].get("missing") or [])
    return "主要风险：机构动向为单次异动，持续性待验证。"


# ---------------------------------------------------------------------------
# ResearchEngine 接通（P1：评分与研究档案经 ResearchEngine 落库）
# ---------------------------------------------------------------------------
def _bars_from_pool_db(pool_conn, symbol, end_date=None, limit=120):
    """从池库 fetched_bars 读某标的 bars（[(date, o, h, l, c, v)] 升序）。
    只读，不触发任何外部抓取。"""
    if end_date is not None:
        rows = pool_conn.execute(
            "SELECT date, open, high, low, close, volume FROM fetched_bars"
            " WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT ?",
            (symbol, str(end_date)[:10], limit)).fetchall()
    else:
        rows = pool_conn.execute(
            "SELECT date, open, high, low, close, volume FROM fetched_bars"
            " WHERE symbol=? ORDER BY date DESC LIMIT ?",
            (symbol, limit)).fetchall()
    bars = [(r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]),
             float(r[5]) if r[5] is not None else 0.0)
            for r in rows if r[4] is not None]
    bars.sort(key=lambda b: b[0])
    return bars


def _median(values):
    """中位数；空返回 None。"""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    if n % 2 == 1:
        return vals[n // 2]
    return (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def prepare_screening_context(pool, sim_conn, candidate, asof, config,
                              bars=None, benchmark_ret_20d=None,
                              sector_median_ret_20d=None,
                              pool_median_ret_20d=None,
                              sector_map=None):
    """为单个候选组装 P1 评分上下文（DB 只读）。

    返回 context dict：level2、level3、dedup、sector、bars 统计等，
    供 PriorityScreeningModule.compute 与 run_priority_report 使用。
    benchmark/sector_median/pool_median 由调用方（编排器）传入；
    单候选调用时缺省为 None（相对强度/行业维度记缺失）。
    """
    from market_first.research import dedup_inst_events
    from market_first.sectors import SectorMap
    symbol = candidate.get("symbol")
    market = candidate.get("market") or "SH"
    bars = bars if bars is not None else []
    level2 = compute_level2(sim_conn, symbol, asof, config, market=market)
    # 去重信息（池事件聚合，mf-dedup-2.0；同一事件只贡献一次净额）
    events = pool.events_for(candidate.get("id")) or []
    inst_events = [r for r in events
                   if str(r.get("source_id") or "").startswith("inst")]
    kept, dropped, uncertain_ids = dedup_inst_events(inst_events)
    dedup_info = {
        "raw_events": len(inst_events),
        "kept_events": len(kept),
        "confirmed_duplicate_dropped": len(dropped),
        "uncertain_event_ids": list(uncertain_ids),
        "dedup_version": "mf-dedup-2.0",
    }
    # 板块归属（只读映射；未命中记 UNKNOWN）
    smap = sector_map if sector_map is not None else SectorMap()
    sec = smap.lookup(symbol)
    sector = sec.get("sector_manual_label")
    if sector in (None, "UNKNOWN"):
        sector = "UNKNOWN"
    # 关键事件质量状态（纯计算，不写库；写库走 assess_candidate_events）
    quality_statuses = []
    for r in inst_events:
        qf = quality_facts_for_event(r, asof)
        quality_statuses.append(qf["status"])
    # data_quality 维度用的 quality_statuses 须进 level3；此处先算
    # level3（industry/sector 由调用方传入的中位数决定）
    level3 = compute_level3(candidate, bars, level2, sector,
                            benchmark_ret_20d, sector_median_ret_20d,
                            pool_median_ret_20d, quality_statuses,
                            config, dedup_info=dedup_info)
    # 不确定事件扣分（data_quality 维度）：dedup uncertain 存在时
    # 在 level3 证据中注明（compute_data_quality_subscore 内部未
    # 计 dedup，此处把 uncertain 计入 data_quality 扣分项）
    if uncertain_ids:
        dq = level3.get("data_quality") or {}
        if "uncertain_dedup" not in (dq.get("deductions") or []):
            dq.setdefault("deductions", []).append("uncertain_dedup")
            dq["score"] = max(
                0.0, float(dq.get("score") or 0.0)
                - float(config["data_quality"]["uncertain_dedup"]))
            level3["data_quality"] = dq
    return {
        "level2": level2,
        "level3": level3,
        "dedup": dedup_info,
        "sector": sector,
        "sector_lookup": sec,
        "quality_statuses": quality_statuses,
        "bars_count": len(bars),
    }


class PriorityScreeningModule:
    """P1 研究优先级评分模块（ResearchEngine 模块接口）。

    compute(candidate, bars, context) -> {factors, subtotal, evidence}。
    context 须含 prepare_screening_context 产出的 level2/level3；
    缺失时退回仅就 bars 与候选 inst 事件做最小评分（level2
    缺失记 unrateable 的对应维度，不伪造）。
    subtotal = P1 总分（0-100）；无法评级时 subtotal=None。
    """

    module_id = "priority_screening"
    model_version = "mf-screen-1.0"

    def __init__(self, config=None):
        self.config = config or load_config()

    def compute(self, candidate: dict, bars, context: dict) -> dict:
        context = context or {}
        level2 = context.get("level2")
        level3 = context.get("level3")
        if level2 is None or level3 is None:
            # 最小退回：无预计算输入时，只以 bars 趋势 + 候选事件
            # 计数给保守结论（不读库、不伪造窗口数据）。
            factors = {"available": False,
                       "reason": "missing_level2_level3_context"}
            return {"factors": factors, "subtotal": None,
                    "evidence": dict(factors)}
        result = priority_score(level2, level3, self.config)
        factors = {
            "available": True,
            "total_score": result["total_score"],
            "rating_status": result["rating_status"],
            "grade": result["grade"],
            "grade_reason": result["grade_reason"],
            "exclusion_reason": result["exclusion_reason"],
            "dimensions": {
                dim: {"score": result["dimensions"][dim]["score"],
                      "weight": result["weights"][dim]}
                for dim in DIMENSIONS},
            "dimensions_missing": result["dimensions_missing"],
            "reason": result["reason"],
            "risk": result["risk"],
            "risk_flags": result["risk_flags"],
            "contrary": result["contrary"],
            "config_version": result["config_version"],
        }
        evidence = {
            "dimensions": result["dimensions"],
            "level2": level2,
            "level3": level3,
            "dedup": context.get("dedup"),
            "sector": context.get("sector"),
            "quality_statuses": context.get("quality_statuses"),
            "bars_count": context.get("bars_count"),
        }
        return {"factors": factors, "subtotal": result["total_score"],
                "evidence": evidence}


def run_priority_report(pool, sim_conn, candidate_id, bars, data_asof,
                        data_version, config=None, context=None,
                        sector_map=None, benchmark_ret_20d=None,
                        sector_median_ret_20d=None,
                        pool_median_ret_20d=None):
    """经 ResearchEngine 为单个候选产 P1 研究报告并落库。

    构造 ResearchEngine(pool, modules=[PriorityScreeningModule]) 后
    调 run()；research_reports 一行 total_score 即 P1 总分（0-100，
    无法评级为 NULL），factors_json 含五维拆解/分级/理由/风险，
    evidence_json 含 level2/level3 全量证据与去重信息。
    返回 report_id。落库前经 research 的 assert_no_instruction_keys
    拦截（禁交易指令字段）。"""
    from market_first.research import ResearchEngine
    cfg = config or load_config()
    candidate = pool.get_by_id(candidate_id) or {}
    if context is None:
        context = prepare_screening_context(
            pool, sim_conn, candidate, data_asof, cfg, bars=bars,
            benchmark_ret_20d=benchmark_ret_20d,
            sector_median_ret_20d=sector_median_ret_20d,
            pool_median_ret_20d=pool_median_ret_20d,
            sector_map=sector_map)
    engine = ResearchEngine(pool, modules=[PriorityScreeningModule(cfg)])
    return engine.run(candidate_id, bars, data_asof, data_version,
                      context=context)


# ---------------------------------------------------------------------------
# 编排器：全池筛选（每日筛选入口，纯计算 + 可选落库）
# ---------------------------------------------------------------------------
def screen_candidates(pool, sim_conn, asof, config=None, sector_map=None,
                      limit=None, candidate_ids=None,
                      benchmark_ret_20d=None, benchmark_source=None):
    """对池内候选逐只做 P1 评分（只读，不落库）。

    两遍：先算每只的 ret_20d（取池内中位数为相对强度基准，来源
    明示为 pool-median），再按板块分组算板块中位数 20 日收益，
    然后逐只评级。返回 (results, summary)：
    results：每只 {candidate_id, market, symbol, name, total_score,
      rating_status, grade, grade_reason, exclusion_reason, reason,
      risk, dimensions, level2, level3, sector}（按总分降序，
      None 分排最后）；
    summary：{asof, candidates, rated, unrateable, grades{A/B/C/D},
      priority_list（A 名单）, candidate_pool（过第二层者）}。
    第二层通过 = has_net_buy_evidence 且非 D 排除（即进入机构候选池）。

    P3 沪深300 基准：benchmark_ret_20d/benchmark_source 可选。
    不传时沿用池内中位数（benchmark='pool-median'，与 P1 一致）；
    传入时用给定值作相对强度基准（来源须明示，如 'csi300'），
    汇总与逐只结果均落字 benchmark_source，不静默替换。
    评分公式本身不动。
    """
    from market_first.sectors import SectorMap
    cfg = config or load_config()
    smap = sector_map if sector_map is not None else SectorMap()
    cands = pool.list_candidates()
    if candidate_ids is not None:
        want = set(candidate_ids)
        cands = [c for c in cands if c.get("id") in want]
    if limit is not None:
        cands = cands[:limit]

    # 第一遍：bars 与 ret_20d
    per_cand = []
    rets = []
    for c in cands:
        bars = _bars_from_pool_db(pool.conn, c.get("symbol"),
                                  end_date=asof)
        r20 = _ret_20d(bars)
        if r20 is not None:
            rets.append(r20)
        per_cand.append({"candidate": c, "bars": bars, "ret_20d": r20})
    pool_median = _median(rets)
    # P3 相对强度基准：默认池内中位数；调用方传入
    # benchmark_ret_20d 时改用给定基准（如沪深300），来源落字。
    if benchmark_ret_20d is None:
        bench_ret = pool_median
        bench_src = "pool-median"
    else:
        bench_ret = float(benchmark_ret_20d)
        bench_src = benchmark_source or "external"
    # 板块分组中位数
    sector_rets = {}
    for pc in per_cand:
        sec = smap.lookup(pc["candidate"].get("symbol"))
        label = sec.get("sector_manual_label")
        if label in (None, "UNKNOWN") or pc["ret_20d"] is None:
            continue
        sector_rets.setdefault(label, []).append(pc["ret_20d"])
    sector_median = {k: _median(v) for k, v in sector_rets.items()
                     if len(v) >= 3}

    results = []
    for pc in per_cand:
        c = pc["candidate"]
        bars = pc["bars"]
        sec = smap.lookup(c.get("symbol"))
        label = sec.get("sector_manual_label")
        sector = label if label not in (None, "UNKNOWN") else "UNKNOWN"
        ctx = prepare_screening_context(
            pool, sim_conn, c, asof, cfg, bars=bars,
            benchmark_ret_20d=bench_ret,
            sector_median_ret_20d=sector_median.get(label),
            pool_median_ret_20d=pool_median,
            sector_map=smap)
        res = priority_score(ctx["level2"], ctx["level3"], cfg)
        results.append({
            "candidate_id": c.get("id"),
            "market": c.get("market"),
            "symbol": c.get("symbol"),
            "name": c.get("name"),
            "total_score": res["total_score"],
            "rating_status": res["rating_status"],
            "grade": res["grade"],
            "grade_reason": res["grade_reason"],
            "exclusion_reason": res["exclusion_reason"],
            "reason": res["reason"],
            "risk": res["risk"],
            "risk_flags": res["risk_flags"],
            "contrary": res["contrary"],
            "dimensions": res["dimensions"],
            "dimensions_missing": res["dimensions_missing"],
            "level2": ctx["level2"],
            "level3": ctx["level3"],
            "sector": sector,
            "dedup": ctx["dedup"],
            "benchmark_source": bench_src,
            "benchmark_ret_20d": bench_ret,
        })

    def _sort_key(r):
        s = r["total_score"]
        return (-s) if s is not None else float("inf")

    results.sort(key=_sort_key)
    grades = {g: 0 for g in GRADES}
    rated = 0
    unrateable = 0
    for r in results:
        if r["rating_status"] == "unrateable":
            unrateable += 1
        else:
            rated += 1
        if r["grade"] in grades:
            grades[r["grade"]] += 1
    priority = [r for r in results if r["grade"] == "A"]
    cand_pool = [r for r in results
                 if r["rating_status"] == "rated"
                 and r["grade"] in ("A", "B", "C")]
    summary = {
        "asof": str(asof)[:10],
        "config_version": cfg.get("version"),
        "candidates": len(results),
        "rated": rated,
        "unrateable": unrateable,
        "grades": grades,
        "priority_list": [r["symbol"] for r in priority],
        "candidate_pool": [r["symbol"] for r in cand_pool],
        "pool_median_ret_20d": pool_median,
        "benchmark": bench_src,
        "benchmark_ret_20d": bench_ret,
    }
    return results, summary
