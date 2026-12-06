"""统一门禁与异常隔离（V3.0 第二阶段 S2-3）。

设计冻结依据：v3-stage1 03（门禁矩阵）、08（M-05/M-07）、
指令 6.1/6.2。本批把第一段（市场机会发现）的门禁对象化：

- 入口门禁 :func:`entry_gate`：来源准入（池内注册表
  status='active'）——判据与例程 gate 同一实现，不另起口径。
- 出口门禁 :func:`exit_gate_event` / :func:`run_exit_gate`：
  指令第五章第一段出口 7 项逐项核对（唯一标识、来源 ID 及
  版本、数据日期、实际获取时间、触发事实、原始事件 ID、
  数据质量状态）；不合格事件不删除、不静默——进
  queue_items 的 pending_evidence 队列（幂等：同一事件已有
  open 项时不重复入队）。
- 人工例外 :func:`record_manual_exception`：授权人/理由/
  对象/规则版本四项 + 落字时间，缺一拒绝（指令 6.2）；
  例外记录只是留痕，不构成对交易安全门禁的绕过通道。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from market_first.source_registry import SourceRegistry

QUEUE_TYPES = ("pending_evidence", "data_quarantine", "rejected",
               "run_failed")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 异常隔离队列（M-05）
# ---------------------------------------------------------------------------

def enqueue(conn, queue_type: str, stage: str | None,
            ref_table: str | None, ref_id: int | None,
            reason: str) -> int:
    """入队（幂等：同 queue_type + ref 已有 open 项时返回既有 id）。"""
    if queue_type not in QUEUE_TYPES:
        raise ValueError("invalid queue_type: %r" % (queue_type,))
    existing = conn.execute(
        "SELECT id FROM queue_items WHERE queue_type=? AND ref_table=?"
        " AND ref_id=? AND status='open'",
        (queue_type, ref_table, ref_id)).fetchone()
    if existing is not None:
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO queue_items (queue_type, stage, ref_table, ref_id,"
        " reason, status, created_at) VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (queue_type, stage, ref_table, ref_id, reason, _now_iso()))
    conn.commit()
    return cur.lastrowid


def resolve_queue_item(conn, item_id: int, resolver: str,
                       note: str, final: bool = False) -> None:
    """补证完成/处置后关闭队列项（resolver 与 note 必填留痕）。"""
    if not resolver or not str(resolver).strip():
        raise ValueError("resolver is required")
    if not note or not str(note).strip():
        raise ValueError("resolution_note is required")
    conn.execute(
        "UPDATE queue_items SET status=?, resolved_at=?, resolver=?,"
        " resolution_note=? WHERE id=?",
        ("rejected_final" if final else "resolved", _now_iso(),
         resolver, note, item_id))
    conn.commit()


def open_queue_counts(conn) -> dict:
    rows = conn.execute(
        "SELECT queue_type, COUNT(*) AS n FROM queue_items"
        " WHERE status='open' GROUP BY queue_type").fetchall()
    return {r["queue_type"]: r["n"] for r in rows}


# ---------------------------------------------------------------------------
# 人工例外（指令 6.2）
# ---------------------------------------------------------------------------

def record_manual_exception(conn, authorizer: str, reason: str,
                            target_ref: str, rule_version: str) -> int:
    """人工例外留痕：四项必填，缺一拒绝。返回记录 id。"""
    fields = {"authorizer": authorizer, "reason": reason,
              "target_ref": target_ref, "rule_version": rule_version}
    missing = [k for k, v in fields.items()
               if v is None or not str(v).strip()]
    if missing:
        raise ValueError(
            "manual exception requires non-empty: %s" % ", ".join(missing))
    cur = conn.execute(
        "INSERT INTO manual_exceptions (authorizer, reason, target_ref,"
        " rule_version, created_at) VALUES (?, ?, ?, ?, ?)",
        (authorizer, reason, target_ref, rule_version, _now_iso()))
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------------------
# 第一段门禁对象
# ---------------------------------------------------------------------------

def entry_gate(conn, source_id: str) -> dict:
    """第一段入口门禁：来源准入（与例程 gate 同判据）。"""
    allowed, reason = SourceRegistry(conn).check_ingest(source_id)
    return {"gate": "stage1_entry", "source_id": source_id,
            "passed": allowed, "reason": reason}


# 出口 7 项 -> discovery_events 字段（指令第五章第一段）
_EXIT_FIELDS = (
    ("unique_id", ("market", "symbol")),
    ("source_id_and_version", ("source_id", "source_version")),
    ("data_date", ("data_date",)),
    ("fetched_at", ("fetched_at",)),
    ("trigger_fact", ("trigger_condition",)),
    ("raw_event_id", ("id",)),
    ("quality_status", ("quality_status",)),
)


def _fetched_at_accounted(row) -> bool:
    """出口「实际获取时间」一项的落字判据（ADDENDUM §4 /
    MF-DQ-002 修正 + 优先修复批 P0-1 收紧）：

    - fetched_at 有真实值**且可解析**（timeutil 唯一口径）
      -> 已落字；不可解析的时间串是异常形态，fail-closed
      判缺项，不得以「非空」蒙混；
    - fetched_at 为 NULL/空时，须 quality_json 明示
      time_provenance='ingest_only'（获取时间不可考、
      created_at 只作入库锚）才算落字说明；
    - time_provenance 出现任何其他值（非法/未知标记），或
      quality_json 本身不可解析 -> 异常标记，fail-closed。
    """
    from market_first import timeutil as _tu
    qj = None
    if "quality_json" in row.keys():
        raw_qj = row["quality_json"]
        if raw_qj is not None and str(raw_qj).strip() != "":
            try:
                qj = json.loads(raw_qj)
            except (TypeError, ValueError):
                return False
            if not isinstance(qj, dict):
                return False
    provenance = qj.get("time_provenance") if qj else None
    if provenance is not None and provenance != "ingest_only":
        return False  # 非法/未知 provenance 值
    raw_f = row["fetched_at"]
    if raw_f is not None and str(raw_f).strip() != "":
        return _tu.parse_ts(raw_f) is not None
    return provenance == "ingest_only"


def exit_gate_event(conn, event_id: int) -> dict:
    """第一段出口门禁：单条事件 7 项齐全性核对。"""
    row = conn.execute(
        "SELECT * FROM discovery_events WHERE id=?", (event_id,)).fetchone()
    if row is None:
        return {"gate": "stage1_exit", "event_id": event_id,
                "passed": False, "missing": ["event_not_found"]}
    missing = []
    for label, fields in _EXIT_FIELDS:
        if label == "fetched_at":
            if not _fetched_at_accounted(row):
                missing.append(label)
            continue
        if any(row[f] is None or row[f] == "" for f in fields):
            missing.append(label)
    return {"gate": "stage1_exit", "event_id": event_id,
            "passed": not missing, "missing": missing}


def run_exit_gate(conn, candidate_id: int | None = None) -> dict:
    """对事件批量跑出口门禁：不合格者入 pending_evidence 队列。

    返回 {"checked": n, "passed": n, "queued": [event_id...]}。
    事件本体不删除、不改写（不合格不静默消失，指令 6.2）。
    """
    sql = "SELECT id FROM discovery_events"
    params: tuple = ()
    if candidate_id is not None:
        sql += " WHERE candidate_id=?"
        params = (candidate_id,)
    ids = [r["id"] for r in conn.execute(sql, params)]
    queued = []
    passed = 0
    for eid in ids:
        result = exit_gate_event(conn, eid)
        if result["passed"]:
            passed += 1
        else:
            enqueue(conn, "pending_evidence", "stage1",
                    "discovery_events", eid,
                    "stage1 exit gate missing: %s"
                    % ",".join(result["missing"]))
            queued.append(eid)
    return {"checked": len(ids), "passed": passed, "queued": queued}
