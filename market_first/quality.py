"""数据质量横切层（V3.0 第二阶段 S2-2 / DQ-2）。

设计冻结依据：v3-stage1 04（八状态映射、门禁落法、NULL 纪律）。
职责：
- 八状态判定引擎 :func:`classify_quality`（纯函数，输入事实
  dict，输出唯一状态；优先级 CONFLICT > MISSING > STALE >
  PARTIAL > UNVERIFIED > BACKFILL > SINGLE_SOURCE > VALID）。
- 质量事件留痕 :func:`record_quality_event`（data_quality_events，
  scope 五级：symbol / metric / report / batch / bar；bar 为
  ADDENDUM §3 补正的 bars 质量唯一存储落点）。
- 质量门禁 :func:`blocking_decision`（指令 3.4：关键数据
  STALE/MISSING/CONFLICT/UNVERIFIED 按 scope 阻断受影响的
  买入依据；PARTIAL 降级标注、BACKFILL/SINGLE_SOURCE 仅
  标注，不阻断；禁止无 scope 的全局阻断——batch scope 是
  唯一全批阻断形态且必须显式落字）。

NULL 纪律：缺失事实以 None 表达，判定不把 None 当 0 或当
通过；facts 缺键按「未核验」处理（UNVERIFIED 方向收敛）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

QUALITY_STATUSES = (
    "VALID", "STALE", "MISSING", "CONFLICT", "PARTIAL",
    "BACKFILL", "SINGLE_SOURCE", "UNVERIFIED",
)

# 观察模式状态（V3.0 第三阶段 / ADDENDUM §2）：CONFLICT 阈值
# 未经用户确认前，双源差异只记 PENDING_THRESHOLD（观察），
# 不构成 CONFLICT 判定、不阻断。classify_quality 永不返回。
OBSERVATION_STATUSES = ("PENDING_THRESHOLD",)

BLOCKING_STATUSES = frozenset({"STALE", "MISSING", "CONFLICT", "UNVERIFIED"})
# scope 五级（ADDENDUM §3 补正：bars 质量结论唯一存储于
# data_quality_events，scope 扩展含 'bar'，scope_ref 形态
# '<market>:<symbol>:<date>'）。
SCOPES = ("symbol", "metric", "report", "batch", "bar")

# ---------------------------------------------------------------------------
# 三维口径（ADDENDUM §1 + 优先修复批 P0-4）
# ---------------------------------------------------------------------------
# A 维（数据质量）/ B 维（来源覆盖）/ C 维（来源性质 =
# origin|verification）。classify_quality 是 S2 的单值引擎
# （存量消费保留），三维判定走 classify_dimensions。
DQ_STATUSES = ("VALID", "STALE", "MISSING", "CONFLICT", "PARTIAL")
COVERAGE_STATUSES = ("FULL", "PARTIAL", "NONE")
ORIGINS = ("LIVE", "BACKFILL")
# DUAL_PENDING（P0-4 定版）：两个及以上独立来源已到齐、但
# 双源核验尚未完成（阈值未确认走观察模式即属此态）的中间
# 态——不得误标 SINGLE_SOURCE（来源数事实不符），也不得
# 冒标 DUAL_VERIFIED（核验未完成）。本取值取代 ADDENDUM
# §2「观察模式下 verification 维持 SINGLE_SOURCE 口径」
# 的旧表述（用户 2026-11-24 优先修复清单 P0-4 定版）。
VERIFICATIONS = ("DUAL_VERIFIED", "DUAL_PENDING",
                 "SINGLE_SOURCE", "UNVERIFIED")


def derive_verification(independent_sources, dual_check=None) -> str:
    """verification 维派生（服务器侧按来源数与核验进度）：

    - 独立来源 0 -> UNVERIFIED（无来源可核验）；
    - 独立来源 1 -> SINGLE_SOURCE；
    - 独立来源 >= 2 且 dual_check='verified' -> DUAL_VERIFIED；
    - 独立来源 >= 2 且核验未完成（'pending' 或未声明）->
      DUAL_PENDING——缺省向待核验收敛，绝不缺省为
      SINGLE_SOURCE 或 DUAL_VERIFIED。
    """
    try:
        n = int(independent_sources or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return "UNVERIFIED"
    if n == 1:
        return "SINGLE_SOURCE"
    return "DUAL_VERIFIED" if dual_check == "verified" \
        else "DUAL_PENDING"


def compose_source_nature(origin: str, verification: str) -> str:
    """组装 source_nature 复合值 '<origin>|<verification>'，
    非法取值抛 ValueError（落字前校验，不写非法标记）。"""
    if origin not in ORIGINS:
        raise ValueError("invalid origin: %r (allowed: %s)"
                         % (origin, "/".join(ORIGINS)))
    if verification not in VERIFICATIONS:
        raise ValueError("invalid verification: %r (allowed: %s)"
                         % (verification, "/".join(VERIFICATIONS)))
    return "%s|%s" % (origin, verification)


def parse_source_nature(value) -> tuple[str, str]:
    """解析 source_nature -> (origin, verification)；形态或
    取值非法抛 ValueError——消费者据此 fail-closed，不猜测
    未知标记的语义（P0-1）。"""
    parts = str(value or "").split("|")
    if len(parts) != 2:
        raise ValueError("malformed source_nature: %r" % (value,))
    origin, verification = parts
    compose_source_nature(origin, verification)
    return origin, verification


def validate_status_combo(dq_status: str, coverage_status: str,
                          source_nature: str | None = None) -> None:
    """三维组合约束（P0-4）：合法组合放行，非法抛 ValueError。

    硬约束：coverage_status=NONE（期望区间内无行）与
    dq_status=MISSING（期望数据缺失）必须同现——无行时质量
    主标记只能是 MISSING（不得标 VALID/STALE 等「有数据才
    成立」的标记）；有行（coverage 为 FULL/PARTIAL）时不得
    标 MISSING（缺失义已被 coverage 的 PARTIAL 或字段级
    PARTIAL 承载）。source_nature 给定时一并验形态与取值。
    """
    if dq_status not in DQ_STATUSES:
        raise ValueError("invalid dq_status: %r" % (dq_status,))
    if coverage_status not in COVERAGE_STATUSES:
        raise ValueError(
            "invalid coverage_status: %r" % (coverage_status,))
    if coverage_status == "NONE" and dq_status != "MISSING":
        raise ValueError(
            "status combo violation: coverage_status=NONE requires"
            " dq_status=MISSING, got %r" % (dq_status,))
    if dq_status == "MISSING" and coverage_status != "NONE":
        raise ValueError(
            "status combo violation: dq_status=MISSING requires"
            " coverage_status=NONE, got %r" % (coverage_status,))
    if source_nature is not None:
        parse_source_nature(source_nature)


def classify_dimensions(facts: dict) -> tuple[str, str, str]:
    """三维判定（ADDENDUM §1）：返回 (dq_status,
    coverage_status, source_nature)。

    facts 键（在 classify_quality 既有键之外新增）：
      fields_complete bool  字段级完整（缺省 False -> A 维
                            PARTIAL，未判定齐全不冒充 VALID）
      dual_check str        双源核验进度：'verified' /
                            'pending'（缺省按来源数派生：
                            >=2 源未声明即 DUAL_PENDING）
    组合约束由 validate_status_combo 在返回前强制校验。
    """
    rows_present = not facts.get("is_missing", False)
    if not rows_present:
        coverage = "NONE"
    elif not facts.get("coverage_complete", False):
        coverage = "PARTIAL"
    else:
        coverage = "FULL"
    if not rows_present:
        # 无行时 A 维只能是 MISSING（与 coverage=NONE 的硬约
        # 束同现）；无行的「冲突」声称不可信，不采。
        dq = "MISSING"
    elif facts.get("has_conflict"):
        dq = "CONFLICT"
    elif facts.get("is_stale"):
        dq = "STALE"
    elif not facts.get("fields_complete", False):
        dq = "PARTIAL"
    else:
        dq = "VALID"
    nature = compose_source_nature(
        "BACKFILL" if facts.get("is_backfill") else "LIVE",
        derive_verification(facts.get("independent_sources", 0),
                            facts.get("dual_check")))
    validate_status_combo(dq, coverage, nature)
    return dq, coverage, nature


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def classify_quality(facts: dict) -> str:
    """八状态判定（纯函数）。

    facts 键（缺键按未核验/不完整方向处理）：
      has_conflict bool      两独立来源同日同标的超阈值差异
      is_missing bool        期望区间内无数据行
      is_stale bool          数据日期滞后于期望交易日
      coverage_complete bool 覆盖区间完整（缺省 False）
      verified bool          已过必要核验（缺省 False）
      is_backfill bool       入库日晚于数据日期且非当日发现
      independent_sources int 独立来源数（按 independence_group 计）
    """
    if facts.get("has_conflict"):
        return "CONFLICT"
    if facts.get("is_missing"):
        return "MISSING"
    if facts.get("is_stale"):
        return "STALE"
    if not facts.get("coverage_complete", False):
        return "PARTIAL"
    if not facts.get("verified", False):
        return "UNVERIFIED"
    if facts.get("is_backfill"):
        return "BACKFILL"
    if int(facts.get("independent_sources", 1) or 1) < 2:
        return "SINGLE_SOURCE"
    return "VALID"


def record_quality_event(conn, scope: str, scope_ref: str | None,
                         status: str, detail: dict | None = None,
                         actor: str | None = None) -> int:
    """落一条质量事件（追加写，不覆盖历史）。返回事件 id。"""
    if scope not in SCOPES:
        raise ValueError("invalid quality scope: %r (allowed: %s)"
                         % (scope, "/".join(SCOPES)))
    if status not in QUALITY_STATUSES + OBSERVATION_STATUSES:
        raise ValueError("invalid quality status: %r" % (status,))
    cur = conn.execute(
        "INSERT INTO data_quality_events (scope, scope_ref, status,"
        " detail_json, actor, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (scope, scope_ref, status,
         json.dumps(detail or {}, ensure_ascii=False), actor, _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def assess_event(conn, event_id: int, facts: dict,
                 actor: str | None = None) -> str:
    """对一条 discovery_event 做质量判定：写回 quality_status
    并落一条 symbol scope 的质量事件。返回判定状态。"""
    row = conn.execute(
        "SELECT candidate_id, symbol FROM discovery_events WHERE id=?",
        (event_id,),
    ).fetchone()
    if row is None:
        raise KeyError("discovery_event not found: %s" % (event_id,))
    status = classify_quality(facts)
    conn.execute(
        "UPDATE discovery_events SET quality_status=? WHERE id=?",
        (status, event_id),
    )
    conn.commit()
    record_quality_event(
        conn, "symbol", row["symbol"], status,
        detail={"discovery_event_id": event_id,
                "candidate_id": row["candidate_id"],
                "facts": {k: facts.get(k) for k in (
                    "has_conflict", "is_missing", "is_stale",
                    "coverage_complete", "verified", "is_backfill",
                    "independent_sources")}},
        actor=actor,
    )
    return status


def _bar_ref_symbol(scope_ref) -> str | None:
    """bar scope_ref '<market>:<symbol>:<date>' -> symbol；
    形态不符返回 None（调用方按不可归属处理）。"""
    parts = str(scope_ref or "").split(":")
    if len(parts) == 3 and parts[1] and parts[2]:
        return parts[1]
    return None


def blocking_decision(conn, symbol: str | None = None) -> dict:
    """质量门禁（指令 3.4）：汇总未解决的阻断级质量事件。

    - scope='batch' 的阻断事件阻断全批；
    - scope='symbol' 的阻断事件只阻断对应标的（symbol 给定时
      只判该标的；未给定时全量列出）；
    - scope='metric'/'report' 只阻断对应指标/结论，列入
      scoped_blocks，不构成标的级阻断；
    - scope='bar' 的阻断事件**向上传递**（优先修复批
      P0-4）：按 scope_ref 解析所属标的，阻断该标的并列入
      bar_blocks（含 date）；scope_ref 不可解析的阻断级 bar
      事件无法归属 -> fail-closed 记 unattributed_block 并
      使 blocked=True（异常形态不得静默放行）；
    - 观察模式状态（PENDING_THRESHOLD）单列 observations，
      不阻断、不作标注（阈值未确认，只记事实）。
    返回 {"blocked": bool, "blocked_symbols": [...],
          "batch_blocked": bool, "scoped_blocks": [...],
          "bar_blocks": [...], "observations": [...],
          "annotations": [...]}；annotations 为 PARTIAL /
    BACKFILL / SINGLE_SOURCE 的降级标注（不阻断）。
    """
    rows = conn.execute(
        "SELECT * FROM data_quality_events WHERE resolved_at IS NULL"
        " ORDER BY id"
    ).fetchall()
    blocked_symbols: set[str] = set()
    batch_blocked = False
    unattributed_block = False
    scoped_blocks: list[dict] = []
    bar_blocks: list[dict] = []
    observations: list[dict] = []
    annotations: list[dict] = []
    for r in rows:
        entry = {"id": r["id"], "scope": r["scope"],
                 "scope_ref": r["scope_ref"], "status": r["status"]}
        if r["status"] in OBSERVATION_STATUSES:
            observations.append(entry)
        elif r["status"] in BLOCKING_STATUSES:
            if r["scope"] == "batch":
                batch_blocked = True
                scoped_blocks.append(entry)
            elif r["scope"] == "symbol":
                if symbol is None or r["scope_ref"] == symbol:
                    blocked_symbols.add(r["scope_ref"])
                scoped_blocks.append(entry)
            elif r["scope"] == "bar":
                sym = _bar_ref_symbol(r["scope_ref"])
                entry["symbol"] = sym
                entry["date"] = (str(r["scope_ref"]).split(":")[2]
                                 if sym else None)
                bar_blocks.append(entry)
                scoped_blocks.append(entry)
                if sym is None:
                    unattributed_block = True
                elif symbol is None or sym == symbol:
                    blocked_symbols.add(sym)
            else:  # metric / report：只阻断对应指标/结论
                scoped_blocks.append(entry)
        elif r["status"] in ("PARTIAL", "BACKFILL", "SINGLE_SOURCE"):
            annotations.append(entry)
    return {
        "blocked": bool(batch_blocked or blocked_symbols
                        or unattributed_block),
        "batch_blocked": batch_blocked,
        "blocked_symbols": sorted(s for s in blocked_symbols if s),
        "scoped_blocks": scoped_blocks,
        "bar_blocks": bar_blocks,
        "observations": observations,
        "annotations": annotations,
    }
