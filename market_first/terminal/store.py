"""试用侧独立库：人工决策（版本留痕）、观察追踪、运行记录、
每日摘要、档案登记。与正式 Forward / 模拟成交 / 真实成交
物理分开、统计分开、标注分开。

决策只允许 观察 / 放弃 / 继续研究 三类研究性决策，本模块
不存在任何买卖指令字段与生成路径。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

DECISIONS = ("watch", "drop", "continue_research")
DECISION_LABELS = {"watch": "观察", "drop": "放弃",
                   "continue_research": "继续研究"}
TRACK_POINTS = ("T+5", "T+10", "T+20")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_runs (
  run_id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  asof_date TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  summary_json TEXT NOT NULL DEFAULT '{}',
  error TEXT
);
CREATE TABLE IF NOT EXISTS trial_daily_summary (
  run_date TEXT PRIMARY KEY,
  asof_date TEXT,
  events_today INTEGER,
  new_candidates INTEGER,
  updated_candidates INTEGER,
  briefs_ready INTEGER,
  briefs_unclassified INTEGER,
  briefs_pending_evidence INTEGER,
  pending_validation INTEGER,
  anomalies_json TEXT NOT NULL DEFAULT '[]',
  failures_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_decisions (
  id INTEGER PRIMARY KEY,
  chain_id TEXT NOT NULL,
  candidate_id INTEGER,
  symbol TEXT,
  name TEXT,
  decision TEXT NOT NULL CHECK (decision IN
    ('watch', 'drop', 'continue_research')),
  basis TEXT,
  actor TEXT NOT NULL,
  is_demo INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL,
  supersedes_id INTEGER,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_tracking (
  id INTEGER PRIMARY KEY,
  chain_id TEXT NOT NULL UNIQUE,
  candidate_id INTEGER,
  symbol TEXT NOT NULL,
  name TEXT,
  kind TEXT NOT NULL DEFAULT 'trial_forward',
  anchor_date TEXT NOT NULL,
  anchor_close REAL NOT NULL,
  anchor_source TEXT,
  benchmark TEXT NOT NULL DEFAULT 'CSI300',
  benchmark_anchor_close REAL,
  benchmark_anchor_source TEXT,
  status TEXT NOT NULL DEFAULT 'tracking',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_tracking_points (
  id INTEGER PRIMARY KEY,
  tracking_id INTEGER NOT NULL REFERENCES trial_tracking(id),
  point TEXT NOT NULL CHECK (point IN ('T+5', 'T+10', 'T+20')),
  due_date TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  stock_close REAL,
  stock_ret_pct REAL,
  benchmark_close REAL,
  benchmark_ret_pct REAL,
  excess_ret_pct REAL,
  max_adverse_pct REAL,
  filled_at TEXT,
  source TEXT,
  UNIQUE(tracking_id, point)
);
CREATE TABLE IF NOT EXISTS trial_archives (
  chain_id TEXT PRIMARY KEY,
  candidate_id INTEGER,
  symbol TEXT,
  asof_date TEXT,
  dossier_path TEXT,
  content_sha256 TEXT,
  generated_at TEXT NOT NULL
);
-- P2 运行中心（DEC TRIAL 第四阶段）：逐轮全字段记录。
-- 状态枚举 SUCCESS / PARTIAL_SUCCESS / FAILED /
-- ALREADY_INGESTED；部分成功禁止冒充完全成功（映射在
-- runner 与 migrate_legacy_runs 中按 failures 实数判定）。
-- 历史轮（trial_runs #1-#5）迁入时原记录没有的字段留
-- NULL = 缺失，绝不补造。
CREATE TABLE IF NOT EXISTS trial_run_records (
  record_id INTEGER PRIMARY KEY,
  legacy_run_id INTEGER UNIQUE,
  trigger TEXT,
  status TEXT NOT NULL CHECK (status IN ('SUCCESS',
    'PARTIAL_SUCCESS', 'FAILED', 'ALREADY_INGESTED')),
  started_at TEXT,
  finished_at TEXT,
  duration_s REAL,
  asof_date TEXT,
  events_today INTEGER,
  new_candidates INTEGER,
  updated_candidates INTEGER,
  bars_covered INTEGER,
  bars_failed INTEGER,
  dossiers_generated INTEGER,
  briefs_ready INTEGER,
  briefs_pending_evidence INTEGER,
  failure_stage TEXT,
  error_summary TEXT,
  failure_class TEXT,
  is_rerun INTEGER,
  incremental_carry INTEGER,
  carry_detail_json TEXT,
  artifact_version TEXT,
  env_json TEXT,
  exit_code INTEGER,
  log_path TEXT,
  created_at TEXT NOT NULL
);
-- P4 每日摘要历史：按 (run_date, legacy_run_id) 追加，
-- 历史保留、永不覆盖（与 trial_daily_summary 的当日最新
-- 视图分工：后者 REPLACE 只作首页当日口径来源）。
CREATE TABLE IF NOT EXISTS trial_summary_history (
  id INTEGER PRIMARY KEY,
  run_date TEXT NOT NULL,
  legacy_run_id INTEGER,
  asof_date TEXT,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(run_date, legacy_run_id)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path=None) -> sqlite3.Connection:
    from market_first.terminal import paths
    p = str(db_path) if db_path else str(paths.trial_db_path())
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.commit()
    migrate_legacy_runs(conn)
    return conn


# ------------------------------------------------------------------
# 运行记录 / 每日摘要
# ------------------------------------------------------------------

def start_run(conn, asof_date=None) -> int:
    cur = conn.execute(
        "INSERT INTO trial_runs (started_at, asof_date, status)"
        " VALUES (?, ?, 'running')", (now_iso(), asof_date))
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn, run_id, status, summary=None, error=None):
    conn.execute(
        "UPDATE trial_runs SET finished_at = ?, status = ?,"
        " summary_json = ?, error = ? WHERE run_id = ?",
        (now_iso(), status, json.dumps(summary or {},
                                       ensure_ascii=False),
         error, run_id))
    conn.commit()


def save_daily_summary(conn, run_date, asof_date, counts: dict,
                       anomalies: list, failures: list):
    # 注：表列 pending_validation 为历史列名，其值自始为
    # 「待复核」口径（runner counts.pending_review）；
    # AUD-P4-02 后两口径已拆分命名，该列仅作当日视图的
    # 复核口径留存，不得与正式口径 pending_formal_validation
    # 混读。
    conn.execute(
        "INSERT OR REPLACE INTO trial_daily_summary (run_date,"
        " asof_date, events_today, new_candidates,"
        " updated_candidates, briefs_ready, briefs_unclassified,"
        " briefs_pending_evidence, pending_validation,"
        " anomalies_json, failures_json, created_at) VALUES"
        " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_date, asof_date, counts.get("events_today"),
         counts.get("new_candidates"),
         counts.get("updated_candidates"),
         counts.get("briefs_ready"), counts.get("briefs_unclassified"),
         counts.get("briefs_pending_evidence"),
         counts.get("pending_review"),
         json.dumps(anomalies, ensure_ascii=False),
         json.dumps(failures, ensure_ascii=False), now_iso()))
    conn.commit()


# ------------------------------------------------------------------
# 人工决策（追加写、版本链，历史永不覆盖）
# ------------------------------------------------------------------

def record_decision(conn, chain_id, decision, basis, actor,
                    candidate_id=None, symbol=None, name=None,
                    is_demo=False) -> dict:
    if decision not in DECISIONS:
        raise ValueError("invalid trial decision: %r" % (decision,))
    prev = conn.execute(
        "SELECT id, version FROM trial_decisions WHERE chain_id = ?"
        " ORDER BY version DESC LIMIT 1", (chain_id,)).fetchone()
    version = (int(prev["version"]) + 1) if prev else 1
    supersedes = int(prev["id"]) if prev else None
    cur = conn.execute(
        "INSERT INTO trial_decisions (chain_id, candidate_id,"
        " symbol, name, decision, basis, actor, is_demo, version,"
        " supersedes_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?,"
        " ?, ?, ?, ?)",
        (chain_id, candidate_id, symbol, name, decision, basis,
         actor, 1 if is_demo else 0, version, supersedes, now_iso()))
    conn.commit()
    return {"id": int(cur.lastrowid), "chain_id": chain_id,
            "decision": decision, "version": version,
            "supersedes_id": supersedes}


def latest_decisions(conn) -> dict:
    out = {}
    for r in conn.execute(
            "SELECT * FROM trial_decisions ORDER BY chain_id,"
            " version ASC"):
        out[r["chain_id"]] = dict(r)
    return out


def decision_history(conn, chain_id) -> list:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM trial_decisions WHERE chain_id = ?"
        " ORDER BY version ASC", (chain_id,))]


# ------------------------------------------------------------------
# 追踪登记（观察决策自动进入；锚点必须真实、缺失留 NULL 不编造）
# ------------------------------------------------------------------

def register_tracking(conn, chain_id, symbol, anchor_date,
                      anchor_close, anchor_source=None,
                      candidate_id=None, name=None,
                      benchmark_anchor_close=None,
                      benchmark_anchor_source=None,
                      due_dates=None) -> dict:
    cur = conn.execute(
        "INSERT OR IGNORE INTO trial_tracking (chain_id,"
        " candidate_id, symbol, name, anchor_date, anchor_close,"
        " anchor_source, benchmark_anchor_close,"
        " benchmark_anchor_source, created_at) VALUES"
        " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (chain_id, candidate_id, symbol, name, anchor_date,
         anchor_close, anchor_source, benchmark_anchor_close,
         benchmark_anchor_source, now_iso()))
    tid = conn.execute("SELECT id FROM trial_tracking"
                       " WHERE chain_id = ?",
                       (chain_id,)).fetchone()["id"]
    for point in TRACK_POINTS:
        conn.execute(
            "INSERT OR IGNORE INTO trial_tracking_points"
            " (tracking_id, point, due_date) VALUES (?, ?, ?)",
            (tid, point, (due_dates or {}).get(point)))
    conn.commit()
    return {"tracking_id": int(tid), "chain_id": chain_id,
            "inserted": cur.rowcount > 0}


def tracking_board(conn) -> list:
    rows = []
    for t in conn.execute("SELECT * FROM trial_tracking"
                          " ORDER BY created_at"):
        t = dict(t)
        t["points"] = [dict(p) for p in conn.execute(
            "SELECT * FROM trial_tracking_points"
            " WHERE tracking_id = ? ORDER BY point", (t["id"],))]
        rows.append(t)
    return rows


# ------------------------------------------------------------------
# P2 运行中心：逐轮全字段记录 + 历史轮迁移
# ------------------------------------------------------------------

RUN_STATUSES = ("SUCCESS", "PARTIAL_SUCCESS", "FAILED",
                "ALREADY_INGESTED")
SUCCESSFUL_STATUSES = ("SUCCESS", "PARTIAL_SUCCESS",
                       "ALREADY_INGESTED")
_RECORD_COLS = (
    "legacy_run_id", "trigger", "status", "started_at",
    "finished_at", "duration_s", "asof_date", "events_today",
    "new_candidates", "updated_candidates", "bars_covered",
    "bars_failed", "dossiers_generated", "briefs_ready",
    "briefs_pending_evidence", "failure_stage", "error_summary",
    "failure_class", "is_rerun", "incremental_carry",
    "carry_detail_json", "artifact_version", "env_json",
    "exit_code", "log_path")


def _duration_s(started, finished):
    try:
        from datetime import datetime
        a = datetime.fromisoformat(started)
        b = datetime.fromisoformat(finished)
        return round((b - a).total_seconds(), 2)
    except (TypeError, ValueError):
        return None


def record_run_detail(conn, fields: dict) -> int:
    cols = [c for c in _RECORD_COLS if c in fields]
    cur = conn.execute(
        "INSERT INTO trial_run_records (%s, created_at)"
        " VALUES (%s, ?)" % (
            ", ".join(cols), ", ".join("?" * len(cols))),
        [fields[c] for c in cols] + [now_iso()])
    conn.commit()
    return int(cur.lastrowid)


def run_records(conn) -> list:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM trial_run_records ORDER BY record_id")]


def latest_run_record(conn) -> dict | None:
    r = conn.execute(
        "SELECT * FROM trial_run_records ORDER BY record_id"
        " DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def latest_successful_record(conn) -> dict | None:
    r = conn.execute(
        "SELECT * FROM trial_run_records WHERE status IN"
        " ('SUCCESS', 'PARTIAL_SUCCESS', 'ALREADY_INGESTED')"
        " ORDER BY record_id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def migrate_legacy_runs(conn) -> int:
    """trial_runs 历史轮（#1-#5）迁入运行中心。只迁原记录
    实有字段：summary_json / trial_runs 行内可确证的才落值；
    trigger、逐轮档案生成数、环境快照、退出码、日志路径等
    原记录没有的字段一律 NULL（缺失），不补造。状态映射：
    ok 且 failures 为空 → SUCCESS；ok 且有逐候选失败 →
    PARTIAL_SUCCESS（部分成功不冒充完全成功）；failed →
    FAILED。is_rerun / incremental_carry 由已落字的同 asof
    先行轮与 sync.carried 实数派生（派生口径留痕于此）。
    幂等：已迁入的 legacy_run_id 跳过。"""
    done = {r["legacy_run_id"] for r in conn.execute(
        "SELECT legacy_run_id FROM trial_run_records"
        " WHERE legacy_run_id IS NOT NULL")}
    migrated = 0
    seen_asof = set()
    for row in conn.execute(
            "SELECT * FROM trial_runs ORDER BY run_id"):
        rid = int(row["run_id"])
        summary = _parse_or_empty(row["summary_json"])
        asof = summary.get("asof_date") or row["asof_date"]
        if rid in done:
            if asof:
                seen_asof.add(asof)
            continue
        counts = summary.get("counts") or {}
        briefs = summary.get("briefs") or {}
        failures = summary.get("failures") or []
        sync = summary.get("sync") or {}
        carried = sync.get("carried") or {}
        if row["status"] == "failed":
            status = "FAILED"
            failure_class = "RUNNER"
            error_summary = row["error"]
            failure_stage = None
        elif failures:
            status = "PARTIAL_SUCCESS"
            failure_class = "DATA_SOURCE" if all(
                f.get("class") in ("BARS_UNAVAILABLE",
                                   "BARS_ERROR")
                for f in failures) else "RUNNER"
            from collections import Counter
            agg = Counter(f.get("class") for f in failures)
            error_summary = "逐候选失败 %d 项：%s" % (
                len(failures),
                ", ".join("%s×%d" % kv for kv in
                          sorted(agg.items())))
            failure_stage = "行情补录/窗口阶段（逐候选）"
        else:
            status = "SUCCESS" if row["status"] == "ok" \
                else "FAILED"
            failure_class = None
            error_summary = row["error"]
            failure_stage = None
        pack_dir = summary.get("pack_dir")
        record_run_detail(conn, {
            "legacy_run_id": rid,
            "trigger": None,
            "status": status,
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_s": _duration_s(row["started_at"],
                                      row["finished_at"]),
            "asof_date": asof,
            "events_today": counts.get("events_today"),
            "new_candidates": counts.get("new_candidates"),
            "updated_candidates": counts.get(
                "updated_candidates"),
            "bars_covered": summary.get("bars_ok"),
            "bars_failed": len(failures) if summary else None,
            "dossiers_generated": None,
            "briefs_ready": counts.get(
                "briefs_ready", briefs.get("ready")),
            "briefs_pending_evidence": counts.get(
                "briefs_pending_evidence",
                briefs.get("pending_evidence")),
            "failure_stage": failure_stage,
            "error_summary": error_summary,
            "failure_class": failure_class,
            "is_rerun": 1 if asof and asof in seen_asof
            else (0 if asof else None),
            "incremental_carry": (
                1 if any(v for v in carried.values()) else 0)
            if sync else None,
            "carry_detail_json": json.dumps(
                sync, ensure_ascii=False) if sync else None,
            "artifact_version": (
                pack_dir.rstrip("/").rsplit("/", 1)[-1]
                if pack_dir else None),
            "env_json": None,
            "exit_code": None,
            "log_path": None,
        })
        migrated += 1
        if asof:
            seen_asof.add(asof)
    return migrated


def _parse_or_empty(text) -> dict:
    try:
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


# ------------------------------------------------------------------
# P4 每日摘要历史（追加写、历史保留、永不覆盖）
# ------------------------------------------------------------------

def append_summary_history(conn, run_date, legacy_run_id,
                           asof_date, payload: dict) -> bool:
    cur = conn.execute(
        "INSERT OR IGNORE INTO trial_summary_history"
        " (run_date, legacy_run_id, asof_date, payload_json,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        (run_date, legacy_run_id, asof_date,
         json.dumps(payload, ensure_ascii=False), now_iso()))
    conn.commit()
    return cur.rowcount > 0


def summary_history(conn) -> list:
    out = []
    for r in conn.execute(
            "SELECT * FROM trial_summary_history"
            " ORDER BY run_date, id"):
        d = dict(r)
        d["payload"] = _parse_or_empty(d.pop("payload_json"))
        out.append(d)
    return out
