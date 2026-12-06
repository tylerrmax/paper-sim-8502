#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一时间语义（V3.0 优先修复批 P0-2 / PIT 时间穿越风险）。

全线读取点此前各自解释时间（pit 按 Asia/Shanghai 补裸串、
validation 转上海、ops 按 UTC 补裸串、比较口径散落在各
调用点），同一时间串在不同消费者处可能得出不同可见性结
论。本模块是**唯一**的时间解析与 PIT 截止实现，口径冻结
如下（变更须升版并全量回归）：

- 基准时区：Asia/Shanghai（覆盖市场 CN/HK 均为 UTC+8；
  市场本地时区经 calendar.market_tz 取得，未知市场回退
  基准时区——仅作时区用途，不构成日历确认）。
- 存储格式：ISO 8601，带时区偏移，秒级精度落字（生产侧
  _now_iso 既有口径）；解析接受微秒与 'Z' 后缀，比较一律
  按**时刻**（aware datetime）进行，与字符串形态无关。
- 裸串（无时区）解释：按基准时区 Asia/Shanghai 本地时间
  ——全线唯一解释，禁止任何读取点另作 UTC/本地猜测。
- 解析失败（None / 空串 / 不可解析）：返回 None，语义为
  「时间不可考」；消费者必须 fail-closed（PIT 不可见、
  门禁判缺项），不得猜测、不得以其他时间替代。
- PIT 截止规则（asof 可见性边界）：判定日 D 的上界 =
  D 当日 23:59:59.999999（市场本地时区）。fetched_at
  **<= 上界** 视为当时可知（含恰等于上界者）；fetched_at
  落在 D+1 日 00:00:00 起一律不可知。盘中 asof（带时刻）
  的上界即该时刻本身，同为 <= 含边界。
- 服务器时钟容差：声称时间晚于服务器当前时刻 120 秒以
  上视为未来时间异常（与 discovery_events 触发器的 120
  秒口径一致），消费者 fail-closed。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

BASE_TZ = ZoneInfo("Asia/Shanghai")
FUTURE_TOLERANCE = timedelta(seconds=120)


def parse_ts(value) -> datetime | None:
    """ISO 时间串/datetime -> aware datetime（基准口径）。

    - datetime 入参：naive 按基准时区补齐，aware 原样返回；
    - date 入参：当日 00:00:00（基准时区）；
    - 字符串：'Z' 后缀转 +00:00 后 fromisoformat 解析，
      naive 按基准时区解释；
    - None / 空串 / 不可解析 -> None（时间不可考）。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time(0, 0), tzinfo=BASE_TZ)
    else:
        s = str(value).strip()
        if not s:
            return None
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BASE_TZ)
    return dt


def parse_ts_strict(value) -> datetime:
    """parse_ts 的严格版：不可解析抛 ValueError。

    供历史上「解析失败即抛错」的调用点（如 validation 的
    收盘确认入参）保持原有异常语义，不静默吞错。
    """
    dt = parse_ts(value)
    if dt is None:
        raise ValueError("unparseable timestamp: %r" % (value,))
    return dt


def is_parseable(value) -> bool:
    return parse_ts(value) is not None


def now_dt() -> datetime:
    """服务器当前时刻（基准时区，微秒精度）。"""
    return datetime.now(BASE_TZ)


def now_iso() -> str:
    """服务器当前时刻的规范落字形态（基准时区、秒级）。"""
    return now_dt().isoformat(timespec="seconds")


def day_end_cutoff(date_str, market: str | None = None) -> datetime:
    """判定日当日终了上界：date_str 当日 23:59:59.999999
    （市场本地时区，未知市场回退基准时区）。"""
    tz = BASE_TZ
    if market:
        from market_first import calendar as _cal
        mtz = _cal.market_tz(market)
        if mtz is not None:
            tz = mtz
    d = datetime.fromisoformat(str(date_str)[:10]).date()
    return datetime.combine(d, time(23, 59, 59, 999999), tzinfo=tz)


def visible_at(fetched_at, cutoff: datetime) -> bool | None:
    """PIT 可见性判定（唯一实现）：fetched_at <= cutoff ->
    True（当时可知，含恰等于边界）；> cutoff -> False；
    fetched_at 不可考（None/不可解析）-> None（消费者必须
    按不可知 fail-closed，不得默认可见）。"""
    fetched = parse_ts(fetched_at)
    if fetched is None:
        return None
    return fetched <= cutoff


def is_future_anomaly(ts, now: datetime | None = None) -> bool:
    """声称时间是否构成未来异常：晚于服务器时刻 + 120 秒
    容差。不可解析返回 True（异常方向收敛，与 fail-closed
    一致——调用方须先区分 None 的「不可考」语义时用
    parse_ts 自行判断，本函数只答「是否异常」）。"""
    dt = parse_ts(ts)
    if dt is None:
        return True
    ref = now if now is not None else now_dt()
    return dt > ref + FUTURE_TOLERANCE


def shanghai_date(value) -> str | None:
    """时间串 -> 其 Asia/Shanghai 日历日期（YYYY-MM-DD）；
    不可解析返回 None。"""
    dt = parse_ts(value)
    if dt is None:
        return None
    return dt.astimezone(BASE_TZ).date().isoformat()


__all__ = [
    "BASE_TZ", "FUTURE_TOLERANCE", "parse_ts", "parse_ts_strict",
    "is_parseable", "now_dt", "now_iso", "day_end_cutoff",
    "visible_at", "is_future_anomaly", "shanghai_date",
]
