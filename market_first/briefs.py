#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Top 标的入池备料（V3.0 第四阶段 S4-1 / M-03 pool_briefs）。

设计依据：docs/S4-1-DESIGN-20261124.md §2/§3/§4。纪律要点：

- 只加新表 pool_briefs（M-03），不改任何既有表/触发器；
  ensure_s4_schema 幂等，由本模块自己的通道调用（与
  windows 调 ensure_s3_schema 同模式），db.py 不动。
- 备料不是买入依据：buy_basis 列 DEFAULT 0 且
  **CHECK(buy_basis = 0)**——DB 层就不可能把本阶段备料标
  为买入依据；导出包 manifest/csv 亦恒 buy_basis=false。
  本模块不写 approvals、不改 promotion_status、不建样本、
  不调用 judge（与 mf-judge-1.0 晋升门完全隔离）。
- 发现入口不新开：备料只消费既有受控通道落字的事件与候
  选；逐事件过第一段出口门禁（gates.exit_gate_event），
  发现时间只认事件 created_at 服务器锚，discovered_at 声
  称值不进任何判定。
- 反证必填门禁：counter_evidence 由事实规则集从数据派生；
  派生不出 -> 备料判不齐全、进 pending_evidence 队列（指
  令第二段出口），备料行保留落字、不删除不静默。
- rel_strength（相对板块表现）恒 NULL：系统内无板块收益
  基准数据，以大盘代替属自创口径（C-04 禁止）；口径定版
  属 S4-2 待用户确认，本批只在 classification_json 中记
  明 unavailable 原因（NULL 纪律，不转 0）。
- BRIEF_VERSION 为模块常量，调用方不可覆盖。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path

from market_first import classify as _cls
from market_first import gates as _gates
from market_first import pit as _pit
from market_first import quality as _quality
from market_first import timeutil as _tu
from market_first import windows as _win
from market_first.db import ensure_s2_ops_schema
from market_first.sectors import SectorMap, UNKNOWN

BRIEF_VERSION = "mf-brief-1.0"

_S4_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS pool_briefs (
    id INTEGER PRIMARY KEY,
    chain_id TEXT NOT NULL,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id),
    asof_date TEXT NOT NULL,
    view TEXT NOT NULL DEFAULT 'HRV',
    opportunity_type TEXT,
    rank_in_type INTEGER,
    sector_industry TEXT,
    sector_concept TEXT,
    sector_evidence_json TEXT,
    rel_strength REAL,
    trigger_fact TEXT,
    reason TEXT,
    history_coverage TEXT,
    risks_json TEXT,
    counter_evidence TEXT,
    invalid_if TEXT,
    dq_status TEXT,
    coverage_status TEXT,
    source_nature TEXT,
    brief_version TEXT NOT NULL,
    classification_json TEXT,
    score_json TEXT,
    buy_basis INTEGER NOT NULL DEFAULT 0 CHECK (buy_basis = 0),
    status TEXT NOT NULL DEFAULT 'pending_evidence',
    created_at TEXT NOT NULL,
    actor TEXT,
    UNIQUE(chain_id, asof_date, view, brief_version)
);

CREATE INDEX IF NOT EXISTS idx_pool_briefs_candidate
    ON pool_briefs(candidate_id);
CREATE INDEX IF NOT EXISTS idx_pool_briefs_chain
    ON pool_briefs(chain_id);
