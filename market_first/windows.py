#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多周期窗口计算引擎（V3.0 第三阶段 S3-1 / 05 契约 + M-06）。

体系分立（05 §2）：本模块只算**交易日观察窗口**（WINDOW
体系，W5/W10/W20/W60，即指令 M5/M10/M20/M60）；K 线周期
（KLINE 体系，D1/W1/M1）在 market_first/kline.py，两边互
相拒绝对方的周期代码，禁止混用。与 validation 的 T+5/10/
20（前向收益）方向相反、互不并入（05 §4）。

计算口径（冻结，calc_version=mf-window-1.0）：

- 窗口 = asof（含当日）往前 N 个**有效交易日**（按标的所
  属市场日历 calendar.py 计数）；asof 必须为该市场交易日，
  日历未知（市场未知/年份未覆盖）直接拒绝，不猜测。
- bars_expected = N；bars_used = 窗口交易日内实际有 bar 的
  天数。停牌/缺行使 bars_used < N 时 dq_status=PARTIAL 并
  注明实际 bar 数，禁止用更少 bar 冒充完整窗口（05 §2A）。
- ret_window = 窗口末 bar 收盘 / 窗口首 bar 收盘 - 1。
- high / low = 窗口内最高 / 最低；close_pos = (末收 - low)
  / (high - low)，high == low 时为 None（NULL 不转 0）。
- atr = 窗口内 True Range 均值；TR 取全序列前一 bar 收盘
  （窗口前一日存在时用之），否则 high - low。
- volatility = 窗口内相邻收盘对数收益的样本标准差
  （ddof=1）；收益数 < 2 时为 None。
- vol_ratio = 窗口末 bar 成交量 / 窗口均量；均量 <= 0 或
  缺失时为 None。
- ma_value = 窗口收盘均值；close_vs_ma = 末收 / ma - 1。
- 质量三维（补正口径）：dq_status 取 A 维主标记——
  used == 0 → MISSING，used < N → PARTIAL，否则 VALID；
  coverage_status 由 bars_used/bars_expected 导出（B 维）：
  0 → NONE、< N → PARTIAL、== N → FULL。来源性质 C 维由
  输入 bars 的 source/fetched_at 指纹承载（bars_data_
  version），不在本表另设单值列。
- bars_data_version = 输入指纹（见 _fingerprint）：窗口内
  各 bar 的 (date|source|fetched_at|'null'|adjustment|
  'null'|open|high|low|close|volume) 全字段 + 窗口前一根
  bar 的 (date|close)（TR 计算的实际输入）+ 各 bar 的质量
  状态摘要（data_quality_events scope='bar' 最新状态）串
  接 sha256。任一实际计算输入变化必须改变指纹（优先修
  复批 P0-3 对抗口径：逐项变异必触发重算）。
- view（06 双视角）：HRV 用截至 asof 的全部 bars；PIT 只
  用判定日当时可知 bars（pit.bars_asof 过滤）。HRV 结果
  行若含 fetched_at 为 NULL 的 bar，time_unverified=1。
- calc_version 为模块常量，**调用方不可覆盖**（函数签名
  不接受该参数）；消费方默认只读 calc_version 等于本常
  量的行（get_window_stats trusted_only），直写 SQL 伪造
  的异版本行对消费方不可见（DB 直写固有界限以此收敛）。
- 输出仅为统计量与质量标记，禁止任何方向性指令字段
  （05 §4，沿用 research 的 assert_no_instruction_keys
  纪律，落库前递归拦截）。

