#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备料质量复核机制（V3.0 第四阶段 S4-2 / M-09 brief_review_records）。

设计依据：docs/S4-2-DESIGN-20261124.md §2 及 **§7 补正口径**
（2026-11-24 设计补正批 b05d113，本模块按 §7 对齐实现，
与 §1–§6 原文冲突处以 §7 为准）。迁移编号：08 号迁移清单
M-01…M-08 已全部分配（M-03=pool_briefs），本表顺延取 **M-09**。
M-09 表为本批新建、未在任何持久库落过旧形态（23070d4 的三值
verdict 旧形态只存在于其临时测试库），本批直接以 §7 形态建表。

纪律要点（§7 对齐）：

- 只加新表 brief_review_records（只追加：DB 触发器拒绝
  UPDATE/DELETE），不改任何既有表/触发器；ensure 函数幂等，
  由本模块自己的通道调用（与 briefs.ensure_s4_schema 同模式），
  db.py 不动。
- 复核是**质量抽查**，不是验证结论：verdict 五值
  （clean / explained / unexplained / unreviewable /
  blocked_upstream，§7.3）与第四段验证结论
  （PASS/REJECT/INSUFFICIENT/NOT_APPLICABLE）命名与语义完全
  分立；复核不改 pool_briefs 任何字段、不改 promotion_status、
  不写 approvals、不建 forward 样本、不调用 judge。
- 14 项逐项检查落**六态项状态**（§7.3）：MATCH /
  EXPLAINED_DIFF / UNEXPLAINED_DIFF / NOT_REVIEWABLE /
  UPSTREAM_BLOCKED / INPUT_MISSING；聚合优先级
  blocked_upstream > unreviewable > unexplained > explained >
  clean，fail-closed——不可复核 / 上游阻断 / 输入缺失不得
  记 clean，复核程序未对某项产出状态时按 INPUT_MISSING 补记。
- **历史映射版本绑定**（§7.1）：板块项（第 3、4 项）复核只用
  备料 provenance 记录的映射版本——先按 provenance 的文件
  SHA256 在版本归档中定位并校验哈希，方可使用；当前快照只
  用于 provenance 正指向其哈希的备料；版本文件缺失或哈希
  不一致记 NOT_REVIEWABLE，严禁用新版替代，「映射版本变化」
  不再是板块项差异的合法解释（同版本文件下出现差异只能是
  落字错误或篡改，按 UNEXPLAINED_DIFF 处置）。
- **事务原子性与幂等**（§7.2）：一次复核的全部落字（复核
  记录一行 + 需要入队时的 queue_items 行）在同一事务内
  完成（SAVEPOINT 包裹，任一写入失败整体回滚）；幂等键
  review_key = (chain_id, asof_date, view, brief_version,
  reviewer_rule_version, rule_config_hash, input_fingerprint)，
  同键已存在已提交记录时跳过（不写新行、不重复入队、返回
  既有 review_id），任一成分变化即新键、新行留痕。队列写入
  不走 gates.enqueue——其内部自带 commit，无法参与本事务，
  故在事务内以同口径 SQL 直写（queue_type/stage/ref 口径
  与 gates.enqueue 一致）。
- **全量复核写死**（§7.5）：每次复核覆盖当次备料全部行，
  无抽样参数、无数量/成本自动切换路径；抽样为未批准提案，
  本模块不设其任何入口。
- 备料包对账按 §7.4 规范：content_hash 由落盘文件字节复算
  （SHA-256 小写十六进制，覆盖 briefs.csv 与 prep_pack.md，
  manifest 本身不纳入，generated_at 不入哈希）。
- rel_strength 口径未定版：复核只核其恒 NULL，不计算、不
  补位；评分权重/晋升标准一律不碰。
- REVIEW_VERSION 为模块常量，调用方不可覆盖；reviewer 落字
  含规则版本 + 规则配置哈希（分类/评分 config、brief/window
  版本），参数变更可检出。本批将 verdict/项状态/幂等口径
  升版为 mf-review-1.1（23070d4 的 1.0 为补正前三值口径）。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from market_first import briefs as _briefs
from market_first import classify as _cls
from market_first import gates as _gates
from market_first import ops as _ops
from market_first import pit as _pit
from market_first import quality as _quality
from market_first import timeutil as _tu
from market_first import windows as _win
from market_first.db import ensure_s2_ops_schema
from market_first.sectors import SectorMap, UNKNOWN

REVIEW_VERSION = "mf-review-1.1"
REVIEW_STAGE = "stage2_brief_review"
REVIEW_JOB = "brief_review"

# 六态项状态（§7.3）
MATCH = "MATCH"
EXPLAINED_DIFF = "EXPLAINED_DIFF"
UNEXPLAINED_DIFF = "UNEXPLAINED_DIFF"
NOT_REVIEWABLE = "NOT_REVIEWABLE"
UPSTREAM_BLOCKED = "UPSTREAM_BLOCKED"
INPUT_MISSING = "INPUT_MISSING"
ITEM_STATUSES = (MATCH, EXPLAINED_DIFF, UNEXPLAINED_DIFF,
                 NOT_REVIEWABLE, UPSTREAM_BLOCKED, INPUT_MISSING)

# verdict 五值（§7.3）
VERDICTS = ("clean", "explained", "unexplained", "unreviewable",
            "blocked_upstream")
_QUEUED_VERDICTS = ("unexplained", "unreviewable")

CORE_ITEMS = (
    "candidate_identity", "classification_and_rank",
    "sector_industry_concept", "sector_evidence",
    "rel_strength_null", "trigger_fact", "reason",
    "history_coverage", "risks", "counter_evidence",
    "invalid_if", "quality_triple", "evidence_chain",
    "buy_basis",
)

_S4_REVIEW_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS brief_review_records (
    review_id INTEGER PRIMARY KEY,
    chain_id TEXT NOT NULL,
    candidate_id INTEGER NOT NULL,
    asof_date TEXT NOT NULL,
    view TEXT NOT NULL,
    brief_version TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    items_json TEXT NOT NULL,
    discrepancies_json TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN
        ('clean', 'explained', 'unexplained', 'unreviewable',
         'blocked_upstream')),
    queue_ref INTEGER,
    review_key TEXT,
    rule_config_hash TEXT,
    input_fingerprint TEXT
);

CREATE INDEX IF NOT EXISTS idx_brief_review_chain
    ON brief_review_records(chain_id, asof_date, view);