"""


def ensure_s4_schema(conn) -> None:
    """幂等补齐 S4 结构（只建新表/索引，不动既有行）。"""
    conn.executescript(_S4_TABLES_SQL)
    conn.commit()


def _chain_id(candidate_id: int) -> str:
    return "MF-%d" % candidate_id


def _calendar_market(cand_market, symbol):
    m = str(cand_market or "")
    if m in ("SH", "SZ", "BJ", "HK"):
        return m
    return _win.calendar_market_for(m, str(symbol or ""))


def _parse_json(text):
    try:
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# 备料字段派生（事实规则集，全部来自数据、无套话填充）
# ---------------------------------------------------------------------------

def _quality_rollup(window_rows, events) -> tuple[str, str, str]:
    """备料三维质量：窗口行汇总（A/B 维）+ 事件来源性质（C 维）。

    C 维 origin 由 pit.classify_origin 服务器侧派生（最新
    事件 data_date vs created_at 入库锚）；verification 按
    事件来源数经 quality.derive_verification 派生（单源
    SINGLE_SOURCE、双源未核验 DUAL_PENDING，不冒标）。
    """
    if not window_rows:
        dq, coverage = "MISSING", "NONE"
    else:
        used = [r.get("bars_used") or 0 for r in window_rows]
        if all(u == 0 for u in used):
            coverage = "NONE"
        elif all(r.get("coverage_status") == "FULL"
                 for r in window_rows):
            coverage = "FULL"
        else:
            coverage = "PARTIAL"
        statuses = [r.get("dq_status") for r in window_rows]
        if coverage == "NONE":
            dq = "MISSING"
        elif "CONFLICT" in statuses:
            dq = "CONFLICT"
        elif "STALE" in statuses:
            dq = "STALE"
        elif "PARTIAL" in statuses or coverage == "PARTIAL":
            dq = "PARTIAL"
        else:
            dq = "VALID"
    if events:
        latest = events[-1]
        ev = _parse_json(latest.get("evidence_json"))
        origin = _pit.classify_origin(
            ev.get("data_date") or latest.get("price_data_time"),
            latest.get("created_at"))
        n_sources = len({e.get("source_id") for e in events
                         if e.get("source_id")})
        verification = _quality.derive_verification(n_sources)
    else:
        origin, verification = "LIVE", "UNVERIFIED"
    nature = _quality.compose_source_nature(origin, verification)
    _quality.validate_status_combo(dq, coverage, nature)
    return dq, coverage, nature


def _counter_evidence(features, sector, nature, cand_name) -> list[str]:
    items: list[str] = []
    _origin, verification = _quality.parse_source_nature(nature)
    if verification == "SINGLE_SOURCE":
        items.append("证据仅单一来源（机构席位聚合），未经双源核验")
    elif verification == "UNVERIFIED":
        items.append("来源未经核验，证据可信度未确立")
    elif verification == "DUAL_PENDING":
        items.append("双源已到齐但核验未完成（观察模式），结论待核验")
    if not sector["matched"]:
        items.append("板块归属 UNKNOWN：无母板映射，无板块共振证据")
    ret60 = features.get("ret_w60")
    if ret60 is not None and ret60 < 0:
        items.append("W60 窗口收益为负（%.1f%%），长窗趋势仍向下"
                     % (ret60 * 100,))
    pos60 = features.get("pos_w60")
    if pos60 is not None and pos60 > 0.9:
        items.append("收盘位于 W60 高低区间 %.0f%% 高位，追高回撤风险"
                     % (pos60 * 100,))
    volr = features.get("vol_ratio_w20")
    if volr is not None and volr < 1.0:
        items.append("W20 末日量比 %.2f < 1，量能未配合价格形态" % volr)
    if cand_name and "ST" in str(cand_name).upper():
        items.append("标的带 ST 标记，存在退市与流动性风险")
    return items


def _risks(features, sector, nature, window_rows, cand_name) -> list[str]:
    risks: list[str] = []
    if cand_name and "ST" in str(cand_name).upper():
        risks.append("ST 标的：涨跌幅限制与退市风险")
    _origin, verification = _quality.parse_source_nature(nature)
    if verification in ("SINGLE_SOURCE", "UNVERIFIED", "DUAL_PENDING"):
        risks.append("证据来源核验等级：%s" % verification)
    if not sector["matched"]:
        risks.append("板块归属未知（UNKNOWN），板块联动风险不可评估")
    partial = [r["window"] for r in window_rows
               if r.get("dq_status") == "PARTIAL"]
    if partial:
        risks.append("窗口覆盖不全：%s（形态读数可信度打折）"
                     % "/".join(partial))
    vol = None
    for r in window_rows:
        if r["window"] == "W20":
            vol = r.get("volatility")
    if vol is not None and vol > 0.03:
        risks.append("W20 日收益波动率 %.1f%%，波动水平偏高"
                     % (vol * 100,))
    ret60 = features.get("ret_w60")
    if ret60 is not None and ret60 < -0.3:
        risks.append("W60 累计跌幅 %.1f%%，长窗下行趋势未改"
                     % (ret60 * 100,))
    return risks


def _invalid_if(classification, features, rows_by_window) -> str:
    otype = classification.get("opportunity_type")
    status = classification.get("status")
    if status == "insufficient":
        return "数据充分性未过门禁：补齐必需窗口数据后重评，当前无失效条件可言"
    if otype == "breakout":
        w20 = rows_by_window.get("W20") or {}
        ma = w20.get("ma_value")
        ma_txt = ("%.2f" % ma) if ma is not None else "W20 均值"
        return ("收盘跌回 W20 均值 %s 下方且 W5 收益转负 -> 趋势突破"
                "形态失效" % ma_txt)
    if otype == "low_base":
        w60 = rows_by_window.get("W60") or {}
        low = w60.get("low")
        low_txt = ("%.2f" % low) if low is not None else "W60 低点"
        return ("收盘跌破 W60 低点 %s -> 低位结构失效；或 W5 收益"
                "跌破 -3%% 加速下跌 -> 企稳假设失效" % low_txt)
    return ("形态未达任一类提案判别门槛，无持仓含义；新发现事件或"
            "窗口形态变化后重评")


def _history_coverage(window_rows) -> str:
    if not window_rows:
        return "无窗口数据（window_stats 无行）"
    parts = ["%s %s/%s" % (r["window"], r.get("bars_used"),
                           r.get("bars_expected"))
             for r in sorted(window_rows,
                             key=lambda r: r["window"])]
    dates = [r.get("last_bar_date") for r in window_rows
             if r.get("last_bar_date")]
    tail = ("；末 bar %s" % max(dates)) if dates else ""
    return " · ".join(parts) + tail


def _trigger_fact(latest_event) -> str | None:
    if latest_event is None:
        return None
    cond = latest_event.get("trigger_condition")
    if not cond:
        return None
    ev = _parse_json(latest_event.get("evidence_json"))
    bits = [str(cond), "事件 #%s" % latest_event.get("id")]
    if ev.get("data_date"):
        bits.append("data_date %s" % ev["data_date"])
    if ev.get("inst_net") is not None:
        bits.append("机构净买额 %.0f" % float(ev["inst_net"]))
    if ev.get("trade_id"):
        bits.append("trade_id %s" % ev["trade_id"])
    return "；".join(bits)


def _reason(classification, latest_event) -> str:
    ev = _parse_json(latest_event.get("evidence_json")) \
        if latest_event else {}
    head = "发现触发：%s" % (latest_event.get("trigger_condition")
                            if latest_event else "无事件")
    status = classification.get("status")
    otype = classification.get("opportunity_type")
    if status == "classified":
        body = ("分类（%s，判别口径 %s 为 PROPOSAL 待用户确认）："
                "归为 %s 型" % (classification.get("class_version"),
                                classification.get("config_version"),
                                otype))
        if classification.get("also_matches"):
            body += "（兼类：%s，主类按 margin 裁定）" % (
                ",".join(classification["also_matches"]),)
    elif status == "insufficient":
        body = "分类数据充分性未过门禁，暂不归类"
    else:
        body = "分类：未达任一类提案判别门槛（unclassified）"
    if ev.get("inst_net") is not None:
        body += "；机构净买额 %.0f" % float(ev["inst_net"])
    return "%s；%s" % (head, body)


# ---------------------------------------------------------------------------
# 备料生成（第二段入口衔接 + 分类 + 落字 + 门禁入队 + 排序）
# ---------------------------------------------------------------------------

def generate_briefs(conn, asof_date: str, view: str = "HRV",
                    actor: str = "s4_briefs",
                    sector_map: SectorMap | None = None) -> dict:
    """对池内全部候选生成一版备料（asof/view/brief_version 定版）。

    流程：第一段出口门禁衔接 -> 窗口消费 -> 分类 -> 板块
    归属 -> 备料 12 项派生 -> 齐全性门禁（不齐全入待补证
    队列）-> 同类排序（原型评分，PROPOSAL）。返回计数摘要。
    """
    if view not in _pit.VIEWS:
        raise ValueError("invalid view: %r (allowed: HRV/PIT)" % (view,))
    asof = str(asof_date)[:10]
    today = _tu.now_dt().date().isoformat()
    if asof > today:
        raise ValueError("asof %s is in the future (server date %s)"
                         % (asof, today))
    ensure_s2_ops_schema(conn)
    ensure_s4_schema(conn)
    smap = sector_map if sector_map is not None else SectorMap()
    # 第一段出口门禁：不合格事件由门禁本身入 pending_evidence
    _gates.run_exit_gate(conn)

    candidates = [dict(r) for r in conn.execute(
        "SELECT * FROM candidates ORDER BY id ASC")]
    summary = {"asof_date": asof, "view": view,
               "brief_version": BRIEF_VERSION,
               "candidates": len(candidates), "ready": 0,
               "unclassified": 0, "pending_evidence": 0,
               "by_type": {"breakout": 0, "low_base": 0},
               "sector_unknown": 0, "queued_brief_ids": []}
    scored: dict[str, list] = {"breakout": [], "low_base": []}

    for cand in candidates:
        cid = cand["id"]
        chain_id = _chain_id(cid)
        events = [dict(r) for r in conn.execute(
            "SELECT * FROM discovery_events WHERE candidate_id=?"
            " ORDER BY id ASC", (cid,))]
        latest = events[-1] if events else None
        intake_ok = any(
            _gates.exit_gate_event(conn, e["id"])["passed"]
            for e in events)
        cal_market = _calendar_market(cand.get("market"),
                                      cand.get("symbol"))
        window_rows = []
        if cal_market:
            window_rows = _win.get_window_stats(
                conn, symbol=cand["symbol"], market=cal_market,
                asof_date=asof, view=view)
        classification = _cls.classify_candidate(window_rows, asof)
        features = classification["features"]
        rows_by_window = {r["window"]: r for r in window_rows}
        sector = smap.lookup(cand["symbol"])
        if not sector["matched"]:
            summary["sector_unknown"] += 1
        dq, coverage, nature = _quality_rollup(window_rows, events)
        counter = _counter_evidence(features, sector, nature,
                                    cand.get("name"))
        risks = _risks(features, sector, nature, window_rows,
                       cand.get("name"))
        invalid_if = _invalid_if(classification, features,
                                 rows_by_window)
        trigger_fact = _trigger_fact(latest)
        score = None
        if classification["status"] == "classified":
            score = _cls.score_candidate(
                features, classification["opportunity_type"])
        input_refs = {
            "event_ids": [e["id"] for e in events],
            "source_id": latest.get("source_id") if latest else None,
            "source_version": (latest.get("source_version")
                               if latest and "source_version"
                               in latest else None),
            "event_created_at_anchor": (latest.get("created_at")
                                        if latest else None),
            "window_rows": [
                {"window": r["window"],
                 "bars_data_version": r["bars_data_version"],
                 "calc_version": r["calc_version"]}
                for r in window_rows],
            "sector_mapping_provenance": sector["evidence"].get(
                "provenance"),
        }
        classification_full = dict(classification)
        classification_full["input_refs"] = input_refs
        classification_full["rel_strength_note"] = (
            "sector benchmark unavailable in-system; rel_strength"
            " is NULL (not computed, not zero)")

        missing: list[str] = []
        if not intake_ok:
            missing.append("stage1_exit_gate_failed")
        if classification["status"] == "insufficient":
            missing.append("classification_insufficient")
        if not counter:
            missing.append("counter_evidence")
        if not trigger_fact:
            missing.append("trigger_fact")
        if missing:
            status = "pending_evidence"
        elif classification["status"] == "unclassified":
            status = "unclassified"
        else:
            status = "ready"

        # 落字口径：同 (chain_id, asof, view, brief_version) 重跑
        # 时原地更新同一行（保留首次 created_at 与行 id）——
        # INSERT OR REPLACE 会换新 id，使 queue_items 的
        # ref_id 指向被删行、重复入队，属血缘断裂，故不用。
        values = (
            classification.get("opportunity_type"), None,
            sector["sector_industry"], sector["sector_concept"],
            json.dumps(sector["evidence"], ensure_ascii=False),
            None, trigger_fact,
            _reason(classification, latest),
            _history_coverage(window_rows),
            json.dumps(risks, ensure_ascii=False),
            "；".join(counter) if counter else None,
            invalid_if, dq, coverage, nature,
            json.dumps(classification_full, ensure_ascii=False),
            json.dumps(score, ensure_ascii=False)
            if score is not None else None,
            status, actor)
        existing = conn.execute(
            "SELECT id FROM pool_briefs WHERE chain_id=?"
            " AND asof_date=? AND view=? AND brief_version=?",
            (chain_id, asof, view, BRIEF_VERSION)).fetchone()
        if existing is not None:
            brief_id = existing["id"]
            conn.execute(
                "UPDATE pool_briefs SET opportunity_type=?,"
                " rank_in_type=?, sector_industry=?,"
                " sector_concept=?, sector_evidence_json=?,"
                " rel_strength=?, trigger_fact=?, reason=?,"
                " history_coverage=?, risks_json=?,"
                " counter_evidence=?, invalid_if=?, dq_status=?,"
                " coverage_status=?, source_nature=?,"
                " classification_json=?, score_json=?, status=?,"
                " actor=? WHERE id=?",
                values + (brief_id,))
        else:
            cur = conn.execute(
                "INSERT INTO pool_briefs (chain_id, candidate_id,"
                " asof_date, view, opportunity_type, rank_in_type,"
                " sector_industry, sector_concept,"
                " sector_evidence_json, rel_strength, trigger_fact,"
                " reason, history_coverage, risks_json,"
                " counter_evidence, invalid_if, dq_status,"
                " coverage_status, source_nature, brief_version,"
                " classification_json, score_json, buy_basis,"
                " status, created_at, actor) VALUES (?,?,?,?,?,"
                "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (chain_id, cid, asof, view,
                 values[0], values[1], values[2], values[3],
                 values[4], values[5], values[6], values[7],
                 values[8], values[9], values[10], values[11],
                 values[12], values[13], values[14],
                 BRIEF_VERSION, values[15], values[16], 0,
                 values[17], _tu.now_iso(), values[18]))
            brief_id = cur.lastrowid
        conn.commit()
        if status == "pending_evidence":
            summary["pending_evidence"] += 1
            _gates.enqueue(
                conn, "pending_evidence", "stage2_brief",
                "pool_briefs", brief_id,
                "brief incomplete: %s" % ",".join(missing))
            summary["queued_brief_ids"].append(brief_id)
        elif status == "unclassified":
            summary["unclassified"] += 1
        else:
            summary["ready"] += 1
            otype = classification["opportunity_type"]
            summary["by_type"][otype] += 1
            scored[otype].append(
                (brief_id, cid,
                 score["score"] if score else None))

    # 同类排序（原型评分 PROPOSAL）：分降序、同分/无分以
    # candidate_id 升序定序（确定性）；无分者排有分者之后。
    for otype, items in scored.items():
        items.sort(key=lambda x: (x[2] is None,
                                  -(x[2] or 0.0), x[1]))
        for rank, (brief_id, _cid, _s) in enumerate(items, start=1):
            conn.execute(
                "UPDATE pool_briefs SET rank_in_type=? WHERE id=?",
                (rank, brief_id))
    conn.commit()
    return summary


def get_briefs(conn, asof_date: str | None = None,
               view: str | None = None,
               trusted_only: bool = True) -> list[dict]:
    """读备料行。trusted_only=True（默认）只返回 brief_version
    等于本模块常量的行——直写 SQL 伪造的异版本行不可见。"""
    sql = "SELECT * FROM pool_briefs WHERE 1=1"
    params: list = []
    if trusted_only:
        sql += " AND brief_version = ?"
        params.append(BRIEF_VERSION)
    if asof_date is not None:
        sql += " AND asof_date = ?"
        params.append(str(asof_date)[:10])
    if view is not None:
        sql += " AND view = ?"
        params.append(view)
    sql += " ORDER BY candidate_id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# 备料包导出（第二段产物；不是第六阶段 deliveries 交付包）
# ---------------------------------------------------------------------------

def generate_prep_pack(conn, asof_date: str, view: str,
                       out_root: str | Path) -> dict:
    """生成备料包目录（版本化命名、已存在则顺延序号不覆盖）。

    manifest 明示 stage='stage2_brief'、validation_conclusion
    ='NOT_EVALUATED'、buy_basis=false 与依赖状态
    READY_FOR_AUDIT（未审计）——不冒充 09 契约交付包。
    """
    briefs = get_briefs(conn, asof_date=asof_date, view=view)
    base = Path(out_root) / ("%s_%s_%s" % (
        str(asof_date)[:10], view, BRIEF_VERSION))
    target = base
    n = 2
    while target.exists():
        target = Path(str(base) + "-%d" % n)
        n += 1
    target.mkdir(parents=True)

    counts = {"total": len(briefs), "ready": 0, "unclassified": 0,
              "pending_evidence": 0, "sector_unknown": 0,
              "by_type": {"breakout": 0, "low_base": 0}}
    for b in briefs:
        counts[b["status"]] = counts.get(b["status"], 0) + 1
        if b["status"] == "ready" and b.get("opportunity_type"):
            counts["by_type"][b["opportunity_type"]] += 1
        if b.get("sector_industry") == UNKNOWN:
            counts["sector_unknown"] += 1

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "chain_id", "candidate_id", "market", "symbol", "name",
        "opportunity_type", "rank_in_type", "score_proposal",
        "sector_industry", "sector_concept", "status",
        "dq_status", "coverage_status", "source_nature",
        "buy_basis"])
    cand_by_id = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM candidates")}
    for b in briefs:
        cand = cand_by_id.get(b["candidate_id"]) or {}
        score = None
        if b.get("score_json"):
            score = _parse_json(b["score_json"]).get("score")
        writer.writerow([
            b["chain_id"], b["candidate_id"], cand.get("market"),
            cand.get("symbol"), cand.get("name"),
            b.get("opportunity_type") or "",
            b.get("rank_in_type") or "", score,
            b.get("sector_industry"), b.get("sector_concept") or "",
            b["status"], b.get("dq_status"), b.get("coverage_status"),
            b.get("source_nature"), "false"])
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    (target / "briefs.csv").write_bytes(csv_bytes)

    lines = ["# 备料包（第二段 · Top 标的入池备料）", "",
             "- asof：%s；view：%s；brief_version：%s"
             % (asof_date, view, BRIEF_VERSION),
             "- 依赖状态：S1–S3 能力为 READY_FOR_AUDIT（未审计）；"
             "本包 buy_basis=false，不构成买入依据；验证结论"
             " NOT_EVALUATED（第四段未运行）。", ""]
    for b in briefs:
        cand = cand_by_id.get(b["candidate_id"]) or {}
        lines += [
            "## %s %s（%s）" % (cand.get("symbol"), cand.get("name"),
                                b["chain_id"]),
            "- 类型/排序：%s / %s；状态：%s"
            % (b.get("opportunity_type") or "—",
               b.get("rank_in_type") or "—", b["status"]),
            "- 板块：%s / %s" % (b.get("sector_industry"),
                                 b.get("sector_concept") or "—"),
            "- 触发事实：%s" % (b.get("trigger_fact") or "—"),
            "- 入池理由：%s" % (b.get("reason") or "—"),
            "- 历史覆盖：%s" % (b.get("history_coverage") or "—"),
            "- 风险：%s" % (b.get("risks_json") or "[]"),
            "- 反证：%s" % (b.get("counter_evidence") or "（缺）"),
            "- 失效条件：%s" % (b.get("invalid_if") or "—"),
            "- 质量三维：%s / %s / %s"
            % (b.get("dq_status"), b.get("coverage_status"),
               b.get("source_nature")),
            ""]
    md_bytes = "\n".join(lines).encode("utf-8")
    (target / "prep_pack.md").write_bytes(md_bytes)

    manifest = {
        "pack_id": target.name,
        "stage": "stage2_brief",
        "generated_at": _tu.now_iso(),
        "asof_date": str(asof_date)[:10],
        "view": view,
        "brief_version": BRIEF_VERSION,
        "class_version": _cls.CLASSIFY_VERSION,
        "score_config_version": _cls.SCORE_PROPOSAL["config_version"],
        "score_config_status": _cls.SCORE_PROPOSAL["status"],
        "dependency_status": "S1-S3 capabilities READY_FOR_AUDIT"
                             " (unaudited)",
        "validation_conclusion": "NOT_EVALUATED",
        "buy_basis": False,
        "counts": counts,
        "content_hash": {
            "briefs.csv": hashlib.sha256(csv_bytes).hexdigest(),
            "prep_pack.md": hashlib.sha256(md_bytes).hexdigest(),
        },
    }
    # §7.4 规范化（S4-2 设计补正批定版）：manifest 键按字典序
    # （sort_keys）、ensure_ascii=False、缩进 2、LF、无尾随
    # 换行——跨版本/跨机器可复算；content_hash 不覆盖
    # manifest 本身，故键序变化不影响包哈希。
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2,
                   sort_keys=True),
        encoding="utf-8")
    return {"dir": str(target), "manifest": manifest}