确定性：同一输入（bars 行集 + 日历 + asof + view）与同一
calc_version，任意次计算逐值一致（纯函数计算 + INSERT OR
REPLACE 幂等落库）。
"""
from __future__ import annotations

import hashlib
import math
import statistics
from datetime import datetime

from market_first import calendar as _cal
from market_first import pit as _pit
from market_first.research import assert_no_instruction_keys

CALC_VERSION = "mf-window-1.0"
WINDOW_SIZES = (5, 10, 20, 60)
_PERIOD_SYSTEM = "WINDOW"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _window_label(size: int) -> str:
    return "W%d" % size


def _parse_size(w) -> int:
    """窗口参数只接受 5/10/20/60（int 或 'W5' 式规范串）。

    'M20'（分钟混淆）、'D1'/'W1'（K 线体系）、任意其他值
    一律 ValueError——双体系防混用的第一道闸。
    """
    if isinstance(w, bool):
        raise ValueError("invalid window: %r" % (w,))
    if isinstance(w, int):
        size = w
    elif isinstance(w, str) and w.startswith("W") and w[1:].isdigit():
        size = int(w[1:])
    else:
        raise ValueError(
            "invalid window: %r (WINDOW 体系只接受 5/10/20/60)" % (w,))
    if size not in WINDOW_SIZES:
        raise ValueError(
            "invalid window: %r (WINDOW 体系只接受 5/10/20/60)" % (w,))
    return size


def calendar_market_for(market: str, symbol: str) -> str | None:
    """候选口径市场（a/hk）+ 代码 -> 日历市场码（SH/SZ/BJ/HK）。

    a 股按代码首位归组（6→SH、0/2/3→SZ、4/8/9→BJ）；hk→HK；
    其余（crypto 等无交易日历体系）返回 None，窗口引擎拒绝
    计算——不为无日历市场伪造交易日窗口。
    """
    m = str(market or "").lower()
    s = str(symbol or "")
    if m == "hk":
        return "HK"
    if m == "a" and s:
        head = s[0]
        if head == "6":
            return "SH"
        if head in "023":
            return "SZ"
        if head in "489":
            return "BJ"
    if _cal.market_group(m.upper()) is not None:
        return m.upper()
    return None


def expected_trading_days(market: str, asof_date: str, n: int) -> list[str]:
    """asof（含）往前 n 个有效交易日（升序）。

    asof 非交易日 / 市场或年份日历未知 → ValueError。
    """
    group = _cal.market_group(market)
    if group is None:
        raise ValueError("calendar unknown for market: %r" % (market,))
    asof = str(asof_date)[:10]
    trading = _cal.is_trading_day(market, asof)
    if trading is None:
        raise ValueError(
            "calendar unknown for %s on %s" % (market, asof))
    if not trading:
        raise ValueError("asof %s is not a trading day for %s"
                         % (asof, market))
    days: list[str] = []
    cursor = datetime.fromisoformat(asof).date()
    while len(days) < n:
        d = cursor.isoformat()
        t = _cal.is_trading_day(market, d)
        if t is None:
            raise ValueError(
                "calendar unknown while walking back from %s (%s)"
                % (asof, market))
        if t:
            days.append(d)
        cursor = cursor.fromordinal(cursor.toordinal() - 1)
    return sorted(days)


def _fingerprint(symbol: str, market: str, label: str, view: str,
                 window_bars: list[dict], prev_bar: dict | None = None,
                 quality_digest: str = "") -> str:
    """输入数据版本指纹（P0-3 完整性口径）：覆盖窗口计算的
    **全部实际输入**——

    - 窗口内各 bar 的 date / source / fetched_at / adjustment
      / open / high / low / close / volume（_compute_metrics
      消费 OHLCV 全量；早期版本只含 close/volume，高低价订
      正会漏检，已补齐）；
    - 窗口前一根 bar 的 (date, close)：TR 取全序列前一收盘
      是窗口首 bar 的实际输入，其订正必须失效；
    - quality_digest：各窗口 bar 的质量状态摘要（见
      _bar_quality_digest），质量状态变化必须触发重算；
    - 头部含 calc_version：计算口径升版即全体失效。
    """
    parts = ["%s|%s|%s|%s|%s" % (symbol, market, label, view,
                                 CALC_VERSION)]
    if prev_bar is not None:
        parts.append("prev|%s|%s" % (prev_bar["date"],
                                     prev_bar.get("close")))
    else:
        parts.append("prev|null")
    for b in window_bars:
        parts.append("%s|%s|%s|%s|%s|%s|%s|%s|%s" % (
            b["date"], b.get("source") or "",
            b.get("fetched_at") or "null",
            b.get("adjustment") or "null",
            b.get("open"), b.get("high"), b.get("low"),
            b.get("close"), b.get("volume")))
    parts.append("quality|%s" % (quality_digest,))
    return hashlib.sha256(";".join(parts).encode("utf-8")).hexdigest()


def _bar_quality_digest(conn, symbol: str,
                        window_bars: list[dict]) -> str:
    """窗口各 bar 的质量状态摘要：data_quality_events 中
    scope='bar' 且 scope_ref 以 ':<symbol>:<date>' 结尾的
    最新一条（id 最大）status，逐 bar 串接；无记录记
    'NONE'，质量表不存在（旧库形态）记 'no_table'。

    scope_ref 的 market 段在各生产方口径不一（补录写日历
    市场码、冲突事实写候选口径），故按后缀匹配，不绑单一
    market 段形态。
    """
    if not window_bars:
        return ""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table'"
        " AND name='data_quality_events'").fetchone()
    if not exists:
        return "no_table"
    out = []
    for b in window_bars:
        suffix = ":%s:%s" % (symbol, b["date"])
        row = conn.execute(
            "SELECT status FROM data_quality_events"
            " WHERE scope='bar' AND (scope_ref = ? OR"
            " scope_ref LIKE ?) ORDER BY id DESC LIMIT 1",
            (suffix[1:], "%" + suffix)).fetchone()
        out.append("%s=%s" % (b["date"], row[0] if row else "NONE"))
    return ";".join(out)


def _window_fingerprint(conn, symbol, market, label, view, series,
                        expected, window_bars) -> str:
    """compute 与增量判据共用的指纹装配（单一实现）：由
    全序列定位窗口前一根 bar、读质量摘要后调 _fingerprint。
    """
    prev = None
    if expected:
        first_expected = expected[0]
        for b in series:
            if b["date"] < first_expected:
                prev = b
            else:
                break
    digest = _bar_quality_digest(conn, str(symbol), window_bars)
    return _fingerprint(str(symbol), str(market), label, view,
                        window_bars, prev_bar=prev,
                        quality_digest=digest)


def _fingerprints_for(conn, symbol, market, asof_date, view,
                      sizes=WINDOW_SIZES) -> dict:
    """只算指纹不算指标（S3-3 增量判据）：返回 {W5: fp, ...}。

    与 compute_windows 共用同一 bars 读取与窗口切分口径，
    指纹相同 ⇔ 窗口输入逐 bar 相同 ⇔ 确定性计算结果必同。
    """
    asof = str(asof_date)[:10]
    series, _meta = _pit.bars_asof(conn, symbol, asof, view=view,
                                   market=market)
    by_date = {b["date"]: b for b in series}
    out = {}
    for size in sizes:
        expected = expected_trading_days(market, asof, size)
        wb = [by_date[d] for d in expected if d in by_date]
        out[_window_label(size)] = _window_fingerprint(
            conn, symbol, market, _window_label(size), view,
            series, expected, wb)
    return out


def compute_windows_incremental(conn, symbol, market, asof_dates,
                                view: str = "HRV") -> dict:
    """增量计算与缓存失效（S3-3）：逐 asof 以 bars 指纹判
    存量窗口行是否仍有效——四窗口指纹全同 → 跳过（不重算
    指标、不重写行）；任一不同（新 bar / 订正 / 视角数据变
    化）→ 全量重算该 asof 并覆盖落库。新 asof（无存量行）
    必然计算。返回 {"computed": [...], "skipped": [...]}。

    缓存失效口径即指纹口径：输入 bar 的日期/来源/获取时
    间/复权/收盘/量任一变化都使指纹变化、触发重算；指纹
    不变的 asof 结果与全量计算逐值一致（确定性保证）。
    """
    if view not in _pit.VIEWS:
        raise ValueError("invalid view: %r (allowed: HRV/PIT)" % (view,))
    from market_first.db import ensure_s3_schema
    ensure_s3_schema(conn)
    computed: list[str] = []
    skipped: list[str] = []
    for asof in asof_dates:
        asof = str(asof)[:10]
        stored = {r["window"]: r["bars_data_version"]
                  for r in get_window_stats(
                      conn, symbol=symbol, market=market,
                      asof_date=asof, view=view)}
        fresh = _fingerprints_for(conn, symbol, market, asof, view)
        if stored and stored == fresh:
            skipped.append(asof)
        else:
            compute_windows(conn, symbol, market, asof, view=view)
            computed.append(asof)
    return {"computed": computed, "skipped": skipped}


def _compute_metrics(series: list[dict], window_bars: list[dict],
                     n: int) -> dict:
    """纯函数计算窗口统计量。series 为截至 asof 的全序列
    （供 TR 取前一收盘），window_bars 为窗口内子集（升序）。"""
    used = len(window_bars)
    out = {"bars_used": used, "bars_expected": n,
           "first_bar_date": None, "last_bar_date": None,
           "ret_window": None, "high": None, "low": None,
           "close_pos": None, "atr": None, "volatility": None,
           "vol_ratio": None, "ma_value": None, "close_vs_ma": None}
    if used == 0:
        return out
    closes = [float(b["close"]) for b in window_bars]
    highs = [float(b["high"]) for b in window_bars]
    lows = [float(b["low"]) for b in window_bars]
    vols = [float(b["volume"]) for b in window_bars
            if b.get("volume") is not None]
    out["first_bar_date"] = window_bars[0]["date"]
    out["last_bar_date"] = window_bars[-1]["date"]
    first_close, last_close = closes[0], closes[-1]
    if first_close:
        out["ret_window"] = last_close / first_close - 1.0
    hi, lo = max(highs), min(lows)
    out["high"], out["low"] = hi, lo
    if hi > lo:
        out["close_pos"] = (last_close - lo) / (hi - lo)
    # TR：以全序列定位窗口各 bar 的前一收盘
    index_of = {b["date"]: i for i, b in enumerate(series)}
    trs = []
    for b in window_bars:
        i = index_of[b["date"]]
        h, l = float(b["high"]), float(b["low"])
        if i > 0:
            pc = float(series[i - 1]["close"])
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        else:
            trs.append(h - l)
    out["atr"] = sum(trs) / len(trs)
    log_rets = [math.log(closes[i] / closes[i - 1])
                for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(log_rets) >= 2:
        out["volatility"] = statistics.stdev(log_rets)
    if vols and sum(vols) > 0:
        out["vol_ratio"] = vols[-1] / (sum(vols) / len(vols))
    ma = sum(closes) / len(closes)
    out["ma_value"] = ma
    if ma:
        out["close_vs_ma"] = last_close / ma - 1.0
    return out


def _dq_for(used: int, n: int) -> tuple[str, str]:
    """(dq_status, coverage_status) 派生：三对合法组合由构
    造保证，并经 quality.validate_status_combo 强制校验
    （P0-4 组合约束：NONE ⟺ MISSING 同现）——校验失败即
    引擎不变量被破坏，抛错不落字。"""
    if used == 0:
        pair = ("MISSING", "NONE")
    elif used < n:
        pair = ("PARTIAL", "PARTIAL")
    else:
        pair = ("VALID", "FULL")
    from market_first import quality as _quality
    _quality.validate_status_combo(*pair)
    return pair


def compute_windows(conn, symbol, market, asof_date, view: str = "HRV",
                    windows=WINDOW_SIZES, store: bool = True):
    """计算并（可选）落库某标的某 asof 的窗口统计行。

    market 为日历市场码（SH/SZ/BJ/CB/HK，见
    calendar_market_for 的候选口径换算）。返回行 dict 列表
    （每窗口一行，口径见模块 docstring）。同输入同版本重算
    逐值一致且幂等（INSERT OR REPLACE）。
    """
    if view not in _pit.VIEWS:
        raise ValueError("invalid view: %r (allowed: HRV/PIT)" % (view,))
    sizes = [_parse_size(w) for w in windows]
    asof = str(asof_date)[:10]
    series, _meta = _pit.bars_asof(conn, symbol, asof, view=view,
                                   market=market)
    by_date = {b["date"]: b for b in series}
    rows = []
    for size in sizes:
        expected = expected_trading_days(market, asof, size)
        wb = [by_date[d] for d in expected if d in by_date]
        m = _compute_metrics(series, wb, size)
        dq, coverage = _dq_for(m["bars_used"], size)
        label = _window_label(size)
        row = {
            "symbol": str(symbol), "market": str(market),
            "asof_date": asof, "window": label,
            "period_system": _PERIOD_SYSTEM, "period": label,
            "view": view,
            "bars_used": m["bars_used"],
            "bars_expected": m["bars_expected"],
            "first_bar_date": m["first_bar_date"],
            "last_bar_date": m["last_bar_date"],
            "ret_window": m["ret_window"], "high": m["high"],
            "low": m["low"], "close_pos": m["close_pos"],
            "atr": m["atr"], "volatility": m["volatility"],
            "vol_ratio": m["vol_ratio"], "ma_value": m["ma_value"],
            "close_vs_ma": m["close_vs_ma"],
            "dq_status": dq, "coverage_status": coverage,
            "time_unverified": 1 if (
                view == "HRV" and any(
                    b.get("fetched_at") is None for b in wb)) else 0,
            "calc_version": CALC_VERSION,
            "bars_data_version": _window_fingerprint(
                conn, symbol, market, label, view, series,
                expected, wb),
            "computed_at": _now_iso(),
        }
        assert_no_instruction_keys(row)
        rows.append(row)
    if store:
        from market_first.db import ensure_s3_schema
        ensure_s3_schema(conn)
        cols = ("symbol, market, asof_date, window, period_system,"
                " period, view, bars_used, bars_expected,"
                " first_bar_date, last_bar_date, ret_window, high,"
                " low, close_pos, atr, volatility, vol_ratio,"
                " ma_value, close_vs_ma, dq_status, coverage_status,"
                " time_unverified, calc_version, bars_data_version,"
                " computed_at")
        ph = ",".join("?" * 26)
        for row in rows:
            conn.execute(
                "INSERT OR REPLACE INTO window_stats (%s) VALUES (%s)"
                % (cols, ph),
                (row["symbol"], row["market"], row["asof_date"],
                 row["window"], row["period_system"], row["period"],
                 row["view"], row["bars_used"], row["bars_expected"],
                 row["first_bar_date"], row["last_bar_date"],
                 row["ret_window"], row["high"], row["low"],
                 row["close_pos"], row["atr"], row["volatility"],
                 row["vol_ratio"], row["ma_value"], row["close_vs_ma"],
                 row["dq_status"], row["coverage_status"],
                 row["time_unverified"], row["calc_version"],
                 row["bars_data_version"], row["computed_at"]))
        conn.commit()
    return rows


def get_window_stats(conn, symbol=None, market=None, asof_date=None,
                     view=None, trusted_only: bool = True):
    """读已落库窗口行。trusted_only=True（默认）只返回
    calc_version 等于本引擎常量的行——直写 SQL 伪造的异版本
    行对消费方不可见。"""
    sql = "SELECT * FROM window_stats WHERE 1=1"
    params: list = []
    if trusted_only:
        sql += " AND calc_version = ?"
        params.append(CALC_VERSION)
    for col, val in (("symbol", symbol), ("market", market),
                     ("asof_date", asof_date), ("view", view)):
        if val is not None:
            sql += " AND %s = ?" % col
            params.append(val)
    sql += " ORDER BY asof_date, window"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def window_consistency(rows) -> dict:
    """多窗口一致性标记（05 §2A）：以 ret_window 符号判方向。

    rows 为 compute_windows/get_window_stats 的行列表（同一
    symbol/asof/view）。ret 为 None 或 0 的窗口不计方向。
    返回 {"directions": {W5: 1/-1, ...}, "all_same_direction":
    bool|None, "w5_w20_same_direction": bool|None}。
    """
    directions = {}
    for r in rows:
        ret = r.get("ret_window")
        if ret is None or ret == 0:
            continue
        directions[r["window"]] = 1 if ret > 0 else -1
    vals = list(directions.values())
    return {
        "directions": directions,
        "all_same_direction": (
            len(set(vals)) == 1 if len(vals) >= 2 else None),
        "w5_w20_same_direction": (
            directions["W5"] == directions["W20"]
            if "W5" in directions and "W20" in directions else None),
    }
