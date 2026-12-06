#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双视角读取层（V3.0 第三阶段 S3-2 支撑 / 06 设计 + 补正）。

两套视角（06 §2.1）在读取层分立，本模块是唯一读取入口：

- HRV（历史研究视角）：截至分析日可得的全部数据（含事后
  补录）；fetched_at 为 NULL 的行可用，但必须标注
  time_unverified（补正 §4 PIT 规则 2 的 HRV 侧口径）。
- PIT（实时可知视角）：只用判定日当时真实可得的信息——
  * bars 侧以 fetched_bars.fetched_at（抓取进程真实落字）
    为上界过滤；fetched_at 为 NULL 的行视为「当时不可知」
    **排除**（严禁用 created_at 或任何时间替代 fetched_at
    做 bars 侧过滤，06 补正规则 3）；
  * 事件侧以 discovery_events.created_at（入库锚，触发器
    保护）为上界过滤；事件 fetched_at 不作过滤依据（06
    补正规则 1）——存量事件 fetched_at 的 S2 回填值是入库
    时刻的机械复制，不是真实获取时间（ADDENDUM §4），
    本层不消费该列。

origin 派生（来源性质 C 维的 origin 部分）只许由服务器侧
以入库锚与 data_date 比对得出（:func:`classify_origin`），
不接受调用方声称——与「补摄不冒充当日发现」同一红线。

时间语义（优先修复批 P0-1/P0-2）：解析与截止一律委托
market_first.timeutil 唯一实现（裸串按 Asia/Shanghai、
不可解析 = 时间不可考、截止为判定日当日终了且 <= 含边
界）；PIT 排除分三类计数——fetched_at 为 NULL（未落字）、
fetched_at 不可解析（异常形态）、fetched_at 晚于截止
（当时尚不可知），禁止混桶静默。
"""
from __future__ import annotations

from datetime import datetime

from market_first import timeutil as _tu

VIEWS = ("HRV", "PIT")


def _parse_ts(ts) -> datetime | None:
    """兼容别名：实现已收敛至 timeutil.parse_ts。"""
    return _tu.parse_ts(ts)


def pit_cutoff(asof_date: str, market: str | None = None) -> datetime:
    """判定日当日终了时刻（市场本地时区），PIT 上界。

    实现委托 timeutil.day_end_cutoff（唯一截止口径）。
    """
    return _tu.day_end_cutoff(asof_date, market)


def classify_origin(data_date: str | None, created_at: str | None) -> str:
    """origin 派生：created_at（入库锚）日期晚于 data_date
    → 'BACKFILL'；同日 → 'LIVE'；任一时间不可考 → 'UNKNOWN'
    （不猜测、不冒充）。"""
    if not data_date or not created_at:
        return "UNKNOWN"
    created = _parse_ts(created_at)
    if created is None:
        return "UNKNOWN"
    dd = str(data_date)[:10]
    return "BACKFILL" if created.date().isoformat() > dd else "LIVE"


def bars_asof(conn, symbol, asof_date, view: str = "HRV",
              market: str | None = None):
    """按视角读 fetched_bars 中 date <= asof_date 的行。

    同一 (symbol, date) 多 source 时取先写入的一行（rowid
    最小，与 bars._own_cache_read 同口径）。返回 (rows, meta)：
    rows 为 dict 列表（date/open/high/low/close/volume/
    source/fetched_at/adjustment），日期升序；meta 含
    excluded_null_fetched_at / excluded_invalid_fetched_at /
    excluded_after_cutoff（PIT 排除三类计数，HRV 恒 0）、
    invalid_fetched_at（全集内非空但不可解析的行数，两视
    角都报）与 time_unverified（结果行中是否含 fetched_at
    不可考者——NULL 或不可解析）。
    """
    if view not in VIEWS:
        raise ValueError("invalid view: %r (allowed: HRV/PIT)" % (view,))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fetched_bars)")}
    adj_sel = "adjustment" if "adjustment" in cols else "NULL AS adjustment"
    raw = conn.execute(
        "SELECT date, open, high, low, close, volume, source,"
        " fetched_at, %s FROM fetched_bars WHERE symbol = ?"
        " AND date <= ? ORDER BY date ASC, rowid ASC" % adj_sel,
        (str(symbol), str(asof_date)[:10]),
    ).fetchall()
    by_date: dict[str, dict] = {}
    for r in raw:
        d = str(r[0])[:10]
        if d not in by_date:
            by_date[d] = {
                "date": d, "open": r[1], "high": r[2], "low": r[3],
                "close": r[4], "volume": r[5], "source": r[6],
                "fetched_at": r[7], "adjustment": r[8],
            }
    rows = [by_date[d] for d in sorted(by_date)]
    meta = {"excluded_null_fetched_at": 0,
            "excluded_invalid_fetched_at": 0,
            "excluded_after_cutoff": 0,
            "invalid_fetched_at": sum(
                1 for r in rows
                if r["fetched_at"] not in (None, "")
                and _tu.parse_ts(r["fetched_at"]) is None),
            "time_unverified": False}
    if view == "PIT":
        cutoff = pit_cutoff(asof_date, market)
        kept = []
        for row in rows:
            raw_f = row["fetched_at"]
            fetched = _tu.parse_ts(raw_f)
            if fetched is None:
                # fail-closed：不可考即不可知；NULL 与不可解析
                # 分桶计数，异常形态不与正常缺失混同。
                if raw_f is None or str(raw_f).strip() == "":
                    meta["excluded_null_fetched_at"] += 1
                else:
                    meta["excluded_invalid_fetched_at"] += 1
            elif fetched > cutoff:
                meta["excluded_after_cutoff"] += 1
            else:
                kept.append(row)
        rows = kept
    meta["time_unverified"] = any(
        _tu.parse_ts(r["fetched_at"]) is None for r in rows)
    return rows, meta


def events_asof(conn, pit_asof_date: str, market: str | None = None,
                anomalies: list | None = None):
    """PIT 事件读取：created_at（入库锚）<= 判定日当日终了
    的 discovery_events 行（dict 列表，按 id 升序）。

    补摄事件（如 data_date=11-20、created_at=11-23）在判定日
    11-20 不可见、11-23 才可见——禁止被提前引用。

    created_at 缺失/不可解析的事件行按 fail-closed 排除
    （无可信入库锚即不可知）；传入 anomalies 列表时逐行留
    痕 {"event_id", "reason"}（created_at_missing /
    created_at_unparseable），不静默消失（P0-1）。
    """
    cutoff = pit_cutoff(pit_asof_date, market)
    out = []
    for r in conn.execute(
            "SELECT * FROM discovery_events ORDER BY id").fetchall():
        raw_c = r["created_at"]
        created = _tu.parse_ts(raw_c)
        if created is None:
            if anomalies is not None:
                anomalies.append({
                    "event_id": r["id"],
                    "reason": ("created_at_missing"
                               if raw_c is None
                               or str(raw_c).strip() == ""
                               else "created_at_unparseable"),
                })
            continue
        if created <= cutoff:
            out.append(dict(r))
    return out