CREATE INDEX IF NOT EXISTS idx_brief_review_verdict
    ON brief_review_records(verdict, reviewed_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_brief_review_key
    ON brief_review_records(review_key);

CREATE TRIGGER IF NOT EXISTS trg_brief_review_records_no_update
BEFORE UPDATE ON brief_review_records
BEGIN
    SELECT RAISE(ABORT, 'brief_review_records is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_brief_review_records_no_delete
BEFORE DELETE ON brief_review_records
BEGIN
    SELECT RAISE(ABORT, 'brief_review_records is append-only');
END;
"""


def ensure_s4_review_schema(conn) -> None:
    """幂等补齐 S4-2 复核结构（只建新表/索引/触发器）。"""
    conn.executescript(_S4_REVIEW_TABLES_SQL)
    conn.commit()


# ---------------------------------------------------------------------------
# 规范化与指纹（§7.2 幂等键 / §7.4 规范化口径）
# ---------------------------------------------------------------------------

def _canonical_json(obj) -> str:
    """规范化 JSON：键字典序、非 ASCII 逐字、紧凑分隔。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _config_fingerprint() -> str:
    basis = {
        "review_version": REVIEW_VERSION,
        "brief_version": _briefs.BRIEF_VERSION,
        "calc_version": _win.CALC_VERSION,
        "discriminator_config_hash": _cls._config_hash(
            _cls.DISCRIMINATOR_PROPOSAL),
        "score_config_hash": _cls._config_hash(_cls.SCORE_PROPOSAL),
    }
    return _sha256_text(_canonical_json(basis))


def _reviewer(actor: str | None) -> str:
    who = "%s cfg:%s" % (REVIEW_VERSION, _config_fingerprint()[:12])
    if actor:
        who += " actor:%s" % actor
    return who


_BRIEF_CONTENT_FIELDS = (
    "chain_id", "candidate_id", "asof_date", "view",
    "opportunity_type", "rank_in_type", "sector_industry",
    "sector_concept", "sector_evidence_json", "rel_strength",
    "trigger_fact", "reason", "history_coverage", "risks_json",
    "counter_evidence", "invalid_if", "dq_status",
    "coverage_status", "source_nature", "brief_version",
    "classification_json", "score_json", "buy_basis", "status",
    "actor",
)


def _brief_content_hash(brief) -> str:
    """备料行内容哈希：原地篡改（同 id 改值）构成输入变化，
    必须使 input_fingerprint 变化、走新 review_key 复核——
    否则同键跳过会让篡改永远逃过复核。"""
    payload = {k: brief.get(k) for k in _BRIEF_CONTENT_FIELDS}
    return _sha256_text(_canonical_json(payload))


def _parse_json(text):
    try:
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _parse_list(text):
    try:
        data = json.loads(text) if text else []
        return data if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


# ---------------------------------------------------------------------------
# verdict 聚合（§7.3 映射表，优先级自上而下，fail-closed）
# ---------------------------------------------------------------------------

def _aggregate_verdict(statuses) -> str:
    s = set(statuses)
    if UPSTREAM_BLOCKED in s:
        return "blocked_upstream"
    if NOT_REVIEWABLE in s or INPUT_MISSING in s:
        return "unreviewable"
    if UNEXPLAINED_DIFF in s:
        return "unexplained"
    if EXPLAINED_DIFF in s:
        return "explained"
    return "clean"


def _diff_status(ok: bool, explanation: str | None) -> str:
    if ok:
        return MATCH
    return EXPLAINED_DIFF if explanation else UNEXPLAINED_DIFF


# ---------------------------------------------------------------------------
# §7.1 历史映射版本定位（按 provenance 文件 SHA 在归档中定位）
# ---------------------------------------------------------------------------

def _resolve_mapping_version(recorded_prov, current_map: SectorMap):
    """按备料 provenance 记录的映射文件 SHA256 定位版本文件。

    返回 (resolution, resolved_map)：
    - ("ok", SectorMap)：定位到哈希一致的版本文件（可能是
      当前快照，也可能是归档的历史版本——以哈希为准，不以
      「新旧」为准）；
    - ("missing_provenance", None)：provenance 缺失或无文件
      SHA，无版本可绑定；
    - ("version_missing", None)：归档中无哈希一致的文件
      （版本文件缺失或已被篡改），严禁用其他版本替代。
    搜索范围：provenance 记录路径本身、其所在目录与当前
    快照目录下按 §1.5 归档命名（workbook_map*.json）的文件、
    当前快照文件。只读，不改任何文件。
    """
    if not recorded_prov or not recorded_prov.get(
            "mapping_file_sha256"):
        return "missing_provenance", None
    target = recorded_prov["mapping_file_sha256"]
    candidates: list[Path] = []
    rec_path = recorded_prov.get("mapping_file")
    dirs: list[Path] = []
    if rec_path:
        candidates.append(Path(rec_path))
        dirs.append(Path(rec_path).parent)
    dirs.append(Path(current_map.map_path).parent)
    for d in dirs:
        try:
            for f in sorted(d.glob("workbook_map*.json")):
                candidates.append(f)
        except OSError:
            continue
    candidates.append(Path(current_map.map_path))
    seen: set[str] = set()
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if hashlib.sha256(raw).hexdigest() == target:
            if p == Path(current_map.map_path):
                return "ok", current_map
            return "ok", SectorMap(p)
    return "version_missing", None


# ---------------------------------------------------------------------------
# 上游阻断判定（S2/S3 既有 blocking_decision 口径 + 事件质量标记）
# ---------------------------------------------------------------------------

# 事件级阻断标记：STALE/MISSING/CONFLICT 为事件自身的阻断级
# 质量标记；UNVERIFIED 不在此列——它是 M-02 回填对全部存量
# 事件的统一「未判定」注记（其事实已由第 12 项 source_nature
# 三维核对承载），若作阻断处理则全部存量备料恒
# blocked_upstream、复核机制无从运行，与 §7.3 逐项设计矛盾。
_EVENT_BLOCKING_STATUSES = frozenset({"STALE", "MISSING",
                                      "CONFLICT"})


def _blocked_info(conn, symbol, events, has_window_rows: bool) -> dict:
    """该候选所消费输入是否带未解除的阻断级数据质量事件。

    按 §7.3 逐项触发表的**附着口径**判定（阻断级状态集与
    未解除口径同 quality.blocking_decision）：窗口侧 =
    data_quality_events 中未解除、状态属阻断级、且附着于
    本标的的事件（scope='symbol' 对应标的，或 scope='bar'
    经 scope_ref 解析归属本标的）；事件侧 = 所消费事件自身
    的 quality_status 属事件级阻断标记集。scope='metric' /
    'report' 的事件按 blocking_decision 自身口径只阻断对应
    指标/结论、不构成标的级阻断，不逐项阻断。
    全批/不可归属形态（S4-2 阻断边界审计批 2026-11-24 补正，
    与 blocking_decision 对齐）：
    - scope='batch' 是 blocking_decision 的唯一全批阻断
      形态：未解除的 batch 级 STALE/MISSING/CONFLICT 阻断
      全部备料（global_blocked）。batch 级 UNVERIFIED 不
      在此列——它与事件级 UNVERIFIED 同为 M-02 回填对存量
      的统一「未判定」注记（apply_m02_backfill 落字的 batch
      行 detail 自明），若作阻断则全部存量备料恒
      blocked_upstream、机制无从运行；其去留与事件级
      UNVERIFIED 同属 R-S42I-1 待裁定口径，翻转数字见
      evidence/v3-s4-2-boundary/。
    - scope='bar' 且 scope_ref 不可解析（含 NULL）的阻断级
      事件无法归属：blocking_decision 记 unattributed_block
      并 fail-closed 全局阻断（「异常形态不得静默放行」），
      本函数同口径记 global_blocked，不静默豁免。
    细化：scope='symbol' 的 MISSING 事件在该标的**无窗口
    行**时不作阻断——§7.3 对 UPSTREAM_BLOCKED 的定义是
    「输入存在，但带阻断级事件」；无窗口行属输入不存在，
    走各 INPUT_MISSING 路径（备料三维 MISSING/NONE 已如实
    承载该事实）。有窗口行而标的被记 MISSING（数据状态
    矛盾）时仍阻断。
    """
    symbol_blocked = False
    global_blocked = False
    if symbol is not None:
        rows = conn.execute(
            "SELECT scope, scope_ref, status"
            " FROM data_quality_events WHERE resolved_at IS NULL"
        ).fetchall()
        for r in rows:
            if r["status"] not in _quality.BLOCKING_STATUSES:
                continue
            if r["scope"] == "batch":
                if r["status"] != "UNVERIFIED":
                    global_blocked = True
            elif r["scope"] == "symbol" and r["scope_ref"] == symbol:
                if r["status"] == "MISSING" and not has_window_rows:
                    continue
                symbol_blocked = True
            elif r["scope"] == "bar":
                bar_symbol = _quality._bar_ref_symbol(r["scope_ref"])
                if bar_symbol is None:
                    global_blocked = True
                elif bar_symbol == symbol:
                    symbol_blocked = True
    event_blocked = any(
        (e.get("quality_status") in _EVENT_BLOCKING_STATUSES)
        for e in events)
    return {"symbol_blocked": bool(symbol_blocked or global_blocked),
            "global_blocked": bool(global_blocked),
            "event_blocked": bool(event_blocked)}


# ---------------------------------------------------------------------------
# 输入漂移探测（差异解释的依据：必须引用具体版本/事件 id；
# §7.1 后「映射版本变化」不再是合法解释，已移除）
# ---------------------------------------------------------------------------

def _input_drift(brief, cand_events, window_rows):
    cj = _parse_json(brief.get("classification_json"))
    refs = cj.get("input_refs") or {}
    drift = {"events_changed": False, "new_event_ids": [],
             "recorded_event_ids": refs.get("event_ids"),
             "windows_changed": []}
    recorded_events = refs.get("event_ids")
    current_events = [e["id"] for e in cand_events]
    if recorded_events is not None and recorded_events != current_events:
        drift["events_changed"] = True
        drift["new_event_ids"] = [i for i in current_events
                                  if i not in recorded_events]
    current_by_window = {r["window"]: r for r in window_rows}
    for ref in refs.get("window_rows") or []:
        cur = current_by_window.get(ref.get("window"))
        if cur is None:
            drift["windows_changed"].append(
                {"window": ref.get("window"), "change": "row_missing",
                 "recorded_bars_data_version":
                     ref.get("bars_data_version")})
        elif cur.get("bars_data_version") != ref.get(
                "bars_data_version"):
            drift["windows_changed"].append(
                {"window": ref.get("window"), "change": "version",
                 "recorded_bars_data_version":
                     ref.get("bars_data_version"),
                 "current_bars_data_version":
                     cur.get("bars_data_version")})
    return drift


def _drift_explanation(drift, kinds) -> str | None:
    """按差异种类拼解释（引用具体版本/事件 id，无依据不拼）。"""
    bits = []
    if "events" in kinds and drift["events_changed"]:
        bits.append("输入事件集变化：备料记录 event_ids=%s，当前"
                    "新增事件 id=%s" % (drift["recorded_event_ids"],
                                        drift["new_event_ids"]))
    if "windows" in kinds and drift["windows_changed"]:
        desc = ["%s(%s: %s -> %s)" % (
            w["window"], w["change"],
            w.get("recorded_bars_data_version"),
            w.get("current_bars_data_version"))
            for w in drift["windows_changed"]]
        bits.append("窗口输入版本变化：" + "、".join(desc))
    return "；".join(bits) if bits else None


# ---------------------------------------------------------------------------
# 同类排序重算（与 briefs 落字同一确定性口径）
# ---------------------------------------------------------------------------

def _expected_ranks(brief_rows, ctx_by_brief):
    scored: dict[str, list] = {}
    for b in brief_rows:
        if b.get("status") != "ready":
            continue
        fresh = ctx_by_brief[b["id"]]["classification"]
        if fresh["status"] != "classified":
            continue
        score = _cls.score_candidate(fresh["features"],
                                     fresh["opportunity_type"])
        scored.setdefault(fresh["opportunity_type"], []).append(
            (b["candidate_id"], score["score"] if score else None))
    ranks = {}
    for _otype, items in scored.items():
        items.sort(key=lambda x: (x[1] is None, -(x[1] or 0.0), x[0]))
        for rank, (cid, _s) in enumerate(items, start=1):
            ranks[cid] = rank
    return ranks


# ---------------------------------------------------------------------------
# 逐项复核（设计 §2.2 的 14 项 + §7.3 逐项触发表）
# ---------------------------------------------------------------------------

def _review_one(conn, brief, ctx, expected_rank, pack_item,
                rerun_diff_fields):
    cand = ctx["candidate"]
    events = ctx["events"]
    latest = events[-1] if events else None
    window_rows = ctx["window_rows"]
    rows_by_window = {r["window"]: r for r in window_rows}
    fresh = ctx["classification"]
    features = fresh["features"]
    cj = ctx["classification_json"]
    refs = ctx["refs"]
    drift = ctx["drift"]
    blocked = ctx["blocked"]
    sector = ctx["sector"]
    map_resolution = ctx["map_resolution"]
    config_state = ctx["config_state"]
    items: list[dict] = []

    def add(name, status, expected, actual, explanation=None):
        items.append({"item": name, "status": status,
                      "expected": expected, "actual": actual,
                      "explanation": explanation})

    win_expl = _drift_explanation(drift, ("windows", "events"))
    ev_expl = _drift_explanation(drift, ("events",))

    # 1 代码名称市场（§7.3：候选行不存在/关键字段为空 -> 缺失）
    if cand is None:
        add("candidate_identity", INPUT_MISSING,
            "candidates 行存在", None)
    elif not cand.get("symbol") or not cand.get("name") \
            or not cand.get("market"):
        add("candidate_identity", INPUT_MISSING,
            "symbol/name/market 非空",
            {"symbol": cand.get("symbol"), "name": cand.get("name"),
             "market": cand.get("market")})
    else:
        ok = brief["chain_id"] == "MF-%d" % brief["candidate_id"]
        add("candidate_identity",
            MATCH if ok else UNEXPLAINED_DIFF,
            "MF-%d" % brief["candidate_id"], brief["chain_id"])

    # 2 机会类型与同类排序（config 历史版本无留痕 -> 不可复核；
    # 窗口行带阻断级事件 -> 上游阻断；应生成的窗口行不存在
    # -> 输入缺失）
    ref_windows = refs.get("window_rows") or []
    if config_state != "ok":
        add("classification_and_rank", NOT_REVIEWABLE,
            {"config_hash": _cls._config_hash(
                _cls.DISCRIMINATOR_PROPOSAL)},
            {"config_hash": cj.get("config_hash"),
             "config_state": config_state})
    elif blocked["symbol_blocked"]:
        add("classification_and_rank", UPSTREAM_BLOCKED,
            "窗口输入无阻断级质量事件", blocked)
    elif ref_windows and not window_rows:
        add("classification_and_rank", INPUT_MISSING,
            "input_refs 记录的窗口行存在", "window_stats 无行")
    else:
        type_ok = brief.get("opportunity_type") == fresh[
            "opportunity_type"]
        rank_ok = brief.get("rank_in_type") == expected_rank
        add("classification_and_rank",
            _diff_status(type_ok and rank_ok, win_expl),
            {"opportunity_type": fresh["opportunity_type"],
             "rank_in_type": expected_rank},
            {"opportunity_type": brief.get("opportunity_type"),
             "rank_in_type": brief.get("rank_in_type")},
            None if (type_ok and rank_ok) else win_expl)

    # 3 行业/概念（§7.1 版本绑定：只用 provenance 记录的映射
    # 版本；provenance 缺失 -> 输入缺失；版本文件缺失/哈希
    # 不一致 -> 不可复核；同版本下差异无合法解释）
    if map_resolution == "missing_provenance":
        add("sector_industry_concept", INPUT_MISSING,
            "provenance 含映射版本记录", None)
    elif map_resolution == "version_missing":
        add("sector_industry_concept", NOT_REVIEWABLE,
            "provenance 映射版本文件可按 SHA 定位",
            "版本文件缺失或哈希不一致")
    else:
        ok = (brief.get("sector_industry")
              == sector["sector_industry"]
              and brief.get("sector_concept")
              == sector["sector_concept"])
        add("sector_industry_concept",
            MATCH if ok else UNEXPLAINED_DIFF,
            {"industry": sector["sector_industry"],
             "concept": sector["sector_concept"]},
            {"industry": brief.get("sector_industry"),
             "concept": brief.get("sector_concept")})

    # 4 强势板块及证据（evidence 缺失/不可解析 -> 输入缺失；
    # 映射版本同第 3 项）
    sev_raw = brief.get("sector_evidence_json")
    sev = _parse_json(sev_raw)
    sev_parseable = bool(sev_raw) and isinstance(
        _safe_loads(sev_raw), dict)
    if not sev_parseable:
        add("sector_evidence", INPUT_MISSING,
            "sector_evidence_json 可解析", sev_raw)
    elif map_resolution == "missing_provenance":
        add("sector_evidence", INPUT_MISSING,
            "provenance 含映射版本记录", None)
    elif map_resolution == "version_missing":
        add("sector_evidence", NOT_REVIEWABLE,
            "provenance 映射版本文件可按 SHA 定位",
            "版本文件缺失或哈希不一致")
    else:
        ev_ok = sev.get("matched") == sector["matched"]
        if sector["matched"]:
            ev_ok = ev_ok and sev.get("raw_entry") == sector[
                "evidence"].get("raw_entry")
        add("sector_evidence",
            MATCH if ev_ok else UNEXPLAINED_DIFF,
            {"matched": sector["matched"]},
            {"matched": sev.get("matched")})

    # 5 相对板块表现：恒 NULL + classification 记录未算原因
    note = cj.get("rel_strength_note")
    if brief.get("rel_strength") is not None:
        add("rel_strength_null", UNEXPLAINED_DIFF,
            "NULL (benchmark unavailable)", brief.get("rel_strength"))
    elif not note:
        add("rel_strength_null", INPUT_MISSING,
            "classification_json 含 rel_strength 基准缺失说明",
            note)
    else:
        add("rel_strength_null", MATCH,
            "NULL (benchmark unavailable)", None)

    # 6 触发事实：与当前最新事件原文一致（新事件到达造成的
    # 差异以新事件 id 为解释依据）；refs 事件不存在或触发
    # 条件为空 -> 输入缺失；所引用事件带阻断级标记 -> 阻断
    if ctx["refs_events_missing"]:
        add("trigger_fact", INPUT_MISSING,
            "input_refs 事件 id 在库中存在",
            {"missing_event_ids": ctx["refs_events_missing"]})
    elif latest is not None and not latest.get("trigger_condition"):
        add("trigger_fact", INPUT_MISSING,
            "最新事件 trigger_condition 非空", None)
    elif blocked["event_blocked"]:
        add("trigger_fact", UPSTREAM_BLOCKED,
            "所引用事件无阻断级质量标记", blocked)
    else:
        expected_tf = _briefs._trigger_fact(latest)
        ok = brief.get("trigger_fact") == expected_tf
        add("trigger_fact", _diff_status(ok, ev_expl),
            expected_tf, brief.get("trigger_fact"),
            None if ok else ev_expl)

    # 7 入池理由：与重跑分类逐项口径一致（同源重算比对）；
    # 分类评估 conditions 留痕缺失/config 不可绑定 ->
    # 不可复核；reason 为空 -> 输入缺失
    if not brief.get("reason"):
        add("reason", INPUT_MISSING, "reason 非空", brief.get("reason"))
    elif not cj.get("evaluations"):
        add("reason", NOT_REVIEWABLE,
            "classification_json 含 evaluations 留痕", None)
    elif config_state != "ok":
        add("reason", NOT_REVIEWABLE,
            {"config_hash": _cls._config_hash(
                _cls.DISCRIMINATOR_PROPOSAL)},
            {"config_hash": cj.get("config_hash"),
             "config_state": config_state})
    elif blocked["symbol_blocked"]:
        add("reason", UPSTREAM_BLOCKED,
            "窗口输入无阻断级质量事件", blocked)
    else:
        expected_reason = _briefs._reason(fresh, latest)
        ok = brief.get("reason") == expected_reason
        add("reason", _diff_status(ok, win_expl), expected_reason,
            brief.get("reason"), None if ok else win_expl)

    # 8 历史覆盖：窗口版本绑定——记录版本被覆盖且无历史
    # 留痕 -> 不可复核；窗口行不存在 -> 输入缺失；版本
    # 留痕不全 -> 不可复核
    ref_incomplete = any(
        not r.get("bars_data_version") or not r.get("calc_version")
        for r in ref_windows)
    version_changes = [w for w in drift["windows_changed"]
                       if w["change"] == "version"]
    row_missing = [w for w in drift["windows_changed"]
                   if w["change"] == "row_missing"]
    if ref_windows and ref_incomplete:
        add("history_coverage", NOT_REVIEWABLE,
            "input_refs 窗口行含 bars_data_version/calc_version"
            " 留痕", ref_windows)
    elif row_missing:
        add("history_coverage", INPUT_MISSING,
            "input_refs 记录的窗口行存在",
            {"missing_windows": [w["window"] for w in row_missing]})
    elif blocked["symbol_blocked"]:
        add("history_coverage", UPSTREAM_BLOCKED,
            "窗口输入无阻断级质量事件", blocked)
    elif version_changes:
        add("history_coverage", NOT_REVIEWABLE,
            "记录的 bars_data_version 仍可复核（未被覆盖）",
            {"covered": version_changes})
    else:
        cov_exp = _briefs._history_coverage(window_rows)
        ok = brief.get("history_coverage") == cov_exp
        add("history_coverage",
            MATCH if ok else UNEXPLAINED_DIFF, cov_exp,
            brief.get("history_coverage"))

    # 9 主要风险：与事实规则集重算逐条一致；risks_json
    # 缺失/不可解析/为空 -> 输入缺失；板块谓词依赖绑定
    # 版本（映射不可绑定时该项不可复核，连带 §7.1）
    risks_raw = brief.get("risks_json")
    risks_list = _safe_loads(risks_raw)
    if not isinstance(risks_list, list):
        add("risks", INPUT_MISSING,
            "risks_json 为可解析列表", risks_raw)
    elif map_resolution != "ok":
        add("risks", NOT_REVIEWABLE,
            "板块谓词可按绑定映射版本重算",
            {"map_resolution": map_resolution})
    elif blocked["symbol_blocked"]:
        add("risks", UPSTREAM_BLOCKED,
            "风险所据窗口/质量无阻断级事件", blocked)
    else:
        exp_risks = _briefs._risks(
            features, sector, brief.get("source_nature"),
            window_rows, cand.get("name") if cand else None)
        if exp_risks and not risks_list:
            add("risks", INPUT_MISSING,
                {"expected_count": len(exp_risks)},
                {"recorded_count": 0})
        else:
            ok = risks_list == exp_risks
            add("risks", _diff_status(ok, win_expl), exp_risks,
                risks_list, None if ok else win_expl)

    # 10 反证：事实谓词独立重演，逐条与生成口径一致；
    # 应有而缺 -> 输入缺失；板块谓词同第 9 项连带绑定
    if map_resolution != "ok":
        add("counter_evidence", NOT_REVIEWABLE,
            "板块谓词可按绑定映射版本重算",
            {"map_resolution": map_resolution})
    else:
        exp_counter = _briefs._counter_evidence(
            features, sector, brief.get("source_nature"),
            cand.get("name") if cand else None)
        recorded_counter = [s for s in (
            brief.get("counter_evidence") or "").split("；") if s]
        if exp_counter and not recorded_counter:
            add("counter_evidence", INPUT_MISSING,
                {"expected_count": len(exp_counter)},
                {"recorded_count": 0})
        elif not exp_counter and not recorded_counter:
            ok = brief.get("status") == "pending_evidence"
            add("counter_evidence",
                MATCH if ok else UNEXPLAINED_DIFF,
                "无反证可派生时备料须 pending_evidence",
                {"status": brief.get("status")})
        else:
            ok = recorded_counter == exp_counter
            add("counter_evidence", _diff_status(ok, win_expl),
                exp_counter, recorded_counter,
                None if ok else win_expl)

    # 11 失效条件：分类模板 + 实际数值（同源重算比对）；
    # 为空 -> 输入缺失；模板版本（brief_version）或判别
    # config 不可绑定 -> 不可复核（依赖分类重算的项连带）
    if not brief.get("invalid_if"):
        add("invalid_if", INPUT_MISSING, "invalid_if 非空",
            brief.get("invalid_if"))
    elif brief.get("brief_version") != _briefs.BRIEF_VERSION:
        add("invalid_if", NOT_REVIEWABLE,
            {"brief_version": _briefs.BRIEF_VERSION},
            {"brief_version": brief.get("brief_version")})
    elif config_state != "ok":
        add("invalid_if", NOT_REVIEWABLE,
            {"config_hash": _cls._config_hash(
                _cls.DISCRIMINATOR_PROPOSAL)},
            {"config_hash": cj.get("config_hash"),
             "config_state": config_state})
    elif blocked["symbol_blocked"]:
        add("invalid_if", UPSTREAM_BLOCKED,
            "窗口输入无阻断级质量事件", blocked)
    else:
        inv_exp = _briefs._invalid_if(fresh, features, rows_by_window)
        ok = brief.get("invalid_if") == inv_exp
        add("invalid_if", _diff_status(ok, win_expl), inv_exp,
            brief.get("invalid_if"), None if ok else win_expl)

    # 12 三维质量：窗口行 + 事件来源重算汇总；质量字段
    # 为空 -> 输入缺失；窗口/事件带阻断级事件 -> 上游阻断
    if not brief.get("dq_status") or not brief.get(
            "coverage_status") or not brief.get("source_nature"):
        add("quality_triple", INPUT_MISSING,
            "备料三维质量字段非空",
            {"dq": brief.get("dq_status"),
             "coverage": brief.get("coverage_status"),
             "nature": brief.get("source_nature")})
    elif any(r.get("dq_status") is None for r in window_rows):
        add("quality_triple", INPUT_MISSING,
            "窗口行质量字段非空", "window row dq_status 为空")
    elif blocked["symbol_blocked"] or blocked["event_blocked"]:
        add("quality_triple", UPSTREAM_BLOCKED,
            "窗口/事件无未解除的阻断级事件", blocked)
    else:
        dq_exp, cov_exp, nature_exp = _briefs._quality_rollup(
            window_rows, events)
        triple_ok = (brief.get("dq_status"), brief.get(
            "coverage_status"), brief.get("source_nature")) == (
                dq_exp, cov_exp, nature_exp)
        try:
            _quality.validate_status_combo(
                brief.get("dq_status"), brief.get("coverage_status"),
                brief.get("source_nature"))
            combo_ok = True
        except ValueError:
            combo_ok = False
        ok = triple_ok and combo_ok
        add("quality_triple", _diff_status(ok, win_expl),
            {"dq": dq_exp, "coverage": cov_exp, "nature": nature_exp},
            {"dq": brief.get("dq_status"),
             "coverage": brief.get("coverage_status"),
             "nature": brief.get("source_nature")},
            None if ok else win_expl)

    # 13 证据链：input_refs 齐全可反查；refs/引用 id 缺失
    # -> 输入缺失；任一引用版本留痕缺失（映射版本文件、
    # 窗口版本被覆盖、版本字段不全）-> 不可复核
    prov_ref = (refs.get("sector_mapping_provenance") or {}).get(
        "mapping_file_sha256")
    prov_ev = (sev.get("provenance") or {}).get(
        "mapping_file_sha256")
    if not refs:
        add("evidence_chain", INPUT_MISSING,
            "classification_json 含 input_refs", None)
    elif ctx["refs_events_missing"]:
        add("evidence_chain", INPUT_MISSING,
            "input_refs 事件 id 在库中存在",
            {"missing_event_ids": ctx["refs_events_missing"]})
    elif not (refs.get("event_ids") or []) and events:
        add("evidence_chain", INPUT_MISSING,
            "input_refs.event_ids 与事件集一致",
            {"recorded": [], "current": len(events)})
    elif row_missing:
        add("evidence_chain", INPUT_MISSING,
            "input_refs 引用的窗口行存在",
            {"missing_windows": [w["window"] for w in row_missing]})
    elif ref_windows and ref_incomplete:
        add("evidence_chain", NOT_REVIEWABLE,
            "窗口版本留痕齐全（bars_data_version/calc_version）",
            ref_windows)
    elif map_resolution == "missing_provenance":
        add("evidence_chain", INPUT_MISSING,
            "provenance 含映射版本记录", None)
    elif map_resolution == "version_missing":
        add("evidence_chain", NOT_REVIEWABLE,
            "provenance 映射版本文件可按 SHA 定位",
            "版本文件缺失或哈希不一致")
    elif version_changes:
        add("evidence_chain", NOT_REVIEWABLE,
            "引用的窗口版本仍有留痕（未被覆盖）",
            {"covered": version_changes})
    else:
        ok = bool(prov_ref) and prov_ref == prov_ev
        add("evidence_chain",
            MATCH if ok else UNEXPLAINED_DIFF,
            {"provenance_consistent": True},
            {"provenance_consistent": bool(prov_ref)
             and prov_ref == prov_ev})

    # 14 buy_basis：恒 0（DB CHECK 之外的复核层再核）；
    # NULL -> 输入缺失；≠0 -> 无解释差异（§7.3 注）
    if brief.get("buy_basis") is None:
        add("buy_basis", INPUT_MISSING, 0, None)
    elif brief.get("buy_basis") != 0:
        add("buy_basis", UNEXPLAINED_DIFF, 0, brief.get("buy_basis"))
    else:
        add("buy_basis", MATCH, 0, brief.get("buy_basis"))

    # 附加项（设计 §2.6/§2.7）：备料包对账 / 确定性复跑
    if pack_item is not None:
        add("pack_reconciliation", pack_item["status"],
            pack_item["expected"], pack_item["actual"],
            pack_item.get("explanation"))
    if rerun_diff_fields is not None:
        ok = not rerun_diff_fields
        add("determinism_rerun",
            _diff_status(ok, win_expl), "逐字段一致",
            ("一致" if ok else
             "差异字段：%s" % ",".join(rerun_diff_fields)),
            None if ok else win_expl)

    # 完整性兜底（§7.3）：未产出状态的核心项按 INPUT_MISSING
    present = {i["item"] for i in items}
    for name in CORE_ITEMS:
        if name not in present:
            add(name, INPUT_MISSING, "复核程序产出该项状态",
                "未产出（fail-closed 补记）")
    return items


def _safe_loads(text):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 备料包对账（设计 §2.6 + §7.4：哈希由落盘字节复算）
# ---------------------------------------------------------------------------

def _pack_fingerprint(pack_dir):
    """备料包输入标识（进 input_fingerprint）：manifest 文件
    字节哈希 + 包内被哈希文件的落盘字节哈希。包内容任一
    变化（manifest 篡改、文件篡改）都会改变指纹、触发以
    新 review_key 重跑对账。"""
    pdir = Path(pack_dir)
    manifest_path = pdir / "manifest.json"
    if not manifest_path.exists():
        return {"manifest_sha256": None, "files": {}}
    fp = {"manifest_sha256": hashlib.sha256(
        manifest_path.read_bytes()).hexdigest(), "files": {}}
    manifest = _safe_loads(manifest_path.read_text(encoding="utf-8"))
    for name in (manifest or {}).get("content_hash") or {}:
        f = pdir / name
        fp["files"][name] = hashlib.sha256(
            f.read_bytes()).hexdigest() if f.exists() else None
    return fp


# §7.4 覆盖范围：content_hash 必须恰好包含这两文件（不多不少）。
_PACK_REQUIRED_FILES = ("briefs.csv", "prep_pack.md")
_PACK_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _pack_check(conn, pack_dir, asof, view):
    pdir = Path(pack_dir)
    manifest_path = pdir / "manifest.json"
    if not manifest_path.exists():
        return {"status": INPUT_MISSING,
                "expected": "manifest.json 存在", "actual": "缺失",
                "explanation": None}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    brief_rows = _briefs.get_briefs(conn, asof_date=asof, view=view)
    counts = {"total": len(brief_rows), "ready": 0, "unclassified": 0,
              "pending_evidence": 0, "sector_unknown": 0,
              "by_type": {"breakout": 0, "low_base": 0}}
    for b in brief_rows:
        counts[b["status"]] = counts.get(b["status"], 0) + 1
        if b["status"] == "ready" and b.get("opportunity_type"):
            counts["by_type"][b["opportunity_type"]] += 1
        if b.get("sector_industry") == UNKNOWN:
            counts["sector_unknown"] += 1
    if manifest.get("counts") != counts:
        problems.append("counts 不一致")
    if manifest.get("buy_basis") is not False:
        problems.append("manifest buy_basis 非 false")
    if manifest.get("validation_conclusion") != "NOT_EVALUATED":
        problems.append("validation_conclusion 非 NOT_EVALUATED")
    # §7.4 覆盖范围强制（审计 P0 定点补正）：content_hash 必须
    # 恰好包含 briefs.csv 与 prep_pack.md 两必需文件。旧实现只
    # 遍历 manifest 中实际存在的键逐个验哈希，从不检查必需集
    # 是否齐全——删除任一必需文件的哈希项即可绕过完整性校验。
    # 现先验键集合恰等、再验哈希格式（§7.4：64 字符小写十六
    # 进制）、最后验落盘字节复算；哈希项缺失 / 额外未授权
    # 文件 / 格式非法 / 文件缺失均记 problem，与 counts 篡改
    # 同口径落 UNEXPLAINED_DIFF（见函数尾聚合）。
    ch = manifest.get("content_hash")
    if not isinstance(ch, dict):
        problems.append("content_hash 缺失或非对象")
    else:
        required = set(_PACK_REQUIRED_FILES)
        listed = set(ch)
        for name in sorted(required - listed):
            problems.append("content_hash 缺失必需文件：%s" % name)
        for name in sorted(listed - required):
            problems.append("content_hash 含未授权文件：%s" % name)
        for name in sorted(listed & required):
            h = ch[name]
            if not isinstance(h, str) or not _PACK_HASH_RE.match(h):
                problems.append("content_hash 格式非法：%s" % name)
                continue
            f = pdir / name
            if not f.exists():
                problems.append("备料包文件缺失：%s" % name)
            elif hashlib.sha256(f.read_bytes()).hexdigest() != h:
                problems.append("content_hash 不符：%s" % name)
    return {"status": MATCH if not problems else UNEXPLAINED_DIFF,
            "expected": {"counts": counts, "buy_basis": False,
                         "validation_conclusion": "NOT_EVALUATED",
                         "content_hash": "恰含 briefs.csv/prep_pack.md"
                         " 两文件且与落盘文件字节复算一致"},
            "actual": problems or "全部一致", "explanation": None}


# ---------------------------------------------------------------------------
# 复核主入口（全量写死 §7.5；事务原子性 + 幂等 §7.2）
# ---------------------------------------------------------------------------

def _queue_reason(verdict: str, items: list[dict]) -> str:
    unexp = [i["item"] for i in items
             if i["status"] == UNEXPLAINED_DIFF]
    unrev = ["%s(%s)" % (i["item"], i["status"]) for i in items
             if i["status"] in (NOT_REVIEWABLE, INPUT_MISSING)]
    parts = []
    if unexp:
        parts.append("unexplained_items=%s" % ",".join(unexp))
    if unrev:
        parts.append("unreviewable_items=%s" % ",".join(unrev))
    return "brief review %s: %s" % (verdict, "; ".join(parts))


def _write_review_record(conn, brief, items, verdict, review_key,
                         rule_config_hash, input_fingerprint,
                         reviewer) -> tuple[int, int | None]:
    """复核记录 + （需要时）队列项同事务落字（§7.2）。

    SAVEPOINT 包裹两处写入：队列写入不走 gates.enqueue
    （其内部自带 commit、无法参与本事务），以同口径 SQL
    直写；任一写入失败整体回滚，不留无队列背书的复核
    记录、不留无复核记录的队列项。
    """
    discrepancies = [
        {"item": i["item"], "status": i["status"],
         "description": "expected=%r actual=%r"
                        % (i["expected"], i["actual"]),
         "explanation": i.get("explanation")}
        for i in items if i["status"] != MATCH]
    next_id = conn.execute(
        "SELECT COALESCE(MAX(review_id), 0) + 1"
        " FROM brief_review_records").fetchone()[0]
    queue_ref = None
    conn.execute("SAVEPOINT mf_review_write")
    try:
        if verdict in _QUEUED_VERDICTS:
            cur = conn.execute(
                "INSERT INTO queue_items (queue_type, stage,"
                " ref_table, ref_id, reason, status, created_at)"
                " VALUES ('pending_evidence', ?,"
                " 'brief_review_records', ?, ?, 'open', ?)",
                (REVIEW_STAGE, next_id,
                 _queue_reason(verdict, items), _tu.now_iso()))
            queue_ref = cur.lastrowid
        conn.execute(
            "INSERT INTO brief_review_records (review_id, chain_id,"
            " candidate_id, asof_date, view, brief_version,"
            " reviewed_at, reviewer, items_json,"
            " discrepancies_json, verdict, queue_ref, review_key,"
            " rule_config_hash, input_fingerprint) VALUES"
            " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (next_id, brief["chain_id"], brief["candidate_id"],
             brief["asof_date"], brief["view"],
             brief["brief_version"], _tu.now_iso(), reviewer,
             json.dumps(items, ensure_ascii=False),
             json.dumps(discrepancies, ensure_ascii=False),
             verdict, queue_ref, review_key, rule_config_hash,
             input_fingerprint))
        conn.execute("RELEASE mf_review_write")
    except Exception:
        conn.execute("ROLLBACK TO mf_review_write")
        conn.execute("RELEASE mf_review_write")
        raise
    conn.commit()
    return next_id, queue_ref


def review_briefs(conn, asof_date: str, view: str = "HRV",
                  actor: str | None = None,
                  sector_map: SectorMap | None = None,
                  pack_dir: str | Path | None = None,
                  rerun_check: bool = False) -> dict:
    """对一版备料（asof/view）全量复核并落复核记录。

    全量写死（§7.5）：覆盖当次备料全部行，无抽样参数、无
    自动切换。幂等（§7.2）：同 review_key 已有已提交记录
    的备料跳过（summary.skipped 计数、既有 verdict 单列），
    输入任一成分变化则以新键落新行。返回摘要：计数、五值
    verdict 分布、UNKNOWN 率监测（§2.8）。复核只写
    brief_review_records 与（unexplained/unreviewable 时）
    queue_items，不改备料行。
    """
    if view not in _pit.VIEWS:
        raise ValueError("invalid view: %r (allowed: HRV/PIT)"
                         % (view,))
    asof = str(asof_date)[:10]
    today = _tu.now_dt().date().isoformat()
    if asof > today:
        raise ValueError("asof %s is in the future (server date %s)"
                         % (asof, today))
    ensure_s2_ops_schema(conn)
    _briefs.ensure_s4_schema(conn)
    ensure_s4_review_schema(conn)
    smap = sector_map if sector_map is not None else SectorMap()
    rule_config_hash = _config_fingerprint()
    current_cfg_hash = _cls._config_hash(_cls.DISCRIMINATOR_PROPOSAL)

    brief_rows = _briefs.get_briefs(conn, asof_date=asof, view=view)
    run_id = _ops.start_run(conn, REVIEW_STAGE, REVIEW_JOB,
                            input_count=len(brief_rows))

    rerun_diffs: dict[int, list] = {}
    if rerun_check and brief_rows:
        before = {b["id"]: dict(b) for b in brief_rows}
        _briefs.generate_briefs(conn, asof, view=view,
                                sector_map=smap)
        after_rows = _briefs.get_briefs(conn, asof_date=asof,
                                        view=view)
        for b in after_rows:
            old = before.get(b["id"])
            if old is None:
                rerun_diffs[b["id"]] = ["<new row>"]
                continue
            diff = [k for k in b if b.get(k) != old.get(k)]
            if diff:
                rerun_diffs[b["id"]] = diff
        brief_rows = after_rows

    pack_item = _pack_check(conn, pack_dir, asof, view) \
        if pack_dir is not None else None
    pack_fp = _pack_fingerprint(pack_dir) \
        if pack_dir is not None else None

    # 上下文预取（每备料一份：候选/事件/窗口/分类/板块绑定/
    # 阻断/漂移/refs 完整性）
    ctx_by_brief: dict[int, dict] = {}
    for b in brief_rows:
        cid = b["candidate_id"]
        cand_row = conn.execute(
            "SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        cand = dict(cand_row) if cand_row is not None else None
        events = [dict(r) for r in conn.execute(
            "SELECT * FROM discovery_events WHERE candidate_id=?"
            " ORDER BY id ASC", (cid,))]
        cal_market = _briefs._calendar_market(
            cand.get("market") if cand else None,
            cand.get("symbol") if cand else None)
        window_rows = []
        if cal_market and cand:
            window_rows = _win.get_window_stats(
                conn, symbol=cand["symbol"], market=cal_market,
                asof_date=asof, view=view)
        classification = _cls.classify_candidate(window_rows, asof)
        cj = _parse_json(b.get("classification_json"))
        refs = cj.get("input_refs") or {}
        recorded_prov = refs.get("sector_mapping_provenance")
        map_resolution, resolved_map = _resolve_mapping_version(
            recorded_prov, smap)
        sector = None
        if map_resolution == "ok" and cand:
            sector = resolved_map.lookup(cand["symbol"])
        elif map_resolution == "ok":
            sector = {"sector_industry": UNKNOWN,
                      "sector_concept": UNKNOWN, "matched": False,
                      "evidence": {"matched": False}}
        recorded_hash = cj.get("config_hash")
        if not recorded_hash:
            config_state = "missing"
        elif recorded_hash != current_cfg_hash:
            config_state = "mismatch"
        else:
            config_state = "ok"
        refs_events_missing = []
        for eid in refs.get("event_ids") or []:
            row = conn.execute(
                "SELECT candidate_id FROM discovery_events"
                " WHERE id=?", (eid,)).fetchone()
            if row is None or row["candidate_id"] != cid:
                refs_events_missing.append(eid)
        symbol = cand.get("symbol") if cand else None
        ctx_by_brief[b["id"]] = {
            "candidate": cand, "events": events,
            "window_rows": window_rows,
            "classification": classification,
            "classification_json": cj, "refs": refs,
            "drift": _input_drift(b, events, window_rows),
            "blocked": _blocked_info(conn, symbol, events,
                                     bool(window_rows)),
            "map_resolution": map_resolution, "sector": sector,
            "config_state": config_state,
            "refs_events_missing": refs_events_missing,
        }
    ranks = _expected_ranks(brief_rows, ctx_by_brief)

    reviewer = _reviewer(actor)
    summary = {"asof_date": asof, "view": view,
               "review_version": REVIEW_VERSION,
               "briefs": len(brief_rows), "clean": 0, "explained": 0,
               "unexplained": 0, "unreviewable": 0,
               "blocked_upstream": 0, "skipped": 0,
               "skipped_verdicts": {}, "review_ids": [],
               "queued_review_ids": [],
               "monitoring": {"sector_unknown": 0,
                              "sector_hit_rate": None,
                              "rel_strength_null": 0}}
    for b in brief_rows:
        ctx = ctx_by_brief[b["id"]]
        fp_obj = {
            "brief_id": b["id"],
            "brief_sha256": _brief_content_hash(b),
            "event_ids": sorted(e["id"] for e in ctx["events"]),
            "window_rows": sorted(
                ({"window": r["window"],
                  "bars_data_version": r.get("bars_data_version"),
                  "calc_version": r.get("calc_version")}
                 for r in ctx["window_rows"]),
                key=lambda r: r["window"]),
            "mapping": {
                "recorded_sha": (ctx["refs"].get(
                    "sector_mapping_provenance") or {}).get(
                        "mapping_file_sha256"),
                "resolution": ctx["map_resolution"]},
            "pack": pack_fp,
            "upstream": {
                "symbol_blocked": ctx["blocked"]["symbol_blocked"],
                "event_blocked": ctx["blocked"]["event_blocked"]},
        }
        input_fingerprint = _sha256_text(_canonical_json(fp_obj))
        review_key = _canonical_json({
            "chain_id": b["chain_id"], "asof_date": asof,
            "view": view, "brief_version": b["brief_version"],
            "reviewer_rule_version": REVIEW_VERSION,
            "rule_config_hash": rule_config_hash,
            "input_fingerprint": input_fingerprint})
        existing = conn.execute(
            "SELECT review_id, verdict FROM brief_review_records"
            " WHERE review_key=?", (review_key,)).fetchone()
        if b.get("sector_industry") == UNKNOWN:
            summary["monitoring"]["sector_unknown"] += 1
        if b.get("rel_strength") is None:
            summary["monitoring"]["rel_strength_null"] += 1
        if existing is not None:
            summary["skipped"] += 1
            sv = summary["skipped_verdicts"]
            sv[existing["verdict"]] = sv.get(existing["verdict"], 0) + 1
            continue
        items = _review_one(
            conn, b, ctx, ranks.get(b["candidate_id"]), pack_item,
            rerun_diffs.get(b["id"], []) if rerun_check else None)
        verdict = _aggregate_verdict(
            [i["status"] for i in items])
        review_id, queue_ref = _write_review_record(
            conn, b, items, verdict, review_key, rule_config_hash,
            input_fingerprint, reviewer)
        summary[verdict] += 1
        summary["review_ids"].append(review_id)
        if queue_ref is not None:
            summary["queued_review_ids"].append(review_id)
    total = summary["briefs"]
    if total:
        summary["monitoring"]["sector_hit_rate"] = (
            total - summary["monitoring"]["sector_unknown"]) / total
    _ops.finish_run(
        conn, run_id, processed=total,
        passed=summary["clean"] + summary["explained"],
        rejected=(summary["unexplained"] + summary["unreviewable"]
                  + summary["blocked_upstream"]),
        backlog=sum(_gates.open_queue_counts(conn).values()))
    return summary


def get_reviews(conn, asof_date: str | None = None,
                view: str | None = None,
                trusted_only: bool = True) -> list[dict]:
    """读复核记录。trusted_only=True（默认）只返回 reviewer 以
    本模块版本常量开头的记录——直写 SQL 伪造的异版本记录
    不可见（与 get_briefs 同纪律）。"""
    sql = "SELECT * FROM brief_review_records WHERE 1=1"
    params: list = []
    if trusted_only:
        sql += " AND reviewer LIKE ?"
        params.append(REVIEW_VERSION + "%")
    if asof_date is not None:
        sql += " AND asof_date = ?"
        params.append(str(asof_date)[:10])
    if view is not None:
        sql += " AND view = ?"
        params.append(view)
    sql += " ORDER BY review_id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
