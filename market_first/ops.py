"""运行留痕与健康监控最小版（V3.0 第二阶段 S2-3 / M-07）。

设计冻结依据：v3-stage1 08（M-07）、指令第七章。
- run_records：每次运行落一行（开始/结束、计数、失败原因、
  门禁通过时刻），支撑「静默不等于没有运行记录」。
- health_report：按 job 的期望最大间隔核对最近成功运行，
  超期未运行产生告警条目（最小版：返回结构化报告，告警
  沿用既有通道由调用方呈现，不新建推送通道）；同时汇总
  异常隔离队列的 open 积压。
"""
from __future__ import annotations

from datetime import datetime, timezone


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _parse(ts: str | None) -> datetime | None:
    """时间解析委托 timeutil 唯一口径（优先修复批 P0-2）：
    裸串按 Asia/Shanghai 解释——旧实现按 UTC 补裸串，是
    「各读取点各自解释」的实例；run_records 落字恒带偏移
    （_now_iso），存量行解析结果不变。"""
    from market_first import timeutil as _tu
    return _tu.parse_ts(ts)


def start_run(conn, stage: str, job: str,
              input_count: int | None = None) -> int:
    """开运行记录，返回 run_id。"""
    cur = conn.execute(
        "INSERT INTO run_records (stage, job, started_at, input_count)"
        " VALUES (?, ?, ?, ?)",
        (stage, job, _now_iso(), input_count))
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, *, processed: int = 0, passed: int = 0,
               rejected: int = 0, backlog: int = 0, failed: int = 0,
               fail_reason: str | None = None,
               gate_passed: bool = False) -> None:
    """收运行记录：计数与门禁通过时刻一并落字。"""
    conn.execute(
        "UPDATE run_records SET finished_at=?, processed=?, passed=?,"
        " rejected=?, backlog=?, failed=?, fail_reason=?,"
        " gate_passed_at=? WHERE id=?",
        (_now_iso(), processed, passed, rejected, backlog, failed,
         fail_reason, _now_iso() if gate_passed else None, run_id))
    conn.commit()


def last_run(conn, job: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM run_records WHERE job=? ORDER BY id DESC LIMIT 1",
        (job,)).fetchone()
    return dict(row) if row is not None else None


def health_report(conn, expectations: dict[str, float],
                  now: datetime | None = None) -> dict:
    """健康核对（最小版）。

    expectations: {job: 最大允许无成功运行间隔（小时）}。
    成功运行 = 已结束且 failed=0 的记录。超期或从无成功记录
    的 job 记入 alerts。另附队列积压 open 计数。
    """
    now = now or _now()
    jobs: dict[str, dict] = {}
    alerts: list[dict] = []
    for job, max_age_h in expectations.items():
        row = conn.execute(
            "SELECT * FROM run_records WHERE job=? AND finished_at"
            " IS NOT NULL AND COALESCE(failed, 0)=0"
            " ORDER BY id DESC LIMIT 1", (job,)).fetchone()
        last_ok = _parse(row["finished_at"]) if row is not None else None
        age_h = ((now - last_ok).total_seconds() / 3600.0
                 if last_ok is not None else None)
        overdue = age_h is None or age_h > max_age_h
        jobs[job] = {
            "last_success_at": row["finished_at"] if row else None,
            "age_hours": age_h,
            "max_age_hours": max_age_h,
            "overdue": overdue,
        }
        if overdue:
            alerts.append({
                "job": job,
                "reason": ("no successful run recorded"
                           if age_h is None else
                           "last success %.1fh ago exceeds %.1fh"
                           % (age_h, max_age_h)),
            })
    queue_rows = conn.execute(
        "SELECT queue_type, COUNT(*) AS n FROM queue_items"
        " WHERE status='open' GROUP BY queue_type").fetchall()
    return {
        "jobs": jobs,
        "alerts": alerts,
        "queue_backlog": {r["queue_type"]: r["n"] for r in queue_rows},
        "checked_at": now.isoformat(timespec="seconds"),
    }
