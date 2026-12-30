#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 研究筛选快照服务（终端层只读，供 01/04 页面消费 P1 输出）。

- 只读：池工作副本以 mode=ro 打开；sim 库由调用方传入已建
  连接（应用层 _CONN），本模块不自建 sim 连接、不写任何库。
- 不硬编码窗口逻辑：窗口口径只在 P1 screening 模块内（用户
  2026-12-30 22:18 裁定：最近 N 个交易日、须满覆盖，缺失记
  None 不记 0）；本模块只消费 screen_candidates 的输出，口径
  改动时页面不用重改。
- screen_candidates 为纯计算（只读），可对同一池子按不同
  asof 重算——每日变化（新增/升级/降级/退出）即由今日与昨日
  两轮筛选对比算出（新增另以 first_seen_at 为准，池子
  append-only，list_candidates 本身不区分日期）。
"""
from __future__ import annotations

import sqlite3

from market_first.terminal import paths as _paths

GRADE_RANK = {"A": 4, "B": 3, "C": 2, "D": 1}


class _ReadOnlyPool:
    """screen_candidates 所需的池子最小只读适配器。

    与 CandidatePool 同口径的三个读方法（SELECT * 返回 dict 行）
    + .conn（_bars_from_pool_db 用）；连接以 mode=ro 打开，不
    跑 init_db、不做任何 DDL/写。只读工作副本
    （trial_runtime/pool_work.db），与 terminal queries 同源。
    """

    def __init__(self, db_path=None):
        p = str(db_path) if db_path else str(_paths.work_db_path())
        self.db_path = p
        self.conn = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        self.conn.row_factory = sqlite3.Row

    def list_candidates(self):
        rows = self.conn.execute(
            "SELECT * FROM candidates ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def get_by_id(self, cid):
        row = self.conn.execute(
            "SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        return dict(row) if row is not None else None

    def events_for(self, cid):
        rows = self.conn.execute(
            "SELECT * FROM discovery_events WHERE candidate_id=?"
            " ORDER BY id ASC", (cid,)).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def _latest_event_date(pool_conn):
    row = pool_conn.execute(
        "SELECT MAX(date(discovered_at)) AS d"
        " FROM discovery_events").fetchone()
    return row["d"] if row is not None else None


def screening_snapshot(sim_conn, asof=None, pool_path=None,
                       config=None):
    """对池内候选逐只做 P1 评分（只读，不落库）。

    sim_conn：应用层 _CONN（模型库连接，含 inst_lhb_daily）。
    asof 缺省取池子最新事件日（发现日）。返回 dict：
    available/asof/config_version/summary/results/by_grade/counts。
    池副本缺失或 sim_conn 不可用时返回 available=False（不抛）。
    """
    from market_first.screening import load_config, screen_candidates
    if sim_conn is None:
        return {"available": False, "reason": "模型库连接不可用"}
    try:
        pool = _ReadOnlyPool(pool_path)
    except Exception as exc:  # noqa: BLE001
        return {"available": False,
                "reason": "池工作副本不可用：%s" % exc}
    try:
        if asof is None:
            asof = _latest_event_date(pool.conn)
        if not asof:
            return {"available": False,
                    "reason": "池内无发现事件（无法定 asof）"}
        asof = str(asof)[:10]
        cfg = config or load_config()
        cands = pool.list_candidates()
        first_seen = {c.get("id"): str(c.get("first_seen_at") or "")[:10]
                      for c in cands}
        results, summary = screen_candidates(pool, sim_conn, asof,
                                             config=cfg)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "筛选计算失败：%s" % exc}
    finally:
        pool.close()
    for r in results:
        # 新增判定用：候选首次发现日（池子 append-only，list
        # 本身不区分日期，first_seen_at 是唯一的新增依据）。
        r["first_seen_at"] = first_seen.get(r.get("candidate_id"))
    by_grade = {"A": [], "B": [], "C": [], "D": [], "unrateable": []}
    for r in results:
        if r.get("rating_status") == "unrateable":
            by_grade["unrateable"].append(r)
        elif r.get("grade") in ("A", "B", "C", "D"):
            by_grade[r["grade"]].append(r)
        else:
            by_grade["unrateable"].append(r)
    counts = {g: len(v) for g, v in by_grade.items()}
    counts["rated"] = summary.get("rated", 0)
    counts["candidates"] = summary.get("candidates", len(results))
    return {
        "available": True,
        "asof": asof,
        "config_version": summary.get("config_version"),
        "summary": summary,
        "results": results,
        "by_grade": by_grade,
        "counts": counts,
    }


def previous_trading_day(asof, sim_conn):
    """asof 的前一个交易日（YYYY-MM-DD），取不到返回 None。

    优先 market_first.calendar；日历不可用时回退到
    inst_lhb_fetch_days 成功日序列。
    """
    from market_first.screening import trading_days_upto
    days = trading_days_upto(asof, 2, sim_conn=sim_conn)
    if len(days) < 2:
        return None
    d = days[0]
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def inst_daily_rows(sim_conn, symbol, limit=10):
    """个股研究证据入口：某只最近 N 日机构买卖行（日期 / 买入 /
    卖出 / 净买入 / trade_id / 来源）。只读；sim_conn 不可用
    或无行时返回空列表。"""
    if sim_conn is None or not symbol or limit is None \
            or limit <= 0:
        return []
    try:
        cur = sim_conn.cursor()
        cur.execute(
            "SELECT date, inst_buy, inst_sell, inst_net,"
            " trade_id, fetched_at FROM inst_lhb_daily"
            " WHERE symbol = ? ORDER BY date DESC LIMIT ?",
            (str(symbol), int(limit)))
        cols = [c[0] for c in cur.description]
        rows = []
        for row in cur.fetchall():
            d = dict(zip(cols, row))
            d["source"] = "inst_lhb_live"
            rows.append(d)
        return rows
    except Exception:  # noqa: BLE001
        return []


def daily_changes(today_snapshot, yesterday_snapshot, new_ids=None):
    """今日 vs 昨日分级对比，产出新增/升级/降级/退出四名单。

    - 新增：new_ids（当日 first_seen_at == asof 的候选 id 集）
      交今日结果；若未传 new_ids，则取今日有、昨日无的 id。
    - 升级/降级：两日皆有分级且 rank 变化（A>B>C>D；无法评级
      不参与升降级比较）。
    - 退出：昨日已评级、今日无法评级（数据丢失/不再可评）；
      池子 append-only，候选行本身不删除，故不以“行消失”
      计退出。
    返回 {new, upgraded, downgraded, exited}，每项为
    {candidate_id, symbol, name, grade, prev_grade, total_score}
    列表（按今日分数降序）。
    """
    def _by_id(snap):
        out = {}
        if isinstance(snap, dict):
            for r in snap.get("results") or []:
                out[r.get("candidate_id")] = r
        return out

    today = _by_id(today_snapshot)
    yest = _by_id(yesterday_snapshot)

    def _item(cid, prev_grade):
        r = today.get(cid) or yest.get(cid) or {}
        return {
            "candidate_id": cid,
            "symbol": r.get("symbol"),
            "name": r.get("name"),
            "grade": (today.get(cid) or {}).get("grade"),
            "prev_grade": prev_grade,
            "total_score": (today.get(cid) or {}).get("total_score"),
        }

    if new_ids is None:
        new_ids = [c for c in today if c not in yest]
    new = [_item(c, None) for c in new_ids if c in today]

    upgraded = []
    downgraded = []
    for cid, r in today.items():
        if cid not in yest:
            continue
        g0 = (yest[cid] or {}).get("grade")
        g1 = r.get("grade")
        if g0 in GRADE_RANK and g1 in GRADE_RANK:
            if GRADE_RANK[g1] > GRADE_RANK[g0]:
                upgraded.append(_item(cid, g0))
            elif GRADE_RANK[g1] < GRADE_RANK[g0]:
                downgraded.append(_item(cid, g0))
    exited = []
    for cid, r in yest.items():
        if r.get("rating_status") == "unrateable":
            continue
        t = today.get(cid)
        if t is not None and t.get("rating_status") == "unrateable":
            exited.append(_item(cid, r.get("grade")))

    def _key(item):
        s = item.get("total_score")
        return -s if s is not None else float("inf")

    for lst in (new, upgraded, downgraded, exited):
        lst.sort(key=_key)
    return {"new": new, "upgraded": upgraded,
            "downgraded": downgraded, "exited": exited}


def dynamics_summary(results):
    """Zone ① 机构动态汇总（只读 results，不碰库）。

    返回：top_net_buy（今日净买入最大 3 只）、top_net_sell
    （今日净卖出最大 3 只）、consecutive_buyers（连续净买
    >= 2 天的只数与名单）、anomalies（异常只数与名单：数据
    异常 / 身份不确定 / 关键事件质量非 VALID）。
    今日净买/净卖以 level2.activity.latest_net 为准（最新一
    日机构净买入）；无最新日值者不计入。
    """
    buys = []
    sells = []
    consec = []
    anomalies = []
    for r in results or []:
        if not isinstance(r, dict):
            continue
        lv2 = r.get("level2") or {}
        act = lv2.get("activity") or {}
        latest = act.get("latest_net")
        if latest is not None:
            if latest > 0:
                buys.append((latest, r))
            elif latest < 0:
                sells.append((latest, r))
        nbd = (lv2.get("consecutive") or {}).get("net_buy_days")
        if nbd is not None and nbd >= 2:
            consec.append((nbd, r))
        reasons = []
        if (lv2.get("data_anomaly") or {}).get("anomaly"):
            reasons.append("data_anomaly")
        if (r.get("dedup") or {}).get("uncertain_event_ids"):
            reasons.append("uncertain_dedup")
        # 质量异常只计 CONFLICT / MISSING（阻断级）；UNVERIFIED
        # 是单源机构事件的正常态（未双源核验），不算异常，
        # 否则全池都会被标异常。
        qs = (r.get("level3") or {}).get("data_quality") or {}
        if any(s in ("CONFLICT", "MISSING") for s in
               (qs.get("quality_statuses") or [])):
            reasons.append("quality_blocking")
        if reasons:
            anomalies.append((r, reasons))
    buys.sort(key=lambda t: -t[0])
    sells.sort(key=lambda t: t[0])
    consec.sort(key=lambda t: -t[0])
    return {
        "top_net_buy": [
            {"symbol": r.get("symbol"), "name": r.get("name"),
             "grade": r.get("grade"), "total_score": r.get(
                 "total_score"), "latest_net": v,
             "latest_date": (lv2.get("activity") or {}).get(
                 "latest_date")}
            for v, r in buys[:3]
            for lv2 in [r.get("level2") or {}]],
        "top_net_sell": [
            {"symbol": r.get("symbol"), "name": r.get("name"),
             "grade": r.get("grade"), "total_score": r.get(
                 "total_score"), "latest_net": v,
             "latest_date": (lv2.get("activity") or {}).get(
                 "latest_date")}
            for v, r in sells[:3]
            for lv2 in [r.get("level2") or {}]],
        "consecutive_buyers": [
            {"symbol": r.get("symbol"), "name": r.get("name"),
             "grade": r.get("grade"), "total_score": r.get(
                 "total_score"), "net_buy_days": n}
            for n, r in consec],
        "consecutive_count": len(consec),
        "anomalies": [
            {"symbol": r.get("symbol"), "name": r.get("name"),
             "grade": r.get("grade"), "reasons": reasons}
            for r, reasons in anomalies],
        "anomaly_count": len(anomalies),
    }
