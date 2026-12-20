# -*- coding: utf-8 -*-
"""CLOUD-DATA-03 数据交付（隔离开发，B轨）+ F-1 修复批
（J-FIX-1/2/9/10，基线 ebaf93b，审计 CLOUD-DATA-04 B轨裁定）。

职责：
1. 正式池一致性快照：源库只读打开，经 SQLite Backup API 先
   生成镜像，再**从镜像本身**派生计数、内容摘要与时间口径
   （J-FIX-1：元数据永远描述镜像，不描述源库的先行瞬间；
   并发写下不再因先行读数与镜像不一致而必失败）。附 SHA256
   与元数据，交付前完整性校验，不符判 INVALID 拒绝交付。
2. 内容级指纹（J-FIX-1）：对全部用户表按主键序流式取行、
   逐行规范化序列化（类型标签 + 长度前缀）喂入 SHA256，
   得每表摘要与总摘要存入 meta 的 content_digest；计数不变
   的内容修改必然改变摘要，不再漏检。state_fingerprint
   （计数拼串）保留但降为快速预检字段，不再作状态身份依据。
3. 试用工作副本生成器：pool_work.db 只从快照（不直接读正式
   池原件）经 Backup API 生成；trial.db 只经
   market_first.terminal.store.connect() 既有路径创建，已
   存在时绝不覆盖（试用侧决策/追踪是状态数据，不是派生
   副本）。
4. 失败契约（J-FIX-2）：生成全程先落临时文件、校验通过才
   原子替换；轮换段（两次 os.replace）亦在契约内——异常时
   以 prev 自动复位 target（pool_work.db 不停在缺失中间
   态）、落 failures.jsonl、返回 FAILED 不穿出；失败记录本
   身写入失败时降级写 stderr，绝不二次穿出。
5. 孤儿清扫（J-FIX-9）：入口清扫本工具命名模式的过期临时
   文件（*.tmp-<pid> 及 -journal/-wal/-shm，pid 不存活才
   清），清扫动作落 failures.jsonl 可查。
6. verify 绑定（J-FIX-10）：校验 meta 的 version 与文件名
   一致、复算 content_digest 与 max_discovered_at；meta 不
   可解析判 INVALID 并在枚举既有快照时落记录，不再静默
   跳过。

路径纪律：本模块没有任何生产路径默认值。源库、快照目录、
运行时目录全部由调用方（CLI 参数 / 环境变量 / 测试）注入。

最后一公里隔离实施（2026-12-05，用户 R7 裁定 (ii) 后续批）：
7. provenance 升 v2（《数据资产交付设计-最后一公里》§四
   增补 7 组字段）：快照内容摘要总值/文件大小、副本自身
   计数与大小、trial 展品组（文件/SHA/生成时刻/最近运行
   时刻/大小）、delivery_id/bundle_version/prev 版本、
   generator_build、meta 文件名互引。v1 的 10 字段与语义
   全部保留（字段只增不改），消费侧（datastate）同步接受
   v1/v2 双版本读出，v1 文件缺 v2 字段由消费侧如实标注、
   不补造。F-2 接口对照表（v1）自此由 v2 契约 supersede，
   变更点在实施文档单列。
8. trial 展品（trial_exhibit.db）：generate_work_copies 在
   写 provenance 前，把活 trial.db 经 Backup API 冻结为
   展品（只读源库），provenance 的 trial 组字段锚定的就是
   展品文件——交付 bundle 以展品字节原样落 trial.db 标准
   名，消费侧可逐字节验 SHA。展品生成失败按既有失败契约
   返回 FAILED、不写 provenance。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

TOOL_VERSION = "cloud-data-delivery-1.1"

# provenance.json 格式版本：v1 = F-2/J-FIX-3 接口对照表 10
# 字段；v2 = 最后一公里设计 §四增补（见模块文档第 7 条）。
# 消费侧（datastate）接受 v1 与 v2 双版本：v2 只增字段、
# v1 字段语义不变；读 v1 文件时 v2 字段缺失由消费侧如实
# 标注。格式再变更必须升此值并同步实施文档契约表。
PROVENANCE_VERSION = 2

COUNT_TABLES = ("candidates", "discovery_events")

_VERSION_DB_RE = re.compile(r"pool_snapshot_v(\d+)\.db$")
_VERSION_META_RE = re.compile(r"pool_snapshot_v(\d+)\.meta\.json$")
_TMP_ORPHAN_RE = re.compile(r"\.tmp-(\d+)(?:-(?:journal|wal|shm))?$")


class DeliveryError(Exception):
    """交付失败基类：message 即落记录的原因。"""


class _LockBusy(Exception):
    """交付目录锁被同工具另一进程持有。"""


class _DirLock:
    """目录级 flock（非阻塞），实现模式同 terminal.resguard
    的 _RuntimeLock，但锁文件为本工具的 delivery.lock，
    与运行器的 runner.lock 互不干扰。"""

    def __init__(self, lock_path: Path):
        self._path = lock_path
        self._fh = None

    def acquire(self):
        import fcntl
        self._fh = open(self._path, "a+")
        try:
            fcntl.flock(self._fh.fileno(),
                        fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            self._fh.close()
            self._fh = None
            raise _LockBusy(str(self._path)) from e
        return self

    def release(self):
        if self._fh is None:
            return
        import fcntl
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None


_RUNNER_ARTIFACTS = ("runner.lock", "_pool_snapshot.db")
_OWNER_MARKER = "delivery_owner.json"


def _runner_runtime_dir() -> Path:
    """试用运行器的 runtime 目录（无副作用解析，不 mkdir）：
    与 terminal.paths.runtime_dir 同口径。"""
    env = os.environ.get("MF_TRIAL_RUNTIME")
    if env:
        return Path(env).resolve()
    from market_first.terminal import paths as _paths
    return (_paths.REPO_ROOT / "trial_runtime").resolve()


def _ownership_refusal(runtime_dir: Path):
    """单写者目录归属校验（J-FIX-7）：返回拒绝原因或 None。

    交付侧受支持的目标目录为专用交付目录。目标与运行器
    runtime 目录相同、含运行器归属工件、或归属标记为外来
    工具（含不可解析）时拒绝——防止两写者同写 pool_work.db
    与 pool_work_prev.db 互相破坏（联合必查 6 实证）。
    """
    target = Path(runtime_dir).resolve()
    if target == _runner_runtime_dir():
        return ("目标目录即试用运行器 runtime 目录（%s），"
                "交付侧拒绝共用" % target)
    for name in _RUNNER_ARTIFACTS:
        if (target / name).exists():
            return ("目标目录含运行器归属工件 %s，"
                    "交付侧拒绝共用" % name)
    marker = target / _OWNER_MARKER
    if marker.exists():
        try:
            tool = json.loads(
                marker.read_text(encoding="utf-8")).get("tool")
        except Exception:  # noqa: BLE001 - 不可解析按外来处理
            tool = None
        if tool != TOOL_VERSION:
            return ("目标目录归属标记为外来工具（%r），"
                    "交付侧拒绝接管" % (tool,))
    return None


def _write_owner_marker(runtime_dir: Path) -> Path:
    """成功生成后落归属标记（原子落位）。"""
    marker = runtime_dir / _OWNER_MARKER
    tmp = runtime_dir / ("%s.tmp-%d" % (_OWNER_MARKER, os.getpid()))
    payload = {"tool": TOOL_VERSION, "tool_version": TOOL_VERSION,
               "updated_at": now_iso()}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, marker)
    return marker


class SourceMissing(DeliveryError):
    pass


class SourceInvalid(DeliveryError):
    pass


class SnapshotInvalid(DeliveryError):
    pass


def now_iso() -> str:
    """服务器时间（UTC），不用调用方声称的时间。"""
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def record_failure(log_path: Path, stage: str, reason: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": now_iso(), "stage": stage, "reason": str(reason),
            "tool": TOOL_VERSION}
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def record_failure_safe(log_path: Path, stage: str, reason: str) -> bool:
    """失败记录的 fail-safe 变体（J-FIX-2）：记录本身写入失败
    （目录不可写等）时降级写 stderr 并返回 False，绝不让
    「记录失败」再抛异常穿出失败处理路径。"""
    try:
        record_failure(log_path, stage, reason)
        return True
    except OSError as e:
        print("警告：失败记录写入失败（%s）：stage=%s reason=%s；"
              "原始落记错误：%s" % (log_path, stage, reason, e),
              file=sys.stderr)
        return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def sweep_orphans(directory: Path) -> list:
    """清扫本工具命名模式的过期临时文件（J-FIX-9）。

    匹配 *.tmp-<pid>（及 -journal/-wal/-shm 后缀）；pid 为
    本进程或仍存活的进程则保留（可能是并发运行中的临时
    文件），pid 不存活才删除。返回被清扫的文件名清单。"""
    removed = []
    if not directory.exists():
        return removed
    for p in sorted(directory.iterdir()):
        if not p.is_file():
            continue
        m = _TMP_ORPHAN_RE.search(p.name)
        if not m:
            continue
        pid = int(m.group(1))
        if pid == os.getpid() or _pid_alive(pid):
            continue
        try:
            p.unlink()
            removed.append(p.name)
        except OSError:
            continue
    return removed


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def pool_counts(conn: sqlite3.Connection) -> dict:
    """正式池关键计数口径：candidates 行数、discovery_events
    行数、max(created_at)。表不存在即抛 sqlite3.Error。"""
    cand = conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    ev = conn.execute(
        "SELECT COUNT(*), MAX(created_at) FROM discovery_events"
    ).fetchone()
    return {"candidates": int(cand), "discovery_events": int(ev[0]),
            "max_created_at": ev[1]}


def pool_discovered_max(conn: sqlite3.Connection):
    """max(discovered_at)：与 max(created_at) 并列的时间口径
    （J-FIX-1 附注，消 X-1 时间口径双基）。源表无
    discovered_at 列时返回 None（口径缺失如实落字）。"""
    cols = [r[1] for r in conn.execute(
        "PRAGMA table_info(discovery_events)")]
    if "discovered_at" not in cols:
        return None
    return conn.execute(
        "SELECT MAX(discovered_at) FROM discovery_events"
    ).fetchone()[0]


def state_fingerprint(counts: dict) -> str:
    """计数指纹（快速预检字段）：三项计数拼串。自 J-FIX-1 起
    降为预检用途，状态身份的最终依据是 content_digest——
    计数不变的内容修改不改变本指纹，但必改变内容摘要。"""
    return "%s|%s|%s" % (counts["candidates"],
                         counts["discovery_events"],
                         counts["max_created_at"])


def _q(name: str) -> str:
    return '"%s"' % name.replace('"', '""')


def _encode_value(v) -> bytes:
    """规范化序列化单个字段值：类型标签 + 长度前缀 + 载荷，
    避免分隔符歧义（审计裁定的内容摘要序列化口径）。"""
    if v is None:
        return b"N" + (0).to_bytes(8, "big")
    if isinstance(v, int):
        payload = str(v).encode("utf-8")
        tag = b"I"
    elif isinstance(v, float):
        payload = repr(v).encode("utf-8")
        tag = b"F"
    elif isinstance(v, str):
        payload = v.encode("utf-8")
        tag = b"S"
    elif isinstance(v, (bytes, bytearray, memoryview)):
        payload = bytes(v)
        tag = b"B"
    else:
        payload = str(v).encode("utf-8")
        tag = b"S"
    return tag + len(payload).to_bytes(8, "big") + payload


def _table_digest(conn: sqlite3.Connection, table: str) -> str:
    info = conn.execute("PRAGMA table_info(%s)" % _q(table)).fetchall()
    col_names = [r[1] for r in info]
    pk_cols = [name for _, name in sorted(
        (r[5], r[1]) for r in info if r[5] and r[5] > 0)]
    h = hashlib.sha256()
    header = ("%s|%s" % (table, ",".join(col_names))).encode("utf-8")
    h.update(len(header).to_bytes(8, "big"))
    h.update(header)
    order = ", ".join(_q(c) for c in pk_cols) if pk_cols else "rowid"
    cur = conn.execute("SELECT * FROM %s ORDER BY %s"
                       % (_q(table), order))
    for row in cur:
        rb = b"".join(_encode_value(v) for v in row)
        h.update(len(rb).to_bytes(8, "big"))
        h.update(rb)
    return h.hexdigest()


def content_digest(conn: sqlite3.Connection) -> dict:
    """内容级指纹（J-FIX-1，按审计裁定）：对连接所指库的
    全部用户表，按主键序流式取行、逐行规范化序列化喂入
    SHA256，得每表摘要与总摘要。必须在 Backup 镜像上调用
    （一致性视图），禁止对活库文件直接算文件 SHA 替代。"""
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    per_table = {}
    for t in tables:
        per_table[t] = _table_digest(conn, t)
    h = hashlib.sha256()
    for t in tables:
        b = ("%s=%s" % (t, per_table[t])).encode("utf-8")
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
    return {"total": h.hexdigest(), "tables": per_table}


def _integrity_ok(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return row is not None and row[0] == "ok"
    except sqlite3.Error:
        return False


def _do_backup(src: sqlite3.Connection, dst: sqlite3.Connection,
               progress=None) -> None:
    if progress is None:
        src.backup(dst)
    else:
        src.backup(dst, pages=1, progress=progress)


def _version_from_name(path: Path):
    m = _VERSION_DB_RE.search(path.name) or \
        _VERSION_META_RE.search(path.name)
    return int(m.group(1)) if m else None


def verify_snapshot(snapshot_path, meta_path=None) -> dict:
    """完整性校验：文件存在、SHA256 与元数据一致、文件大小
    一致、integrity_check=ok、复算计数与元数据一致、复算
    content_digest 与元数据一致、max_discovered_at 一致、
    version 与文件名绑定一致（J-FIX-10）。
    任一不符 → INVALID + 原因清单，调用方必须拒绝交付。"""
    snapshot_path = Path(snapshot_path)
    if meta_path is None:
        name = snapshot_path.name
        meta_name = (name[:-3] + ".meta.json") if name.endswith(".db") \
            else (name + ".meta.json")
        meta_path = snapshot_path.with_name(meta_name)
    meta_path = Path(meta_path)
    reasons = []
    if not snapshot_path.exists():
        return {"status": "INVALID", "reasons": ["快照文件不存在"],
                "counts": None}
    if not meta_path.exists():
        return {"status": "INVALID", "reasons": ["元数据文件不存在"],
                "counts": None}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"status": "INVALID",
                "reasons": ["元数据不可解析：%s" % e], "counts": None}
    # J-FIX-10：version 与文件名绑定（meta 文件名优先，db
    # 文件名可解析时一并核对；tmp 态 db 名不可解析则跳过）
    for p in (meta_path, snapshot_path):
        v_name = _version_from_name(p)
        if v_name is not None and v_name != meta.get("version"):
            reasons.append(
                "version 与文件名不一致：meta version=%s，"
                "%s 蕴含 v%d" % (meta.get("version"), p.name, v_name))
    if sha256_file(snapshot_path) != meta.get("sha256"):
        reasons.append("SHA256 与元数据不符")
    if snapshot_path.stat().st_size != meta.get("file_size"):
        reasons.append("文件大小与元数据不符")
    counts = None
    digest = None
    discovered = None
    try:
        conn = _open_ro(snapshot_path)
        try:
            if not _integrity_ok(conn):
                reasons.append("integrity_check 非 ok")
            counts = pool_counts(conn)
            discovered = pool_discovered_max(conn)
            digest = content_digest(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        reasons.append("快照无法按正式池口径打开：%s" % e)
    if counts is not None and counts != meta.get("source_counts"):
        reasons.append("复算计数与元数据不符：%s vs %s"
                       % (counts, meta.get("source_counts")))
    if digest is not None:
        if "content_digest" not in meta:
            reasons.append("元数据缺 content_digest（旧口径快照，"
                           "拒绝按新口径交付）")
        elif digest != meta.get("content_digest"):
            reasons.append("复算 content_digest 与元数据不符")
    if counts is not None:
        if "max_discovered_at" not in meta:
            reasons.append("元数据缺 max_discovered_at（旧口径"
                           "快照，拒绝按新口径交付）")
        elif discovered != meta.get("max_discovered_at"):
            reasons.append("复算 max_discovered_at 与元数据不符："
                           "%s vs %s"
                           % (discovered, meta.get("max_discovered_at")))
    return {"status": "INVALID" if reasons else "VALID",
            "reasons": reasons, "counts": counts, "meta": meta}


def _existing_snapshots(out_dir: Path, fail_log: Path = None):
    """枚举既有快照元数据。J-FIX-10：不可解析的 meta 不再
    静默跳过——给出 fail_log 时落一条可查记录。"""
    out = []
    for meta in sorted(out_dir.glob("pool_snapshot_v*.meta.json")):
        try:
            out.append((meta, json.loads(
                meta.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as e:
            if fail_log is not None:
                record_failure_safe(
                    fail_log, "snapshot",
                    "元数据不可解析，已跳过：%s（%s）" % (meta.name, e))
            continue
    return out


def _max_existing_version(out_dir: Path) -> int:
    """版本序列以磁盘文件名为准（J-FIX-10）：meta 内容里的
    version 被篡改也不能污染版本序列。"""
    mx = 0
    for p in out_dir.glob("pool_snapshot_v*"):
        v = _version_from_name(p)
        if v is not None and v > mx:
            mx = v
    return mx


def create_snapshot(src_db, out_dir, *, backup_progress=None) -> dict:
    """生成正式池一致性快照（J-FIX-1 重构）。

    流程：源库只读打开 → Backup API 先生成 tmp 镜像 →
    **从镜像派生**计数 / content_digest / 双时间口径 →
    与既有 VALID 快照的内容摘要比对：相同则删 tmp、返回
    IDEMPOTENT_HIT；不同则写元数据（全部字段来自镜像）、
    校验、原子就位、版本递增（版本号 = 磁盘文件名最大
    版本 + 1），旧版本保留供回滚。
    幂等口径（显式写明）：状态身份以 content_digest 为准；
    state_fingerprint 仅作预检字段随元数据保留。
    """
    src_db = Path(src_db)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fail_log = out_dir / "failures.jsonl"
    swept = sweep_orphans(out_dir)
    if swept:
        record_failure_safe(fail_log, "sweep",
                            "清扫孤儿临时文件：%s" % swept)
    if not src_db.exists():
        record_failure_safe(fail_log, "snapshot",
                            "源库不存在：%s" % src_db)
        raise SourceMissing("源库不存在：%s" % src_db)
    tmp = out_dir / ("pool_snapshot.db.tmp-%d" % os.getpid())
    src = None
    try:
        src = _open_ro(src_db)
        dst = sqlite3.connect(str(tmp))
        try:
            _do_backup(src, dst, backup_progress)
        finally:
            dst.close()
    except sqlite3.Error as e:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "snapshot",
                            "源库 Backup 失败（源不可读）：%s" % e)
        raise SourceInvalid("源库 Backup 失败（源不可读）：%s" % e)
    except Exception as e:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "snapshot",
                            "Backup 生成失败：%s" % e)
        raise DeliveryError("Backup 生成失败：%s" % e)
    finally:
        if src is not None:
            src.close()
    # 自此只信镜像：计数、摘要、时间口径全部从 tmp 派生
    try:
        img = _open_ro(tmp)
        try:
            if not _integrity_ok(img):
                raise SourceInvalid("源库镜像 integrity_check 非 ok")
            counts = pool_counts(img)
            discovered = pool_discovered_max(img)
            digest = content_digest(img)
        finally:
            img.close()
    except SourceInvalid:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "snapshot", "源库完整性校验失败")
        raise
    except sqlite3.Error as e:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "snapshot",
                            "镜像打开/计数失败：%s" % e)
        raise SourceInvalid("镜像打开/计数失败：%s" % e)
    if counts["candidates"] == 0 or counts["discovery_events"] == 0:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "snapshot",
                            "源库计数为零，拒绝以空库交付：%s" % counts)
        raise SourceInvalid("源库计数为零，拒绝以空库交付：%s" % counts)
    fp = state_fingerprint(counts)
    existing = _existing_snapshots(out_dir, fail_log)
    for meta_path, meta in existing:
        v_name = _version_from_name(meta_path)
        if v_name is None:
            continue
        snap = out_dir / ("pool_snapshot_v%d.db" % v_name)
        chk = verify_snapshot(snap, meta_path)
        if chk["status"] == "VALID" and \
                meta.get("content_digest") == digest:
            if tmp.exists():
                tmp.unlink()
            return {"status": "IDEMPOTENT_HIT",
                    "version": v_name,
                    "snapshot": str(snap), "meta": str(meta_path),
                    "sha256": meta["sha256"], "counts": counts,
                    "content_digest": digest["total"]}
    version = _max_existing_version(out_dir) + 1
    final = out_dir / ("pool_snapshot_v%d.db" % version)
    meta_final = out_dir / ("pool_snapshot_v%d.meta.json" % version)
    meta_tmp_path = _write_meta(tmp, meta_final, src_db, counts,
                                discovered, digest, fp, version)
    v = verify_snapshot(tmp, meta_tmp_path)
    if v["status"] != "VALID":
        if tmp.exists():
            tmp.unlink()
        if meta_final.exists():
            meta_final.unlink()
        record_failure_safe(fail_log, "snapshot",
                            "生成后校验不符：%s" % v["reasons"])
        raise SnapshotInvalid("生成后校验不符：%s" % v["reasons"])
    os.replace(tmp, final)
    meta = json.loads(meta_final.read_text(encoding="utf-8"))
    return {"status": "CREATED", "version": version,
            "snapshot": str(final), "meta": str(meta_final),
            "sha256": meta["sha256"], "counts": counts,
            "content_digest": digest["total"]}


def _write_meta(snap_path: Path, meta_path: Path, src_db: Path,
                counts: dict, discovered, digest: dict,
                fp: str, version: int) -> Path:
    meta = {
        "tool": TOOL_VERSION,
        "version": version,
        "source_path": str(src_db),
        "generated_at": now_iso(),
        "source_counts": counts,
        "max_discovered_at": discovered,
        "content_digest": digest,
        "state_fingerprint": fp,
        "file_size": snap_path.stat().st_size,
        "sha256": sha256_file(snap_path),
    }
    tmp = meta_path.with_suffix(".json.tmp-%d" % os.getpid())
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, meta_path)
    return meta_path


def _prev_provenance_version(runtime_dir: Path):
    """读既有 provenance.json 的 snapshot_version（供 v2 的
    prev_snapshot_version 回退链锚）。不存在/不可解析/类型
    不符一律返回 None（如实无前代，不补造）。"""
    p = runtime_dir / "provenance.json"
    if not p.exists():
        return None
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    v = old.get("snapshot_version") if isinstance(old, dict) \
        else None
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def _make_trial_exhibit(runtime_dir: Path, trial_path: Path) -> dict:
    """把活 trial.db 经 Backup API 冻结为 trial_exhibit.db
    （交付展品，与活库解耦；源库只读打开）。展品校验：
    trial_runs 表在位。返回 provenance trial 组字段取值：
    file/sha256/generated_at（展品冻结时刻，服务器时间）/
    latest_run_at（trial_runs.started_at 最大值，无运行
    记录为 None）/file_size。失败抛 DeliveryError/sqlite3
    .Error，由调用方按失败契约处置。"""
    tmp = runtime_dir / ("trial_exhibit.db.tmp-%d" % os.getpid())
    src = _open_ro(trial_path)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            _do_backup(src, dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        conn = _open_ro(tmp)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE"
                " type='table' AND name='trial_runs'").fetchone()
            if not (row and row[0] == 1):
                raise DeliveryError("展品冻结后 trial_runs 表"
                                    "不在位")
            latest = conn.execute(
                "SELECT MAX(started_at) FROM trial_runs"
            ).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    final = runtime_dir / "trial_exhibit.db"
    os.replace(tmp, final)
    return {"file": "trial_exhibit.db",
            "sha256": sha256_file(final),
            "generated_at": now_iso(),
            "latest_run_at": latest,
            "file_size": final.stat().st_size}


# 模型交易库展品的必需表（与 terminal.datastate
# ._MODEL_TABLES 同口径；本模块不反向依赖呈现层，落字对齐）
_MODEL_REQUIRED_TABLES = ("fills", "positions", "paper_orders",
                          "daily_report")


def _make_model_exhibit(runtime_dir: Path, model_src: Path) -> dict:
    """把模型交易库源（生产模型账本 db/sim.db）经 Backup
    API 冻结为 model_exhibit.db（交付展品，与活库解耦；
    源库只读打开、绝不写入，冻结不改变源库指纹）。冻结
    后对展品施加 modeltrading migrate（幂等：补齐模型交易
    表/列，与 modeltrading.db.init_trial_db 的播种口径
    一致），再校验必需表在位与 integrity，并计算
    data_asof（daily_report 最大日期、回退 fills 最大
    日期，与 datastate.assess_model_db 同口径）。返回
    provenance model 组字段取值：file/sha256/generated_at
    （展品冻结时刻，服务器时间）/data_asof/file_size。
    失败抛 DeliveryError/sqlite3.Error，由调用方按失败
    契约处置。"""
    model_src = Path(model_src)
    if not model_src.exists():
        raise DeliveryError("模型交易库源不存在：%s" % model_src)
    tmp = runtime_dir / ("model_exhibit.db.tmp-%d" % os.getpid())
    src = _open_ro(model_src)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            _do_backup(src, dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        from market_first.modeltrading import db as mt_db
        conn = sqlite3.connect(str(tmp))
        try:
            mt_db.migrate(conn)
        finally:
            conn.close()
        conn = _open_ro(tmp)
        try:
            if not _integrity_ok(conn):
                raise DeliveryError("模型展品 integrity_check "
                                    "非 ok")
            have = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE"
                " type='table'")}
            missing = [t for t in _MODEL_REQUIRED_TABLES
                       if t not in have]
            if missing:
                raise DeliveryError("模型展品必需表缺失：%s"
                                    % ", ".join(missing))
            data_asof = conn.execute(
                "SELECT MAX(date) FROM daily_report"
            ).fetchone()[0]
            if data_asof is None:
                data_asof = conn.execute(
                    "SELECT MAX(date) FROM fills").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    final = runtime_dir / "model_exhibit.db"
    os.replace(tmp, final)
    return {"file": "model_exhibit.db",
            "sha256": sha256_file(final),
            "generated_at": now_iso(),
            "data_asof": data_asof,
            "file_size": final.stat().st_size}


def _write_provenance(runtime_dir: Path, meta: dict,
                      meta_path: Path, snapshot_path: Path,
                      target: Path, *,
                      pool_work_counts: dict = None,
                      trial_info: dict = None,
                      model_info: dict = None,
                      generator_build: str = None,
                      delivery_id: str = None,
                      prev_snapshot_version=None) -> Path:
    """落 provenance.json（v2；v1 身份字段语义不变）。

    v1 字段：身份三项（snapshot_version / snapshot_generated_at
    / snapshot_sha256）取自快照 meta 原值，pool_work_sha256 对
    已落位的 pool_work.db 计算，workcopy_generated_at 为本次
    工作副本生成时刻（与快照生成时刻严格区分）。
    v2 增补（设计 §四）：snapshot_content_digest_total /
    snapshot_file_size / snapshot_meta_file（与 meta 双工件互
    引）、pool_work_file_size / pool_work_counts（副本自身口
    径，消费侧可独立复算比对）、trial 组（展品 file/sha256/
    generated_at/latest_run_at/file_size；无展品信息时整组
    落 None 如实缺失）、delivery_id / bundle_version（= 快照
    版本，代际标识）/ prev_snapshot_version（回退链锚）、
    generator_build（生成时代码 HEAD，调用方未注入落
    None）。临时文件 + os.replace 原子落位（与 _write_meta
    同纪律）。"""
    prov = {
        "provenance_version": PROVENANCE_VERSION,
        "tool": TOOL_VERSION,
        "snapshot_version": meta["version"],
        "snapshot_generated_at": meta["generated_at"],
        "snapshot_sha256": meta["sha256"],
        "snapshot_file": snapshot_path.name,
        "source_path": meta["source_path"],
        "source_counts": meta["source_counts"],
        "pool_work_sha256": sha256_file(target),
        "workcopy_generated_at": now_iso(),
        # ---- v2 增补（只增不改） ----
        "snapshot_content_digest_total":
            (meta.get("content_digest") or {}).get("total"),
        "snapshot_file_size": meta.get("file_size"),
        "snapshot_meta_file": Path(meta_path).name,
        "pool_work_file_size": target.stat().st_size,
        "pool_work_counts": pool_work_counts,
        "trial_file": (trial_info or {}).get("file"),
        "trial_sha256": (trial_info or {}).get("sha256"),
        "trial_generated_at": (trial_info or {}).get(
            "generated_at"),
        "trial_latest_run_at": (trial_info or {}).get(
            "latest_run_at"),
        "trial_file_size": (trial_info or {}).get("file_size"),
        # ---- model 组（模型交易库展品；只增不改，无展品
        # 信息时整组落 None 如实缺失，口径同 trial 组） ----
        "model_file": (model_info or {}).get("file"),
        "model_sha256": (model_info or {}).get("sha256"),
        "model_generated_at": (model_info or {}).get(
            "generated_at"),
        "model_data_asof": (model_info or {}).get("data_asof"),
        "model_file_size": (model_info or {}).get("file_size"),
        "delivery_id": delivery_id,
        "bundle_version": meta["version"],
        "prev_snapshot_version": prev_snapshot_version,
        "generator_build": generator_build,
    }
    final = runtime_dir / "provenance.json"
    tmp = runtime_dir / ("provenance.json.tmp-%d" % os.getpid())
    tmp.write_text(json.dumps(prov, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, final)
    return final


def _verify_db_counts(path: Path, expected: dict) -> None:
    conn = _open_ro(path)
    try:
        if not _integrity_ok(conn):
            raise SnapshotInvalid("副本 integrity_check 非 ok：%s" % path)
        got = pool_counts(conn)
    finally:
        conn.close()
    if got != expected:
        raise SnapshotInvalid("副本计数不符：%s vs %s" % (got, expected))


def generate_work_copies(snapshot_path, meta_path, runtime_dir, *,
                         backup_progress=None,
                         allow_shared_runtime=False,
                         generator_build=None,
                         model_source=None) -> dict:
    """从快照生成试用工作副本（pool_work.db + trial.db）。

    - 快照先验：INVALID 直接拒绝，旧副本分毫不动。
    - pool_work.db：临时文件生成 → 计数校验 → 原子替换；旧份
      轮换为 pool_work_prev.db 保留（回滚源）。轮换段在失败
      契约内（J-FIX-2）：异常时以 prev 自动复位 target、
      落记录、返回 FAILED，异常不穿出。
    - trial.db：不存在才经 store.connect() 创建；已存在只验
      schema 在位，绝不覆盖（内含试用侧状态数据）。
    - 模型交易库（可选）：调用方注入 model_source（生产
      模型账本路径，本函数不设默认）时，在写 provenance
      前把该库只读冻结为 model_exhibit.db 展品并落
      provenance model 组；未注入时 model 组整组为 None、
      本代不含模型库。冻结失败按失败契约返回 FAILED、
      不写 provenance。
    - 任一步失败：清理临时文件、保留上一份有效副本、落
      failures.jsonl（记录本身失败则降级 stderr），返回
      FAILED（不抛给页面层崩溃）。
    - 身份贯穿（F-2/J-FIX-3 + v2）：整体返回 OK 后才在 runtime
      目录落 provenance.json（v2：快照身份 + 工作副本文件
      SHA/计数/内容摘要锚 + trial 展品组 + 代际与代码锚）；
      写 provenance 前先把活 trial.db 冻结为 trial_exhibit
      .db 展品（v2 trial 组锚定的即展品文件）。任一步
      FAILED 不写新工件，旧工件与旧副本保持同批一致；
      provenance 写出本身失败同样返回 FAILED 并落记录（此时
      pool_work.db 已落位，与旧 provenance 的不一致由消费侧
      SHA 复算检出，不静默）。generator_build 为生成时代码
      HEAD（调用方注入，未注入落 None 如实缺失）。
    - 单写者（J-FIX-7）：入口先做目录归属校验——目标目录与
      运行器 runtime 目录相同、含运行器归属工件或归属标记
      为外来工具时抛 DeliveryError 拒绝（目标目录零写入，
      拒绝经 CLI stderr/退出码留痕）；显式
      allow_shared_runtime=True 时放行并在 failures.jsonl
      留痕。生成全程持 delivery.lock（非阻塞，拿不到锁
      返回 FAILED 不写入）；成功后落 delivery_owner.json
      归属标记，落位失败按工件失败口径返回 FAILED。
    """
    runtime_dir = Path(runtime_dir)
    refusal = _ownership_refusal(runtime_dir)
    if refusal is not None and not allow_shared_runtime:
        raise DeliveryError(refusal)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    fail_log = runtime_dir / "failures.jsonl"
    if refusal is not None and allow_shared_runtime:
        record_failure_safe(
            fail_log, "ownership",
            "显式 allow_shared_runtime 放行共用目录：%s" % refusal)
    lock = _DirLock(runtime_dir / "delivery.lock")
    try:
        lock.acquire()
    except _LockBusy:
        record_failure_safe(
            fail_log, "workcopy",
            "交付目录锁被占用（delivery.lock），同工具并发拒绝")
        return {"pool_work": None, "trial_db": None,
                "status": "FAILED",
                "reason": "交付目录锁被占用，同工具并发拒绝"}
    try:
        result = _generate_work_copies_impl(
            snapshot_path, meta_path, runtime_dir,
            backup_progress=backup_progress,
            generator_build=generator_build,
            model_source=model_source)
    finally:
        lock.release()
    if result.get("status") == "OK":
        try:
            _write_owner_marker(runtime_dir)
        except Exception as e:
            if (runtime_dir / ("%s.tmp-%d" % (_OWNER_MARKER,
                                              os.getpid()))).exists():
                (runtime_dir / ("%s.tmp-%d" % (_OWNER_MARKER,
                                               os.getpid()))).unlink()
            record_failure_safe(
                fail_log, "workcopy",
                "delivery_owner.json 落位失败：%s" % e)
            result = dict(result)
            result["status"] = "FAILED"
            result["reason"] = "delivery_owner.json 落位失败：%s" % e
    return result


def _generate_work_copies_impl(snapshot_path, meta_path, runtime_dir,
                               *, backup_progress=None,
                               generator_build=None,
                               model_source=None) -> dict:
    """generate_work_copies 的生成本体（归属校验与目录锁由
    wrapper 负责，本函数在锁内执行）。"""
    from market_first.terminal import store
    snapshot_path = Path(snapshot_path)
    meta_path = Path(meta_path)
    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    fail_log = runtime_dir / "failures.jsonl"
    swept = sweep_orphans(runtime_dir)
    if swept:
        record_failure_safe(fail_log, "sweep",
                            "清扫孤儿临时文件：%s" % swept)
    result = {"pool_work": None, "trial_db": None}
    v = verify_snapshot(snapshot_path, meta_path)
    if v["status"] != "VALID":
        record_failure_safe(fail_log, "workcopy",
                            "快照校验 INVALID，拒绝生成：%s"
                            % v["reasons"])
        result["status"] = "FAILED"
        result["reason"] = "快照校验 INVALID：%s" % v["reasons"]
        return result
    expected = v["meta"]["source_counts"]
    target = runtime_dir / "pool_work.db"
    prev = runtime_dir / "pool_work_prev.db"
    tmp = runtime_dir / ("pool_work.db.tmp-%d" % os.getpid())
    try:
        src = _open_ro(snapshot_path)
        try:
            dst = sqlite3.connect(str(tmp))
            try:
                _do_backup(src, dst, backup_progress)
            finally:
                dst.close()
        finally:
            src.close()
        _verify_db_counts(tmp, expected)
    except Exception as e:
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(fail_log, "workcopy",
                            "pool_work 生成失败，旧副本保留：%s" % e)
        result["status"] = "FAILED"
        result["reason"] = "pool_work 生成失败：%s" % e
        return result
    # 轮换段（J-FIX-2）：两次 replace 全部包入失败契约，
    # 异常时先以 prev 自动复位，再落记录、返回 FAILED。
    had_prev = target.exists()
    try:
        if had_prev:
            os.replace(target, prev)
        os.replace(tmp, target)
    except Exception as e:
        reset_ok = target.exists()
        reset_note = "target 原样在位"
        if not reset_ok and prev.exists():
            try:
                os.replace(prev, target)
                reset_ok = target.exists()
                reset_note = "已以 prev 自动复位"
            except Exception as re_:
                reset_note = "自动复位失败：%s" % re_
        if tmp.exists():
            tmp.unlink()
        record_failure_safe(
            fail_log, "workcopy",
            "pool_work 轮换失败（%s）：%s" % (reset_note, e))
        result["status"] = "FAILED"
        result["reason"] = "pool_work 轮换失败（%s）：%s" \
            % (reset_note, e)
        result["pool_work"] = {"status": "PRESERVED" if reset_ok
                               else "MISSING_UNRECOVERED",
                               "path": str(target)}
        return result
    result["pool_work"] = {"status": "REGENERATED" if had_prev
                           else "CREATED",
                           "path": str(target),
                           "prev_retained": had_prev,
                           "counts": expected}
    trial = runtime_dir / "trial.db"
    if trial.exists():
        try:
            conn = _open_ro(trial)
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE"
                    " type='table' AND name='trial_runs'").fetchone()
                ok = row and row[0] == 1
            finally:
                conn.close()
        except sqlite3.Error:
            ok = False
        result["trial_db"] = {"status": "EXISTS_OK" if ok
                              else "EXISTS_INVALID",
                              "path": str(trial)}
        if not ok:
            record_failure_safe(fail_log, "workcopy",
                                "既有 trial.db schema 不在位，"
                                "未覆盖，待人工处置")
            result["status"] = "FAILED"
            result["reason"] = "既有 trial.db schema 不在位"
            return result
    else:
        ttmp = runtime_dir / ("trial.db.tmp-%d" % os.getpid())
        try:
            conn = store.connect(str(ttmp))
            conn.close()
            conn = _open_ro(ttmp)
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE"
                    " type='table' AND name='trial_runs'").fetchone()
                if not (row and row[0] == 1):
                    raise DeliveryError("trial.db 建库后 schema 不在位")
            finally:
                conn.close()
            os.replace(ttmp, trial)
        except Exception as e:
            if ttmp.exists():
                ttmp.unlink()
            record_failure_safe(fail_log, "workcopy",
                                "trial.db 创建失败：%s" % e)
            result["status"] = "FAILED"
            result["reason"] = "trial.db 创建失败：%s" % e
            return result
        result["trial_db"] = {"status": "CREATED", "path": str(trial)}
    # trial 展品冻结（v2 身份链）：活 trial.db 只读 Backup 为
    # trial_exhibit.db；失败按失败契约返回 FAILED、不写
    # provenance（pool_work 已落位，与旧 provenance 的不一致
    # 由消费侧 SHA 复算检出，口径同 provenance 落位失败）。
    try:
        trial_info = _make_trial_exhibit(runtime_dir, trial)
    except Exception as e:
        etmp = runtime_dir / ("trial_exhibit.db.tmp-%d"
                              % os.getpid())
        if etmp.exists():
            etmp.unlink()
        record_failure_safe(fail_log, "workcopy",
                            "trial 展品冻结失败，旧工件保留：%s" % e)
        result["status"] = "FAILED"
        result["reason"] = "trial 展品冻结失败：%s" % e
        return result
    result["trial_exhibit"] = {
        "status": "FROZEN", "path": str(runtime_dir / trial_info["file"]),
        "sha256": trial_info["sha256"],
        "latest_run_at": trial_info["latest_run_at"]}
    # 模型交易库展品冻结（model 组身份链）：仅当调用方注入
    # model_source（生产模型账本路径，本模块不设默认）时
    # 执行；失败按失败契约返回 FAILED、不写 provenance
    # （口径同 trial 展品）。未注入时 provenance model 组
    # 整组落 None，本代 bundle 不含模型库（旧世代行为不变）。
    model_info = None
    if model_source is not None:
        try:
            model_info = _make_model_exhibit(runtime_dir,
                                             model_source)
        except Exception as e:
            mtmp = runtime_dir / ("model_exhibit.db.tmp-%d"
                                  % os.getpid())
            if mtmp.exists():
                mtmp.unlink()
            record_failure_safe(fail_log, "workcopy",
                                "模型展品冻结失败，旧工件保留：%s"
                                % e)
            result["status"] = "FAILED"
            result["reason"] = "模型展品冻结失败：%s" % e
            return result
        result["model_exhibit"] = {
            "status": "FROZEN",
            "path": str(runtime_dir / model_info["file"]),
            "sha256": model_info["sha256"],
            "data_asof": model_info["data_asof"]}
    prev_version = _prev_provenance_version(runtime_dir)
    delivery_id = "d%d-%s-%s" % (
        v["meta"]["version"],
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        uuid.uuid4().hex[:8])
    try:
        prov_path = _write_provenance(
            runtime_dir, v["meta"], meta_path, snapshot_path,
            target, pool_work_counts=expected,
            trial_info=trial_info,
            model_info=model_info,
            generator_build=generator_build,
            delivery_id=delivery_id,
            prev_snapshot_version=prev_version)
    except Exception as e:
        ptmp = runtime_dir / ("provenance.json.tmp-%d" % os.getpid())
        if ptmp.exists():
            ptmp.unlink()
        record_failure(fail_log, "workcopy",
                       "provenance.json 落位失败，旧工件保留：%s" % e)
        result["status"] = "FAILED"
        result["reason"] = "provenance.json 落位失败：%s" % e
        return result
    result["provenance"] = {"status": "WRITTEN",
                            "path": str(prov_path)}
    result["status"] = "OK"
    return result


def rollback_work_db(runtime_dir) -> dict:
    """回滚 pool_work.db 到上一版本（pool_work_prev.db）。

    步骤：验 prev 完整性 → 当前份改名为 pool_work_replaced.db
    留查 → prev 原子改名为 pool_work.db → 复验。prev 不存在
    或不完整即拒绝，不做任何改名。入口同样做单写者目录
    归属校验（J-FIX-7），拒绝时目标目录零改动。
    """
    runtime_dir = Path(runtime_dir)
    refusal = _ownership_refusal(runtime_dir)
    if refusal is not None:
        raise DeliveryError(refusal)
    target = runtime_dir / "pool_work.db"
    prev = runtime_dir / "pool_work_prev.db"
    if not prev.exists():
        raise DeliveryError("无上一版本副本（pool_work_prev.db "
                            "不存在），拒绝回滚")
    conn = _open_ro(prev)
    try:
        if not _integrity_ok(conn):
            raise DeliveryError("上一版本副本 integrity_check 非 ok，"
                                "拒绝回滚")
        counts = pool_counts(conn)
    finally:
        conn.close()
    if counts["candidates"] == 0 or counts["discovery_events"] == 0:
        raise DeliveryError("上一版本副本计数为零，拒绝以空库回滚")
    replaced = runtime_dir / "pool_work_replaced.db"
    if replaced.exists():
        replaced.unlink()
    if target.exists():
        os.replace(target, replaced)
    os.replace(prev, target)
    _verify_db_counts(target, counts)
    return {"status": "ROLLED_BACK", "path": str(target),
            "counts": counts,
            "replaced_retained": str(replaced)
            if replaced.exists() else None}
