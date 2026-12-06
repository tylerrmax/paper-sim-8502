"""正式池来源注册表（V3.0 第二阶段 S2-1 / M-01）。

设计冻结依据：v3-stage1 08（M-01）、04（DQ-5）、13（S2-1）。
结构与流转规则对齐 stage2 线 stage2/registry.py（DESIGN_V2
§4.3–§4.5），归属由 stage2 独立库迁入正式池 market_first.db：

- ``source_registry.status`` 是 ``source_status_history`` 最新
  一行的投影；唯一变更入口是 :meth:`SourceRegistry.set_status`
  （与首次登记），历史行与投影在同一事务内落字。
- 准入次序 candidate -> shadow -> verified -> active；
  disabled 可从任意状态进入；回滚到 candidate/shadow 允许
  并留痕；其余跳级一律拒绝。
- 首次登记状态只许 candidate 或 shadow。
- ingest gate：来源已登记且 status == 'active' 才放行
  （check_ingest / gate_check_ro）。
- DQ-5 独立性登记：``independence_group`` 按底层数据供给
  归组（同一供给的多个端点记同一组），不按接口数。双源
  结论的口径纪律见 04 §3：登记落地前只许称「双通道」。

本模块只操作正式池连接（market_first.db.connect），不触碰
stage2.db（其搬运走 s2_migrate 的只读一次性路径）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

STATUSES = ("candidate", "shadow", "verified", "active", "disabled")
_ORDER = {"candidate": 0, "shadow": 1, "verified": 2, "active": 3}
INITIAL_STATUSES = ("candidate", "shadow")
SOURCE_FAMILIES = ("lhb", "institutional", "sector", "tech_signal")

# DQ-5：来源 -> 独立性组（底层数据供给）。stage2 存量六源的
# 归组随 M-01 搬运落字（s2_migrate.INDEPENDENCE_GROUPS）。
INDEPENDENCE_GROUPS = {
    "inst_lhb_live": "eastmoney_dc",
    "org_survey_dc": "eastmoney_dc",
    "sector_strength_push2": "eastmoney_push2",
    "tech_signal_bars": "local_market_data",
    "northbound_hkex": "eastmoney_dc",
    "fund_holdings_quarterly": "unverified",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _check_transition(from_status: str | None, to_status: str) -> None:
    """校验状态流转；非法抛 ValueError（与 stage2 线同口径）。"""
    if to_status not in STATUSES:
        raise ValueError(f"unknown status: {to_status!r} (allowed: {STATUSES})")
    if from_status is None:
        if to_status not in INITIAL_STATUSES:
            raise ValueError(
                f"initial registration status must be one of {INITIAL_STATUSES}, "
                f"got {to_status!r}"
            )
        return
    if from_status not in STATUSES:
        raise ValueError(f"unknown current status: {from_status!r}")
    if to_status == from_status:
        raise ValueError(f"no-op transition {from_status} -> {to_status} is not allowed")
    if to_status == "disabled":
        return
    if from_status == "disabled":
        if to_status in ("candidate", "shadow"):
            return
        raise ValueError(
            f"illegal transition disabled -> {to_status}: must re-enter via "
            "candidate/shadow and follow candidate->shadow->verified->active"
        )
    if to_status in ("candidate", "shadow") and _ORDER[to_status] < _ORDER[from_status]:
        return
    if _ORDER[to_status] == _ORDER[from_status] + 1:
        return
    raise ValueError(
        f"illegal transition {from_status} -> {to_status}: admission order is "
        "candidate->shadow->verified->active (no skipping); rollback to "
        "candidate/shadow and disabled-from-anywhere are the only exceptions"
    )


class SourceRegistry:
    """正式池连接上的来源注册表（连接由调用方持有）。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # -- 登记 -------------------------------------------------------------
    def register_source(
        self,
        source_id: str,
        display_name: str,
        source_family: str,
        provider: str,
        endpoint_or_method: str,
        coverage_statement: str,
        declared_universe: str,
        update_frequency: str,
        data_version: str,
        freshness_rule: str,
        status: str = "candidate",
        *,
        changed_by: str,
        reason: str,
        independence_group: str | None = None,
        verified_at: str | None = None,
        verification_evidence: str | None = None,
    ) -> dict:
        """首次登记：注册行 + 首条历史行（from_status=NULL）同事务。

        changed_by / reason 必填（状态流转必带来源，红队口径）。
        """
        if not changed_by or not str(changed_by).strip():
            raise ValueError("changed_by is required (actor must be recorded)")
        if not reason or not str(reason).strip():
            raise ValueError("reason is required (basis must be recorded)")
        if source_family not in SOURCE_FAMILIES:
            raise ValueError(
                f"source_family must be one of {SOURCE_FAMILIES}, got {source_family!r}"
            )
        if not coverage_statement or not coverage_statement.strip():
            raise ValueError("coverage_statement is required")
        _check_transition(None, status)
        now = _now_iso()
        try:
            self.conn.execute(
                """INSERT INTO source_registry (
                       source_id, display_name, source_family, provider,
                       endpoint_or_method, coverage_statement, declared_universe,
                       update_frequency, data_version, freshness_rule, status,
                       verified_at, verification_evidence, independence_group,
                       created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source_id, display_name, source_family, provider,
                    endpoint_or_method, coverage_statement, declared_universe,
                    update_frequency, data_version, freshness_rule, status,
                    verified_at, verification_evidence,
                    independence_group
                    if independence_group is not None
                    else INDEPENDENCE_GROUPS.get(source_id),
                    now, now,
                ),
            )
            self.conn.execute(
                """INSERT INTO source_status_history
                       (source_id, from_status, to_status, changed_at,
                        changed_by, reason)
                   VALUES (?,?,?,?,?,?)""",
                (source_id, None, status, now, changed_by, reason),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_source(source_id)

    # -- 状态流转（唯一入口） ---------------------------------------------
    def set_status(
        self,
        source_id: str,
        to_status: str,
        changed_by: str,
        reason: str,
        *,
        verified_at: str | None = None,
        verification_evidence: str | None = None,
    ) -> dict:
        """变更状态：历史行 + 投影同事务落字。

        流转到 verified 时写 verified_at / verification_evidence
        （显式参数优先，缺省分别取当前时刻与 reason）。
        """
        if not changed_by or not str(changed_by).strip():
            raise ValueError("changed_by is required (actor must be recorded)")
        if not reason or not str(reason).strip():
            raise ValueError("reason is required (basis must be recorded)")
        row = self.get_source(source_id)
        if row is None:
            raise KeyError(f"source not registered: {source_id!r}")
        from_status = row["status"]
        _check_transition(from_status, to_status)
        now = _now_iso()
        try:
            self.conn.execute(
                """INSERT INTO source_status_history
                       (source_id, from_status, to_status, changed_at,
                        changed_by, reason)
                   VALUES (?,?,?,?,?,?)""",
                (source_id, from_status, to_status, now, changed_by, reason),
            )
            if to_status == "verified":
                self.conn.execute(
                    """UPDATE source_registry
                       SET status=?, updated_at=?, verified_at=?,
                           verification_evidence=?
                       WHERE source_id=?""",
                    (
                        to_status, now,
                        verified_at if verified_at is not None else now,
                        verification_evidence
                        if verification_evidence is not None
                        else reason,
                        source_id,
                    ),
                )
            else:
                self.conn.execute(
                    "UPDATE source_registry SET status=?, updated_at=?"
                    " WHERE source_id=?",
                    (to_status, now, source_id),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_source(source_id)

    # -- 读取 ---------------------------------------------------------------
    def get_source(self, source_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM source_registry WHERE source_id=?", (source_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def list_sources(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM source_registry ORDER BY source_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def history_for(self, source_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM source_status_history WHERE source_id=?"
            " ORDER BY id",
            (source_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def replay_status(self, source_id: str) -> str | None:
        """纯按历史回放最新状态（投影一致性核对）。"""
        row = self.conn.execute(
            """SELECT to_status FROM source_status_history
               WHERE source_id=? ORDER BY id DESC LIMIT 1""",
            (source_id,),
        ).fetchone()
        return row["to_status"] if row is not None else None

    # -- ingest gate ---------------------------------------------------------
    def check_ingest(self, source_id: str) -> tuple[bool, str]:
        """(allowed, reason)：仅已登记且 status == 'active' 放行。"""
        row = self.get_source(source_id)
        if row is None:
            return False, f"source not registered: {source_id}"
        if row["status"] != "active":
            return False, (
                f"source {source_id} status is {row['status']!r}, "
                "only 'active' sources may ingest into the formal pool"
            )
        return True, "ok"


def gate_check_ro(db_path: str, source_id: str) -> tuple[bool, str]:
    """只读 gate 校验（例程用）：以 mode=ro 打开库文件查注册表。

    库不存在 / 注册表未建 / 来源未登记 / 状态非 active 一律
    返回 (False, reason)，不创建任何文件、不写任何数据。
    """
    uri = "file:%s?mode=ro" % db_path
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            row = conn.execute(
                "SELECT status FROM source_registry WHERE source_id=?",
                (source_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return False, "registry 不可读：%s" % e
    if row is None:
        return False, "source not registered: %s" % source_id
    if row[0] != "active":
        return False, (
            "source %s status is %r, only 'active' sources may ingest"
            % (source_id, row[0])
        )
    return True, "ok"
