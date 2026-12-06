# -*- coding: utf-8 -*-
"""终端数据资产六态判定层（CLOUD-DATA C轨，隔离开发）。

背景：四页终端在数据资产缺失时全站只显示笼统的「数据不可用 /
取数失败：'NoneType' object has no attribute 'execute'」，无法
区分资产未生成、缺失、过期、损坏与上游不可用。本模块对每个
数据资产给出六态判定，供视图层做区块级降级呈现：

- READY              就绪：存在、可只读打开、结构达标、新鲜度达标
- NOT_GENERATED      尚未生成：派生资产（工作副本 / 试用库 /
                     试用模型库）在本环境从未由生成器产生
- MISSING            缺失：应存在而不存在（显式配置目标 /
                     已交付源资产 / 档案目录内的必需文件）
- STALE              已过期：存在且可读，但数据截至日超过
                     新鲜度阈值（阈值经配置注入，默认值已经
                     用户 2026-12-04 裁定定版）
- INVALID            损坏/结构不符：文件存在但打不开、完整性
                     校验失败、必需表缺失或档案 JSON 不可解析
- SOURCE_UNAVAILABLE 上游不可用：派生资产缺失且其上游源
                     （正式池）不在本环境，无法生成

纪律：
- 判定全程只读：文件以 mode=ro 打开，不调用任何 migrate /
  connect（写口径），不创建文件或目录（路径解析用 peek 版，
  不触发 paths.runtime_dir() 的 mkdir 副作用）；
- 缺失显缺失：判定失败/未知一律落到非 READY 态并给出人话
  说明，绝不以旧数据、零值或空库伪装 READY；
- 新鲜度阈值全部经 Thresholds 注入（构造参数 > 环境变量 >
  类默认值），定版值已经用户 2026-12-04 裁定冻结（见
  CLOUD-DATA-阈值裁定-20261204）。

修复批 F-3（cloud-data/fix-c1，基线 705296b）：
- J-FIX-4：派生资产缺失时先探历史痕迹（prev 副本 / 生成
  临时文件残留 / failures.jsonl 最近记录），把「从未生成」、
  「曾生成但当前文件缺失（prev 完好可回滚）」、「生成失败/
  中断」三场景呈现可区分且文案属实，不再一律「尚未生成」；
- J-FIX-6：期望交易日不可知（交易日历模块不可用）时，池类
  资产有数据即不得判 READY——新鲜度无法核对，按已过期处理
  （fail-closed 补强，关闭 FIX-C-02 的 fail-open）；
- J-FIX-11：assess_pilot 补 OSError 覆盖，判定绝不外抛；
- J-FIX-12：trial started_at 不可解析不再判 READY（新鲜度
  无法核对，按已过期处理）；池类资产零事件时 detail 只称
  「尚无事件行」，不再声称与最近交易日「对齐」。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from market_first.terminal import paths

READY = "READY"
NOT_GENERATED = "NOT_GENERATED"
MISSING = "MISSING"
STALE = "STALE"
INVALID = "INVALID"
SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"

STATES = (READY, NOT_GENERATED, MISSING, STALE, INVALID,
          SOURCE_UNAVAILABLE)

STATE_LABELS = {
    READY: "就绪",
    NOT_GENERATED: "尚未生成",
    MISSING: "缺失",
    STALE: "已过期",
    INVALID: "损坏/结构不符",
    SOURCE_UNAVAILABLE: "上游不可用",
}

# 色 + 文字双标（与终端既有呈现纪律一致，不只靠颜色）
STATE_ICONS = {
    READY: "🟢",
    NOT_GENERATED: "⚪",
    MISSING: "🔴",
    STALE: "🟠",
    INVALID: "🔴",
    SOURCE_UNAVAILABLE: "🔴",
}

# 非 READY 时的通用人话（资产级 detail 在此基础上补充细节）
STATE_EXPLAIN = {
    NOT_GENERATED: "该派生数据尚未在本环境生成（生成器未运行），"
                   "不是数据丢失",
    MISSING: "该数据应存在而不存在，请核对交付/配置",
    STALE: "数据存在但已超过新鲜度阈值，以下内容为过期数据、"
           "已如实标注，不得当作当前数据",
    INVALID: "数据文件存在但无法读取或结构不符，按损坏处理，"
             "不展示其内容",
    SOURCE_UNAVAILABLE: "上游数据源不在本环境，派生数据无法"
                        "生成或刷新",
}


@dataclass
class Thresholds:
    """新鲜度阈值（定版值已经用户 2026-12-04 裁定冻结，见
    CLOUD-DATA-阈值裁定-20261204）。

    - pool_grace_trading_days：工作副本最新事件日落后最近交易日
      的容忍交易日数（0 = 与 terminal.queries.freshness() 现行
      口径一致：事件日 < 最近交易日即过期）；定版值 0。
    - model_stale_days：模型库数据截至日距今的日历天数上限
      （>= 该值判 STALE）；定版值 2（与工作簿港股健康规则
      「滞后 >=2 个日历日才亮延迟」同口径）。
    - trial_stale_hours：试用库最近一轮运行距今的小时上限；
      定版值 48。
    环境变量覆盖：MF_DS_POOL_GRACE_TRADING_DAYS /
    MF_DS_MODEL_STALE_DAYS / MF_DS_TRIAL_STALE_HOURS。
    """

    pool_grace_trading_days: int = 0
    model_stale_days: int = 2
    trial_stale_hours: int = 48

    @classmethod
    def from_env(cls) -> "Thresholds":
        def _int(name, default):
            try:
                return int(os.environ[name])
            except (KeyError, TypeError, ValueError):
                return default
        d = cls()
        return cls(
            pool_grace_trading_days=_int(
                "MF_DS_POOL_GRACE_TRADING_DAYS",
                d.pool_grace_trading_days),
            model_stale_days=_int(
                "MF_DS_MODEL_STALE_DAYS", d.model_stale_days),
            trial_stale_hours=_int(
                "MF_DS_TRIAL_STALE_HOURS", d.trial_stale_hours),
        )


@dataclass
class AssetStatus:
    asset: str            # 资产键：formal_pool/pool_work/...
    label: str            # 资产中文名
    state: str            # 六态之一
    detail: str = ""      # 人话说明（含关键数值）
    path: str = ""        # 实际解析到的路径
    data_asof: str | None = None  # 数据截至（ISO 日期/时间）
    checked_at: str = ""  # 判定时刻（本机时钟）
    # F-2/J-FIX-3 身份贯穿：与 provenance.json 同名字段一一
    # 对应，仅 pool_work 资产在 READY/STALE 返回点填充，其余
    # 资产与未读 provenance 的状态恒 None（向后兼容既有构造点）
    snapshot_version: int | None = None
    snapshot_generated_at: str | None = None
    snapshot_sha256: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == READY

    def headline(self) -> str:
        return "%s %s【%s %s】" % (
            STATE_ICONS.get(self.state, "⚪"), self.label,
            STATE_LABELS.get(self.state, self.state), self.state)

    def notice(self) -> str:
        parts = [self.headline()]
        base = STATE_EXPLAIN.get(self.state)
        if base:
            parts.append(base)
        if self.detail:
            parts.append(self.detail)
        if self.data_asof:
            parts.append("数据截至：%s" % self.data_asof)
        return "——".join(parts)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _status(asset, label, state, detail="", path="",
            data_asof=None, snapshot_version=None,
            snapshot_generated_at=None,
            snapshot_sha256=None) -> AssetStatus:
    return AssetStatus(asset=asset, label=label, state=state,
                       detail=detail, path=str(path),
                       data_asof=data_asof, checked_at=_now_iso(),
                       snapshot_version=snapshot_version,
                       snapshot_generated_at=snapshot_generated_at,
                       snapshot_sha256=snapshot_sha256)


# ------------------------------------------------------------------
# 只读探针（绝不创建文件/目录，绝不写库）
# ------------------------------------------------------------------

def runtime_dir_peek() -> Path:
    """paths.runtime_dir() 的无副作用版：只解析、不 mkdir。"""
    env = os.environ.get("MF_TRIAL_RUNTIME")
    return Path(env) if env else paths.REPO_ROOT / "trial_runtime"


def work_db_path_peek() -> Path:
    return runtime_dir_peek() / "pool_work.db"


def trial_db_path_peek() -> Path:
    return runtime_dir_peek() / "trial.db"


def _probe_sqlite(path: Path, required_tables) -> dict:
    """只读打开并做结构探针。

    返回 {"tables": set, "quick_check": str, "missing_tables":
    list, "conn": conn}（conn 由调用方关闭）；文件不是 SQLite /
    损坏时抛 sqlite3.Error（由调用方转 INVALID）。
    """
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        missing = [t for t in required_tables if t not in tables]
        return {"tables": tables, "quick_check": qc,
                "missing_tables": missing, "conn": conn}
    except Exception:
        conn.close()
        raise


def _scalar(conn, sql):
    try:
        row = conn.execute(sql).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def _latest_trading_day(today: date) -> str | None:
    """与 terminal.queries._latest_trading_day 同口径。"""
    try:
        from market_first import calendar as _cal
        d = today
        for _ in range(15):
            if _cal.is_trading_day("SH", d.isoformat()):
                return d.isoformat()
            d -= timedelta(days=1)
    except Exception:  # noqa: BLE001
        return None
    return None


def _trading_day_back(iso_day: str, n: int) -> str:
    """从 iso_day 起往前数 n 个交易日的下限日（n=0 时为不晚于
    iso_day 的最近交易日）。"""
    try:
        from market_first import calendar as _cal
        d = date.fromisoformat(iso_day)
        remaining = n
        while True:
            if _cal.is_trading_day("SH", d.isoformat()):
                if remaining == 0:
                    return d.isoformat()
                remaining -= 1
            d -= timedelta(days=1)
    except Exception:  # noqa: BLE001
        return iso_day


def _pool_stale(data_date: str | None, th: Thresholds,
                today: date):
    """池类资产新鲜度：返回 (过期标志, 期望最新交易日)。

    过期标志为 None 表示期望交易日不可知（交易日历模块
    不可用）：此时若资产有数据（data_date 非空），新鲜度
    无法核对，调用方须按 fail-closed 落非 READY（J-FIX-6）；
    若资产无数据（空态），无新鲜度可言，返 False。
    """
    expected = _latest_trading_day(today)
    if expected is None:
        return (None if data_date is not None else False), None
    if data_date is None:
        return False, expected
    floor = _trading_day_back(expected, th.pool_grace_trading_days)
    return data_date < floor, expected


def _pool_freshness_status(asset, label, p, data_date, th,
                           today, ident=None,
                           segment=None) -> AssetStatus:
    """池类资产（正式池/工作副本共用）的新鲜度落态：
    STALE（真过期 / 期望交易日不可知无法核对）与 READY
    （含零事件空态的属实文案，J-FIX-12）。

    ident/segment 为 F-2 身份贯穿的可选贯穿参数：工作
    副本（pool_work）调用时由 assess_pool_work 传入其
    provenance 身份；正式池仅在「交付快照」分支由
    _assess_delivered_snapshot 传入快照本体实读身份，
    生产路径分支恒不传（恒 None）——生产活文件不挂快照
    身份。segment 追加到 detail 尾部，ident 三字段
    填入 AssetStatus 的快照身份字段。"""
    kw = dict(ident) if ident else {}

    def _with_segment(detail):
        return detail + "；" + segment if segment else detail

    stale, expected = _pool_stale(data_date, th, today)
    if stale is None:
        return _status(
            asset, label, STALE,
            _with_segment(
                "期望交易日不可知（交易日历模块不可用），最新"
                "事件日 %s 的新鲜度无法核对，按已过期处理、"
                "不作为当前数据" % data_date), p, data_date, **kw)
    if stale:
        return _status(asset, label, STALE,
                       _with_segment(
                           "最新事件日 %s 早于期望交易日 %s"
                           % (data_date, expected)), p, data_date,
                       **kw)
    if data_date is None:
        return _status(asset, label, READY,
                       _with_segment(
                           "尚无事件行（空态如实呈现，不冒充"
                           "有数据）"), p, **kw)
    return _status(asset, label, READY,
                   _with_segment(
                       "事件日与最近交易日 %s 对齐" % expected),
                   p, data_date, **kw)


# ------------------------------------------------------------------
# 派生资产历史痕迹探针（J-FIX-4：只读、绝不外抛、绝不创建）
# ------------------------------------------------------------------

def _last_failure_record(directory: Path):
    """只读 failures.jsonl 最近一条可解析记录（无则 None）。

    记录格式与 cloud_data.delivery.record_failure 一致：
    {"ts", "stage", "reason", "tool"}。只读文件尾部，
    不全量载入。
    """
    f = directory / "failures.jsonl"
    try:
        if not f.is_file():
            return None
        with open(f, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 65536))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            return rec
    return None


def _derived_traces(directory: Path, target_name: str,
                    prev_name: str = None) -> dict:
    """派生资产缺失时的历史痕迹：prev 副本是否存在、生成
    临时文件残留（<target>.tmp-<pid>，生成器原子替换前的
    临时名）、failures.jsonl 最近记录。供 NOT_GENERATED
    语义细分（J-FIX-4），三场景呈现可区分且属实。"""
    traces = {"prev": None, "tmp_orphans": [],
              "last_failure": None}
    try:
        if prev_name and (directory / prev_name).is_file():
            traces["prev"] = directory / prev_name
        if directory.is_dir():
            prefix = target_name + ".tmp-"
            traces["tmp_orphans"] = sorted(
                e.name for e in os.scandir(directory)
                if e.name.startswith(prefix))
    except OSError:
        pass
    traces["last_failure"] = _last_failure_record(directory)
    return traces


def _failure_note(rec) -> str:
    """最近失败记录的人话摘要（reason 截断防刷屏）。"""
    reason = str(rec.get("reason") or "")
    if len(reason) > 120:
        reason = reason[:120] + "…"
    return "最近一次生成失败记录（%s，阶段 %s：%s，详见 " \
           "failures.jsonl）" % (rec.get("ts") or "时刻未知",
                                rec.get("stage") or "?",
                                reason)


def _not_generated_detail(traces, plain: str) -> str:
    """NOT_GENERATED 的属实 detail：有生成失败/中断痕迹时
    与「从未生成」明确区分（J-FIX-4）。"""
    if traces["last_failure"] is not None:
        return "尚未在本环境成功生成；%s，请先排障再重跑" \
               "生成器" % _failure_note(traces["last_failure"])
    if traces["tmp_orphans"]:
        names = traces["tmp_orphans"]
        more = " 等 %d 个" % len(names) if len(names) > 1 else ""
        return "尚未在本环境成功生成；发现生成中断残留的" \
               "临时文件（%s%s），疑似生成过程被中断，请" \
               "清理后重跑生成器" % (names[0], more)
    return plain


# ------------------------------------------------------------------
# 各资产判定（判定只读；异常一律落非 READY 态，不外抛）
# ------------------------------------------------------------------

_POOL_TABLES = ("candidates", "discovery_events")
_MODEL_TABLES = ("fills", "positions", "paper_orders",
                 "daily_report")
_TRIAL_TABLES = ("trial_runs",)


def _assess_pool_file(p: Path, label: str, th: Thresholds,
                      today: date) -> AssetStatus:
    """池文件本体判定（生产正式池既有口径，逐字不变）：
    缺失=MISSING、结构不符=INVALID、新鲜度走池口径。"""
    if not p.exists():
        return _status("formal_pool", label, MISSING,
                       "正式池文件不存在：%s" % p, p)
    try:
        probe = _probe_sqlite(p, _POOL_TABLES)
    except sqlite3.Error as exc:
        return _status("formal_pool", label, INVALID,
                       "只读打开/校验失败：%s" % exc, p)
    conn = probe["conn"]
    try:
        if probe["quick_check"] != "ok":
            return _status("formal_pool", label, INVALID,
                           "完整性校验未通过：%s"
                           % probe["quick_check"], p)
        if probe["missing_tables"]:
            return _status("formal_pool", label, INVALID,
                           "必需表缺失：%s"
                           % ", ".join(probe["missing_tables"]), p)
        data_date = _scalar(
            conn, "SELECT MAX(date(discovered_at))"
                  " FROM discovery_events")
    finally:
        conn.close()
    return _pool_freshness_status("formal_pool", label, p,
                                  data_date, th, today)


def _read_json_file(p: Path):
    """只读解析 JSON 文件为 dict；缺失/损坏/顶层非对象
    一律 None（调用方据文件是否存在区分缺失与损坏）。"""
    try:
        obj = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _delivered_snapshot(runtime: Path):
    """落位目录当前代交付快照的本体校验（只读）。

    返回 (kind, payload)：
    - ("absent", None)：无交付清单——本环境从未落位交付
      快照，调用方按无快照处理；
    - ("invalid", reason)：清单所列快照本体与 meta/清单/
      provenance 任一记录不符——快照在位但身份核对不过，
      调用方须落 INVALID 如实呈现，绝不回退 READY；
    - ("ok", info)：快照本体经三方交叉核对一致，info 含
      path/version/generated_at/sha256/delivery_id/
      content_digest（均为实读值）。

    校验对象是快照本体（snapshots/pool_snapshot_v{n}.db）
    与其 meta、交付清单、provenance 记录，不读工作副本
    状态——正式池状态不得由 pool_work 的 READY 推导
    （用户 2026-12-06 21:44 验收重点）。
    """
    runtime = Path(runtime)
    manifest_path = runtime / "delivery_manifest.json"
    manifest = _read_json_file(manifest_path)
    if manifest is None:
        if manifest_path.exists():
            return ("invalid",
                    "交付清单 delivery_manifest.json 不可解析，"
                    "无法核对快照身份")
        return ("absent", None)
    ver = manifest.get("snapshot_version")
    if isinstance(ver, bool) or not isinstance(ver, int):
        return ("invalid",
                "交付清单 snapshot_version 缺失或不合法：%r"
                % (ver,))
    files = manifest.get("files")
    if not isinstance(files, dict):
        return ("invalid", "交付清单 files 结构不符")
    snap_rel = "snapshots/pool_snapshot_v%d.db" % ver
    meta_rel = "snapshots/pool_snapshot_v%d.meta.json" % ver
    if snap_rel not in files or meta_rel not in files:
        return ("invalid",
                "交付清单未列当前代快照文件（%s）" % snap_rel)
    snap = runtime / snap_rel
    meta_p = runtime / meta_rel
    if not snap.is_file():
        return ("invalid", "清单所列快照文件缺失：%s" % snap)
    if not meta_p.is_file():
        return ("invalid", "清单所列快照 meta 缺失：%s" % meta_p)
    meta = _read_json_file(meta_p)
    if meta is None:
        return ("invalid", "快照 meta 不可解析：%s" % meta_p)
    if meta.get("version") != ver:
        return ("invalid",
                "快照 meta 版本 %r 与清单 snapshot_version "
                "%r 不一致" % (meta.get("version"), ver))
    meta_sha = meta.get("sha256")
    if not meta_sha:
        return ("invalid", "快照 meta 未记录 sha256，"
                           "身份无从核对")
    try:
        actual_sha = _sha256_file(snap)
    except OSError as exc:
        return ("invalid", "快照文件不可读：%s" % exc)
    if actual_sha != meta_sha:
        return ("invalid",
                "快照文件 SHA 与 meta 记录不一致（文件实测 "
                "%s…，meta 记录 %s…）"
                % (actual_sha[:12], str(meta_sha)[:12]))
    entry = files.get(snap_rel)
    if isinstance(entry, dict) and entry.get("sha256") \
            and entry["sha256"] != actual_sha:
        return ("invalid", "快照文件 SHA 与交付清单记录不一致")
    prov_p = runtime / "provenance.json"
    prov = _read_json_file(prov_p)
    if prov is None and prov_p.exists():
        return ("invalid", "provenance.json 不可解析，无法完成"
                           "快照身份交叉核对")
    if prov is not None:
        if prov.get("snapshot_version") is not None \
                and prov.get("snapshot_version") != ver:
            return ("invalid",
                    "provenance 快照版本 %r 与清单 %r 不一致"
                    % (prov.get("snapshot_version"), ver))
        if prov.get("snapshot_sha256") is not None \
                and prov.get("snapshot_sha256") != actual_sha:
            return ("invalid",
                    "provenance 记录的快照 SHA 与快照文件"
                    "实测不一致")
    info = {"path": snap, "version": ver,
            "generated_at": meta.get("generated_at"),
            "sha256": actual_sha,
            "delivery_id": manifest.get("delivery_id"),
            "content_digest": manifest.get(
                "content_digest_total")}
    return ("ok", info)


def _assess_delivered_snapshot(info: dict, th: Thresholds,
                               today: date) -> AssetStatus:
    """交付快照本体的池判定：结构探针 + 池新鲜度口径
    （宽限沿既有定版值，不因换路径放宽）；标签明示
    「正式池（交付快照）」，身份字段填快照实读身份。"""
    label = "正式池（交付快照）"
    p = info["path"]
    try:
        probe = _probe_sqlite(p, _POOL_TABLES)
    except sqlite3.Error as exc:
        return _status("formal_pool", label, INVALID,
                       "交付快照只读打开/校验失败：%s" % exc, p)
    conn = probe["conn"]
    try:
        if probe["quick_check"] != "ok":
            return _status("formal_pool", label, INVALID,
                           "交付快照完整性校验未通过：%s"
                           % probe["quick_check"], p)
        if probe["missing_tables"]:
            return _status("formal_pool", label, INVALID,
                           "交付快照必需表缺失：%s"
                           % ", ".join(probe["missing_tables"]), p)
        data_date = _scalar(
            conn, "SELECT MAX(date(discovered_at))"
                  " FROM discovery_events")
    finally:
        conn.close()
    segment = ("数据来源为已交付快照本体（非生产活文件），"
               "快照文件 SHA 已与 meta、交付清单及 "
               "provenance 记录交叉核对一致")
    if info.get("delivery_id"):
        segment += "；delivery_id %s" % info["delivery_id"]
    ident = {"snapshot_version": info["version"],
             "snapshot_generated_at": info.get("generated_at"),
             "snapshot_sha256": info["sha256"]}
    return _pool_freshness_status("formal_pool", label, p,
                                  data_date, th, today,
                                  ident=ident, segment=segment)


def assess_formal_pool(path=None, thresholds: Thresholds = None,
                       today: date = None) -> AssetStatus:
    """正式池（源资产/交付快照）：缺失=MISSING（非生成型资产，
    不适用 NOT_GENERATED）。

    路径解析三级（2026-12-06 正式池修复批，用户裁定）：
    1. 显式 path 或生产路径文件在位 → 本体判定，口径逐字
       不变（生产路径仍权威，生产语境零漂移）；
    2. 生产路径缺失、落位目录有校验通过的当前代交付快照
       → 解析到快照本体，按「正式池（交付快照）」呈现
       （身份/新鲜度均以快照实读为准）；
    3. 皆无 → MISSING 原文不变；快照在位但本体校验不过
       → INVALID 如实呈现，绝不落 READY。
    语境只由文件系统事实导出：不设开关、不读页面参数/
    session、不读调用方可注入的环境标记。
    """
    th = thresholds or Thresholds.from_env()
    today = today or date.today()
    if path:
        return _assess_pool_file(Path(path), "正式池", th, today)
    p = paths.PROD_POOL_DB
    if p.exists():
        return _assess_pool_file(p, "正式池", th, today)
    kind, payload = _delivered_snapshot(runtime_dir_peek())
    if kind == "ok":
        return _assess_delivered_snapshot(payload, th, today)
    if kind == "invalid":
        return _status("formal_pool", "正式池（交付快照）",
                       INVALID, payload,
                       runtime_dir_peek()
                       / "delivery_manifest.json")
    return _status("formal_pool", "正式池", MISSING,
                   "正式池文件不存在：%s" % p, p)


def delivery_identity(runtime=None) -> dict:
    """已落位 bundle 的交付身份（只读，供页面呈现）。

    实读落位目录 delivery_manifest.json 与 provenance.json：
    delivery_id 取两文件的 delivery_id，content_digest 取
    清单 content_digest_total 与 provenance 的
    snapshot_content_digest_total，snapshot_version 同理。
    两源都声明且一致才给出值；仅一源声明时以该源为准；
    两源冲突 → 该字段落 None（呈现层显缺失，不取其一
    冒充一致，不以 prev 代当前代）。文件缺失/不可解析
    → 全 None。本函数不触发拉取、不改任何文件。
    """
    rt = Path(runtime) if runtime else runtime_dir_peek()
    manifest = _read_json_file(rt / "delivery_manifest.json") \
        or {}
    prov = _read_json_file(rt / "provenance.json") or {}

    def _agree(*vals):
        seen = [v for v in vals if v is not None]
        if not seen:
            return None
        return seen[0] if all(v == seen[0] for v in seen) \
            else None

    return {
        "delivery_id": _agree(manifest.get("delivery_id"),
                              prov.get("delivery_id")),
        "content_digest": _agree(
            manifest.get("content_digest_total"),
            prov.get("snapshot_content_digest_total")),
        "snapshot_version": _agree(
            manifest.get("snapshot_version"),
            prov.get("snapshot_version")),
    }


# ------------------------------------------------------------------
# provenance 身份贯穿（F-2/J-FIX-3 + v2，字段与呈现语义以接口
# 对照表为准；只读，异常不外抛，只追加 detail 溯源段、不改
# state）
# ------------------------------------------------------------------

# provenance.json 必填字段（v1/v2 共同）：缺任一按「不可解析」
# 处理
_PROV_REQUIRED = ("snapshot_version", "snapshot_generated_at",
                  "snapshot_sha256", "source_counts",
                  "pool_work_sha256")

# 可接受的 provenance 格式版本：v1（F-2 对照表 10 字段）与
# v2（最后一公里增补）。v2 只增字段、v1 语义不变；其余版本
# 按不可解析处理。
_PROV_VERSIONS = (1, 2)

# v2 增补字段全集（存在且非 None 才逐项复算/呈现；缺失只如实
# 标注、不补造、不改判定）
_PROV_V2_FIELDS = (
    "snapshot_content_digest_total", "snapshot_file_size",
    "snapshot_meta_file", "pool_work_file_size",
    "pool_work_counts", "trial_file", "trial_sha256",
    "trial_generated_at", "trial_latest_run_at",
    "trial_file_size", "delivery_id", "bundle_version",
    "prev_snapshot_version", "generator_build")

# 快照 SHA 的信任锚定说明（用户 2026-12-04 裁定）：快照文件不
# 随工作副本交付，消费侧不独立复算快照 SHA；其真实性锚定生成
# 器侧双重校验（create_snapshot 落 meta 前 verify_snapshot +
# generate_work_copies 生成前再次 verify，不符即拒绝生成）。
_PROV_ANCHOR_NOTE = ("快照 SHA 经生成器侧双重校验锚定"
                     "（落 meta 前与生成副本前各验一次），"
                     "消费侧不复算快照文件")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _provenance_for(pool_work: Path, actual_counts: dict,
                    actual_digest_total: str = None):
    """读取 pool_work 同目录 provenance.json 并做消费侧校验。

    返回 (ident, segment)：ident 为三身份字段取值（缺失/损坏时
    全 None；错配/篡改时填 provenance 声明值，可信度以 segment
    的 ⚠ 段为准）；segment 为追加到 detail 的溯源段。校验输入
    在消费侧独立复算：pool_work.db 文件 SHA、副本计数
    （actual_counts 由调用方在只读连接内按正式池口径复算）、
    副本内容摘要总值（actual_digest_total，同口径复算，调用
    方无法提供时为 None）。

    v2 语义：接受 provenance_version 1 与 2。v1 文件缺 v2
    字段——在 segment 如实标注「v1 格式、v2 身份字段缺失」，
    不补造、不改判定。v2 文件逐项复算可验字段（副本大小/
    pool_work_counts/内容摘要总值/trial 展品 SHA 与大小），
    声明了但无法复算的字段（快照文件大小等）只呈现不作
    通过断言；v2 字段缺失逐项如实标注。
    """
    ident = {"snapshot_version": None,
             "snapshot_generated_at": None,
             "snapshot_sha256": None}
    prov_path = pool_work.parent / "provenance.json"
    if not prov_path.exists():
        return ident, ("溯源信息缺失：同目录无 provenance.json，"
                       "无法确认工作副本来源快照")
    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
        if not isinstance(prov, dict):
            raise ValueError("顶层不是 JSON 对象")
        ver = prov.get("provenance_version")
        if isinstance(ver, bool) or not isinstance(ver, int) \
                or ver not in _PROV_VERSIONS:
            raise ValueError("provenance_version 不识别：%r"
                             % (ver,))
        missing = [k for k in _PROV_REQUIRED
                   if prov.get(k) is None]
        if missing:
            raise ValueError("必填字段缺失：%s"
                             % ", ".join(missing))
    except (OSError, ValueError) as exc:
        return ident, ("溯源信息损坏：provenance.json 不可解析"
                       "（%s）" % exc)
    ident = {"snapshot_version": prov["snapshot_version"],
             "snapshot_generated_at": prov["snapshot_generated_at"],
             "snapshot_sha256": prov["snapshot_sha256"]}
    bad = []
    try:
        sha_ok = _sha256_file(pool_work) == prov["pool_work_sha256"]
    except OSError:
        sha_ok = False
    if not sha_ok:
        bad.append("pool_work.db 文件 SHA 与 provenance 记录不一致")
    if prov["source_counts"] != actual_counts:
        bad.append("工作副本计数与 provenance 声明不一致")
    notes = []
    if ver == 1:
        notes.append("provenance 为 v1 格式：内容摘要/试用展品等"
                     " v2 身份字段缺失（旧格式如实标注，不补造）")
    else:
        missing_v2 = [k for k in _PROV_V2_FIELDS
                      if prov.get(k) is None]
        if missing_v2:
            notes.append("v2 字段缺失：%s（如实标注，不补造）"
                         % ", ".join(missing_v2))
        if prov.get("pool_work_file_size") is not None:
            try:
                size_ok = pool_work.stat().st_size == \
                    prov["pool_work_file_size"]
            except OSError:
                size_ok = False
            if not size_ok:
                bad.append("pool_work.db 文件大小与 provenance "
                           "记录不一致")
        if prov.get("pool_work_counts") is not None and \
                prov["pool_work_counts"] != actual_counts:
            bad.append("pool_work_counts 与消费侧复算计数不一致")
        declared_digest = prov.get("snapshot_content_digest_total")
        if declared_digest is not None:
            if actual_digest_total is None:
                notes.append("provenance 已声明快照内容摘要，但"
                             "消费侧本次未取得副本内容摘要复算"
                             "值，不作通过断言")
            elif actual_digest_total != declared_digest:
                bad.append("副本内容摘要与 provenance 声明的"
                           "快照内容摘要不一致")
        if prov.get("trial_sha256") is not None:
            cands = []
            if prov.get("trial_file"):
                cands.append(pool_work.parent / prov["trial_file"])
            cands.append(pool_work.parent / "trial.db")
            found = None
            for c in cands:
                if c.exists():
                    found = c
                    break
            if found is None:
                bad.append("provenance 声明的试用展品文件缺失")
            else:
                try:
                    t_ok = _sha256_file(found) == \
                        prov["trial_sha256"]
                except OSError:
                    t_ok = False
                if not t_ok:
                    bad.append("试用展品文件 SHA 与 provenance "
                               "记录不一致")
                elif prov.get("trial_file_size") is not None:
                    try:
                        if found.stat().st_size != \
                                prov["trial_file_size"]:
                            bad.append("试用展品文件大小与 "
                                       "provenance 记录不一致")
                    except OSError:
                        bad.append("试用展品文件大小不可读")
    if bad:
        seg = "⚠ 溯源校验不符：%s" % "；".join(bad)
        if notes:
            seg += "；" + "；".join(notes)
        return ident, seg
    segment = ("溯源：快照 v%s，生成于 %s，SHA256 %s…"
               "（provenance 校验通过）"
               % (prov["snapshot_version"],
                  prov["snapshot_generated_at"],
                  str(prov["snapshot_sha256"])[:12]))
    segment += "；" + _PROV_ANCHOR_NOTE
    if notes:
        segment += "；" + "；".join(notes)
    return ident, segment


def assess_pool_work(path=None, pool_path=None,
                     thresholds: Thresholds = None,
                     today: date = None) -> AssetStatus:
    """工作副本 pool_work.db（派生资产，生成器=试用运行器）：
    缺失时先探历史痕迹（J-FIX-4）——prev 完好=MISSING
    （曾生成、当前缺失、可回滚恢复）；有生成失败/中断
    痕迹=NOT_GENERATED 并如实标注；无痕迹时再按上游正式
    池是否可用分流 NOT_GENERATED / SOURCE_UNAVAILABLE。"""
    th = thresholds or Thresholds.from_env()
    today = today or date.today()
    p = Path(path) if path else work_db_path_peek()
    label = "工作副本 pool_work.db"
    if not p.exists():
        traces = _derived_traces(p.parent, p.name,
                                 "pool_work_prev.db")
        if traces["prev"] is not None:
            detail = "工作副本曾在本环境生成，但当前文件" \
                     "缺失；上一版 pool_work_prev.db 完好" \
                     "保留，可经回滚恢复或重新生成"
            if traces["last_failure"] is not None:
                detail += "；另有" + _failure_note(
                    traces["last_failure"])
            return _status("pool_work", label, MISSING,
                           detail, p)
        pool = assess_formal_pool(pool_path, th, today)
        if pool.state in (MISSING, INVALID, SOURCE_UNAVAILABLE):
            return _status(
                "pool_work", label, SOURCE_UNAVAILABLE,
                "工作副本未生成，且上游正式池不可用（%s：%s）"
                % (pool.state, pool.detail), p)
        return _status(
            "pool_work", label, NOT_GENERATED,
            "上游正式池可用，但试用运行器"
            + _not_generated_detail(
                traces, "尚未在本环境生成工作副本"), p)
    try:
        probe = _probe_sqlite(p, _POOL_TABLES)
    except sqlite3.Error as exc:
        return _status("pool_work", label, INVALID,
                       "只读打开/校验失败：%s" % exc, p)
    conn = probe["conn"]
    try:
        if probe["quick_check"] != "ok":
            return _status("pool_work", label, INVALID,
                           "完整性校验未通过：%s"
                           % probe["quick_check"], p)
        if probe["missing_tables"]:
            return _status("pool_work", label, INVALID,
                           "必需表缺失：%s"
                           % ", ".join(probe["missing_tables"]), p)
        data_date = _scalar(
            conn, "SELECT MAX(date(discovered_at))"
                  " FROM discovery_events")
        # provenance 计数校验输入：与生成器 pool_counts 同口径
        actual_counts = {
            "candidates": _scalar(
                conn, "SELECT COUNT(*) FROM candidates"),
            "discovery_events": _scalar(
                conn, "SELECT COUNT(*) FROM discovery_events"),
            "max_created_at": _scalar(
                conn, "SELECT MAX(created_at)"
                      " FROM discovery_events"),
        }
        # v2 内容摘要复算输入：同目录有 provenance.json 时才
        # 复算副本内容摘要总值（与生成器 content_digest 同
        # 口径，延迟 import 避免顶层耦合）；复算不可用落
        # None，由 _provenance_for 如实标注、不作通过断言。
        actual_digest_total = None
        if (p.parent / "provenance.json").exists():
            try:
                from cloud_data.delivery import content_digest \
                    as _content_digest
                actual_digest_total = _content_digest(
                    conn)["total"]
            except Exception:  # noqa: BLE001 - 复算不可用如实降级
                actual_digest_total = None
    finally:
        conn.close()
    ident, segment = _provenance_for(p, actual_counts,
                                     actual_digest_total)
    return _pool_freshness_status("pool_work", label, p,
                                  data_date, th, today,
                                  ident=ident, segment=segment)


def assess_trial_db(path=None, thresholds: Thresholds = None,
                    now: datetime = None) -> AssetStatus:
    """试用库 trial.db（派生资产，store.connect/运行器生成）：
    缺失时探生成失败/中断痕迹（J-FIX-4），与「从未生成」
    呈现可区分。"""
    th = thresholds or Thresholds.from_env()
    now = now or datetime.now()
    p = Path(path) if path else trial_db_path_peek()
    label = "试用库 trial.db"
    if not p.exists():
        traces = _derived_traces(p.parent, p.name)
        return _status(
            "trial_db", label, NOT_GENERATED,
            _not_generated_detail(
                traces, "试用库尚未在本环境生成"), p)
    try:
        probe = _probe_sqlite(p, _TRIAL_TABLES)
    except sqlite3.Error as exc:
        return _status("trial_db", label, INVALID,
                       "只读打开/校验失败：%s" % exc, p)
    conn = probe["conn"]
    try:
        if probe["quick_check"] != "ok":
            return _status("trial_db", label, INVALID,
                           "完整性校验未通过：%s"
                           % probe["quick_check"], p)
        if probe["missing_tables"]:
            return _status("trial_db", label, INVALID,
                           "必需表缺失：%s"
                           % ", ".join(probe["missing_tables"]), p)
        last_run = _scalar(
            conn, "SELECT MAX(started_at) FROM trial_runs")
    finally:
        conn.close()
    if last_run is None:
        return _status("trial_db", label, READY,
                       "库已生成、尚无运行记录（空态如实呈现，"
                       "不冒充有数据）", p)
    try:
        last_dt = datetime.fromisoformat(str(last_run))
    except (ValueError, TypeError):
        # J-FIX-12：时刻不可解析 = 新鲜度无法核对，不得判
        # READY（原口径以 READY 掩盖损坏时间戳），按已
        # 过期处理。
        return _status("trial_db", label, STALE,
                       "最近运行时刻不可解析（原文：%s），"
                       "新鲜度无法核对，按已过期处理"
                       % last_run, p, str(last_run))
    if last_dt.tzinfo is not None:
        # trial_runs.started_at 为 UTC ISO（store.now_iso）：
        # 先转本机时区再与本地 now 比较，避免 aware/naive
        # 相减 TypeError。
        last_dt = last_dt.astimezone().replace(tzinfo=None)
    age_h = (now - last_dt).total_seconds() / 3600.0
    if age_h >= th.trial_stale_hours:
        return _status("trial_db", label, STALE,
                       "最近一轮运行在 %.1f 小时前（阈值 %d 小时，"
                       "定版值）" % (age_h, th.trial_stale_hours),
                       p, str(last_run))
    return _status("trial_db", label, READY,
                   "最近一轮运行在 %.1f 小时前" % age_h, p,
                   str(last_run))


def assess_model_db(path=None, explicit: bool = None,
                    thresholds: Thresholds = None,
                    today: date = None) -> AssetStatus:
    """模型交易库（连接资产）：PAPER_SIM_MODEL_DB 显式配置时
    缺失=MISSING；未配置（试用默认落点）时缺失=NOT_GENERATED。
    判定不调用 modeltrading.db.connect()（其会在目录存在时
    创建空文件），只做只读探针；默认落点解析与
    modeltrading/db.py 现行口径一致，本函数不改变其默认
    读取目标。"""
    from market_first.modeltrading import db as mt_db
    th = thresholds or Thresholds.from_env()
    today = today or date.today()
    if explicit is None:
        explicit = bool(os.environ.get("PAPER_SIM_MODEL_DB"))
    p = Path(path) if path else mt_db.TRIAL_DB
    label = "模型交易库"
    if not p.exists():
        if explicit:
            return _status(
                "model_db", label, MISSING,
                "环境变量 PAPER_SIM_MODEL_DB 指向的库文件不"
                "存在：%s" % p, p)
        return _status(
            "model_db", label, NOT_GENERATED,
            "试用模型库尚未初始化（默认落点无文件）：%s" % p, p)
    try:
        probe = _probe_sqlite(p, _MODEL_TABLES)
    except sqlite3.Error as exc:
        return _status("model_db", label, INVALID,
                       "只读打开/校验失败：%s" % exc, p)
    conn = probe["conn"]
    try:
        if probe["quick_check"] != "ok":
            return _status("model_db", label, INVALID,
                           "完整性校验未通过：%s"
                           % probe["quick_check"], p)
        if probe["missing_tables"]:
            return _status("model_db", label, INVALID,
                           "必需表缺失（疑似空库或未迁移）：%s"
                           % ", ".join(probe["missing_tables"]), p)
        data_date = _scalar(
            conn, "SELECT MAX(date) FROM daily_report")
        if data_date is None:
            data_date = _scalar(
                conn, "SELECT MAX(date) FROM fills")
    finally:
        conn.close()
    if data_date is None:
        return _status("model_db", label, READY,
                       "结构达标、尚无账本数据行（空态如实"
                       "呈现）", p)
    try:
        lag = (today - date.fromisoformat(str(data_date))).days
    except ValueError:
        lag = None
    if lag is not None and lag >= th.model_stale_days:
        return _status("model_db", label, STALE,
                       "账本数据截至 %s，距今 %d 天（阈值 %d 天，"
                       "定版值）"
                       % (data_date, lag, th.model_stale_days),
                       p, str(data_date))
    return _status("model_db", label, READY,
                   "账本数据截至 %s" % data_date, p, str(data_date))


def assess_pilot(pilot_dir=None) -> AssetStatus:
    """试点档案目录（MF-41）：目录不在本环境=SOURCE_
    UNAVAILABLE；目录在而必需文件不在=MISSING；JSON 不可
    解析=INVALID。档案型资产不设新鲜度阈值。"""
    d = Path(pilot_dir) if pilot_dir else paths.PILOT_DIR
    label = "试点档案（MF-41）"
    if not d.exists():
        return _status("pilot", label, SOURCE_UNAVAILABLE,
                       "试点档案目录不在本环境：%s" % d, d)
    tracking = d / "pilot_tracking.json"
    if not tracking.exists():
        return _status("pilot", label, MISSING,
                       "档案目录存在，但 pilot_tracking.json "
                       "缺失", tracking)
    for name in ("pilot_tracking.json", "validation.json"):
        f = d / name
        if f.exists():
            try:
                json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError,
                    OSError) as exc:
                # J-FIX-11：OSError 一并覆盖（档案路径是
                # 目录时 read_text 抛 IsADirectoryError），
                # 判定绝不外抛、落 INVALID。
                return _status("pilot", label, INVALID,
                               "%s 不可解析：%s" % (name, exc), f)
    return _status("pilot", label, READY,
                   "档案文件齐备且可解析（档案型资产不判新鲜度）",
                   tracking)


def assess_all(thresholds: Thresholds = None, today: date = None,
               now: datetime = None) -> dict:
    """全资产判定：任一资产判定异常都落到该资产的 INVALID
    说明，绝不外抛（页面不得因状态判定本身崩溃）。"""
    th = thresholds or Thresholds.from_env()
    today = today or date.today()
    now = now or datetime.now()
    out = {}
    for key, fn in (
            ("formal_pool", lambda: assess_formal_pool(
                thresholds=th, today=today)),
            ("pool_work", lambda: assess_pool_work(
                thresholds=th, today=today)),
            ("trial_db", lambda: assess_trial_db(
                thresholds=th, now=now)),
            ("model_db", lambda: assess_model_db(
                thresholds=th, today=today)),
            ("pilot", lambda: assess_pilot())):
        try:
            out[key] = fn()
        except Exception as exc:  # noqa: BLE001 - 判定层自保护
            out[key] = _status(key, key, INVALID,
                               "状态判定自身异常：%s: %s"
                               % (type(exc).__name__, exc))
    return out
