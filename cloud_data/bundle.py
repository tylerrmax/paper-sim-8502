# -*- coding: utf-8 -*-
"""数据资产 bundle 组装、轻量数据门禁与推送（最后一公里
隔离实施，案 B 数据通道的生产侧半段）。

依据：《数据资产交付设计-最后一公里-20261205》§三/§四/§六/
§七/§八 + 独立审计必办清单（R10、门禁边界落字）。用户
2026-12-05 R7 裁定 (ii)：bundle 目标仓改私有仓（默认 =
sync_8502_github.DATA_REPO 既有私有仓 tylerrmax/
paper-sim-8502-data，仓名经配置注入），Cloud 侧另设拉取
层（market_first.terminal.cloudpull）；原设计「随代码仓 +
检出零改动命中」的落点改为「私有仓 + 拉取落本地缓存」，
差异逐项见实施文档。

布局（bundle 目录 = 交付落点的 trial_runtime 镜像）：
  pool_work.db / trial.db（展品以标准名落点）/
  provenance.json / snapshots/pool_snapshot_v{n}.db /
  snapshots/pool_snapshot_v{n}.meta.json /
  delivery_manifest.json（清单最后写、最后推 = 提交点）
远端（私有仓内）同构：<prefix>/ 为当前代、
<prefix>/prev/ 为上一代，两代各自含清单。

轻量数据门禁边界（审计必办第 5 项，明文落字）：本门禁
（verify_bundle）只证明**完整性、来源身份、新鲜度**
（pool_work 按定版阈值的新鲜度），**不证明语义正确性**
（生成器若产出格式完好但内容错误的数据，本门禁不会拦，
该面由代码侧 pytest 门禁在晋升时覆盖），**不宣称等同
pytest 全量门禁**。任一必检项失败 → 整代拒绝、零推送、
留痕（由入口脚本负责落 log）。

原子性：组装全程落 staging 目录、文件逐个字节复制（交付
工件均为已落位的静止文件，字节复制保 SHA 绑定：快照 SHA
对 meta、pool_work SHA 对 provenance、展品 SHA 对
provenance trial 组）；推送按「数据文件先行、清单最后」
顺序，清单到达才算提交；消费/拉取侧先验清单后读数据，
半代永不被认。

R10（审计必办第 2 项）：推送侧把远端当前代轮换为上一代
之前，先按其清单逐文件校验当前代完整性；当前代撕裂
（清单缺失/任一文件 SHA 或大小不符）则**保留旧 prev、
不轮换**，新一代照常覆盖当前代（修复路径），轮换跳过
一事在结果 notes 中如实落字。

本模块不设任何生产路径默认值，全部路径/传输由调用方
注入；传输层一律经 Transport 抽象，本批只实测本地目录
传输（模拟仓），GitHub 传输为适配层、不在本批真实执行。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

from cloud_data import delivery
from cloud_data.delivery import DeliveryError, now_iso, sha256_file

MANIFEST_NAME = "delivery_manifest.json"
MANIFEST_VERSION = 1

# bundle 目标私有仓默认值（与 sync_8502_github.DATA_REPO
# 同值；推送目标仓/前缀/分支全部可经配置覆盖，见
# push_data.DataChannelConfig）
DEFAULT_DATA_REPO = "tylerrmax/paper-sim-8502-data"
DEFAULT_REMOTE_PREFIX = "trial_runtime"
DEFAULT_BRANCH = "master"


# ------------------------------------------------------------------
# 组装
# ------------------------------------------------------------------

def _latest_valid_snapshot(snapshots_dir: Path):
    """枚举快照目录，返回版本号最大的 VALID 快照
    (version, snapshot_path, meta_path, meta)；无则 None。"""
    best = None
    for meta_path in sorted(snapshots_dir.glob(
            "pool_snapshot_v*.meta.json")):
        try:
            meta = json.loads(meta_path.read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            continue
        v = meta.get("version")
        if isinstance(v, bool) or not isinstance(v, int):
            continue
        snap = snapshots_dir / ("pool_snapshot_v%d.db" % v)
        chk = delivery.verify_snapshot(snap, meta_path)
        if chk["status"] != "VALID":
            continue
        if best is None or v > best[0]:
            best = (v, snap, meta_path, meta)
    return best


def assemble_bundle(runtime_dir, snapshots_dir, bundle_dir, *,
                    generator_build=None) -> dict:
    """从生产侧生成物组装一代 bundle 到 bundle_dir（staging）。

    输入：runtime_dir（pool_work.db / provenance.json /
    trial_exhibit.db 或 trial.db）、snapshots_dir（快照与
    meta）。步骤：选最新 VALID 快照 → 校验 provenance 与
    快照/副本的身份绑定（版本、pool_work SHA）→ 逐文件字节
    复制（展品以 trial.db 标准名落点；无展品文件时从活
    trial.db 经 delivery 的冻结口径现冻一份到 staging，
    但该展品 SHA 与 provenance trial 组不一致时组装直接
    失败——身份链不许组装侧补造）→ 清单最后写。
    任一步不符返回 FAILED + reason，不留半代清单（清单未
    写 = 本代未组装，消费侧不认）。
    """
    runtime_dir = Path(runtime_dir)
    snapshots_dir = Path(snapshots_dir)
    bundle_dir = Path(bundle_dir)

    def fail(reason):
        return {"status": "FAILED", "reason": reason,
                "bundle_dir": str(bundle_dir)}

    picked = _latest_valid_snapshot(snapshots_dir)
    if picked is None:
        return fail("快照目录无 VALID 快照，拒绝组装")
    version, snap_path, meta_path, meta = picked
    prov_path = runtime_dir / "provenance.json"
    pool_work = runtime_dir / "pool_work.db"
    if not prov_path.exists():
        return fail("provenance.json 缺失，身份链无锚，拒绝组装")
    if not pool_work.exists():
        return fail("pool_work.db 缺失，拒绝组装")
    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return fail("provenance.json 不可解析：%s" % e)
    if prov.get("snapshot_version") != version:
        return fail("provenance 快照版本 %r 与最新 VALID 快照 "
                    "v%d 不一致，拒绝组装"
                    % (prov.get("snapshot_version"), version))
    if sha256_file(pool_work) != prov.get("pool_work_sha256"):
        return fail("pool_work.db SHA 与 provenance 记录不一致，"
                    "拒绝组装")
    exhibit = runtime_dir / "trial_exhibit.db"
    live_trial = runtime_dir / "trial.db"
    if exhibit.exists():
        trial_src = exhibit
    elif live_trial.exists():
        # 无展品（v1 世代生成物）：组装侧现冻展品到 staging，
        # 但 provenance 无 trial SHA 可绑时在清单中如实标注
        # trial 来源为组装侧冻结、身份以清单 SHA 为准。
        trial_src = live_trial
    else:
        return fail("trial.db 与 trial_exhibit.db 均缺失，"
                    "拒绝组装")
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    (bundle_dir / "snapshots").mkdir(parents=True)
    copied = {}

    def put(rel: str, src: Path):
        dst = bundle_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        copied[rel] = {"sha256": sha256_file(dst),
                       "size": dst.stat().st_size}

    put("pool_work.db", pool_work)
    if trial_src is exhibit:
        put("trial.db", exhibit)
    else:
        # 从活库冻结：经 Backup API 落 staging 的 trial.db，
        # 避免复制在写文件
        tmp = bundle_dir / "trial.db"
        src_conn = delivery._open_ro(live_trial)
        try:
            dst_conn = sqlite3.connect(str(tmp))
            try:
                delivery._do_backup(src_conn, dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        copied["trial.db"] = {"sha256": sha256_file(tmp),
                              "size": tmp.stat().st_size}
    put("provenance.json", prov_path)
    put("snapshots/" + snap_path.name, snap_path)
    put("snapshots/" + meta_path.name, meta_path)
    # 展品身份交叉：provenance trial 组声明了 SHA 时，落点的
    # trial.db 必须逐字节一致（v2 世代应恒成立）
    trial_note = None
    if prov.get("trial_sha256") is not None:
        if copied["trial.db"]["sha256"] != prov["trial_sha256"]:
            shutil.rmtree(bundle_dir, ignore_errors=True)
            return fail("落点 trial.db SHA 与 provenance trial "
                        "组不一致，身份链断裂，拒绝组装")
    else:
        trial_note = ("provenance 无 trial 身份字段（v1 世代），"
                      "trial.db 身份以本清单 SHA 为唯一锚")
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "bundle_version": version,
        "snapshot_version": version,
        "delivery_id": prov.get("delivery_id"),
        "generated_at": now_iso(),
        "generator": {"tool": delivery.TOOL_VERSION,
                      "build": generator_build
                      if generator_build is not None
                      else prov.get("generator_build")},
        "source_counts": meta["source_counts"],
        "content_digest_total":
            (meta.get("content_digest") or {}).get("total"),
        "prev_snapshot_version": prov.get(
            "prev_snapshot_version"),
        "files": copied,
    }
    mtmp = bundle_dir / (MANIFEST_NAME + ".tmp-%d" % os.getpid())
    mtmp.write_text(json.dumps(manifest, ensure_ascii=False,
                               indent=2), encoding="utf-8")
    os.replace(mtmp, bundle_dir / MANIFEST_NAME)
    out = {"status": "ASSEMBLED", "bundle_dir": str(bundle_dir),
           "snapshot_version": version,
           "manifest": manifest}
    if trial_note:
        out["trial_note"] = trial_note
    return out


# ------------------------------------------------------------------
# 轻量数据门禁（边界见模块文档：只证完整性/身份/新鲜度）
# ------------------------------------------------------------------

def _integrity_of_db(path: Path) -> bool:
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return row is not None and row[0] == "ok"
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def verify_bundle(bundle_dir, *, strict_freshness=True,
                  thresholds=None, today=None, now=None) -> dict:
    """对一代 bundle 目录做四检（完整性/SHA/身份链/新鲜度）。

    返回 {"status": "PASS"/"FAIL", "checks": {name:
    {"ok": bool, "detail": str}}, "manifest": dict|None,
    "reasons": [...]}。strict_freshness=True（推送门禁
    口径）时新鲜度不过即整代 FAIL；False（拉取/本地校验
    口径）时新鲜度只报告、不影响 status（新鲜度最终由
    datastate 在呈现侧判定，拉取层不因过期拒绝落位一个
    身份属实的旧代——但会把过期事实写入 checks）。
    """
    bundle_dir = Path(bundle_dir)
    checks = {}
    reasons = []
    manifest = None

    def done():
        status = "PASS"
        for name, c in checks.items():
            if name == "freshness" and not strict_freshness:
                continue
            if not c["ok"]:
                status = "FAIL"
        return {"status": status, "checks": checks,
                "manifest": manifest, "reasons": reasons}

    mpath = bundle_dir / MANIFEST_NAME
    if not mpath.exists():
        checks["integrity"] = {
            "ok": False,
            "detail": "清单缺失（本代未达提交点，不可用）"}
        checks["sha"] = {"ok": False, "detail": "清单缺失"}
        checks["identity"] = {"ok": False, "detail": "清单缺失"}
        checks["freshness"] = {"ok": False, "detail": "清单缺失"}
        reasons.append("delivery_manifest.json 缺失")
        return done()
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        files = manifest["files"]
        if not isinstance(files, dict) or not files:
            raise ValueError("files 清单为空或类型不符")
    except (OSError, ValueError, KeyError) as e:
        checks["integrity"] = {
            "ok": False, "detail": "清单不可解析：%s" % e}
        checks["sha"] = {"ok": False, "detail": "清单不可解析"}
        checks["identity"] = {"ok": False,
                              "detail": "清单不可解析"}
        checks["freshness"] = {"ok": False,
                               "detail": "清单不可解析"}
        reasons.append("清单不可解析：%s" % e)
        manifest = None
        return done()
    # ---- 完整性：文件齐备、大小一致、db integrity_check ----
    bad = []
    for rel, spec in files.items():
        p = bundle_dir / rel
        if not p.exists():
            bad.append("%s 缺失" % rel)
            continue
        if p.stat().st_size != spec.get("size"):
            bad.append("%s 大小不符" % rel)
        if rel.endswith(".db") and not _integrity_of_db(p):
            bad.append("%s integrity_check 非 ok" % rel)
    checks["integrity"] = {
        "ok": not bad,
        "detail": "；".join(bad) if bad else
        "清单 %d 文件齐备、大小一致、db 完整性 ok" % len(files)}
    if bad:
        reasons.extend(bad)
    # ---- SHA：逐文件复算对清单 ----
    bad = []
    for rel, spec in files.items():
        p = bundle_dir / rel
        if not p.exists():
            continue
        if sha256_file(p) != spec.get("sha256"):
            bad.append("%s SHA 不符" % rel)
    checks["sha"] = {
        "ok": not bad,
        "detail": "；".join(bad) if bad else "逐文件 SHA 与清单一致"}
    if bad:
        reasons.extend(bad)
    # ---- 身份链：清单 ↔ provenance ↔ meta ↔ 快照四方交叉 ----
    bad = []
    version = manifest.get("snapshot_version")
    prov = None
    meta = None
    try:
        prov = json.loads((bundle_dir / "provenance.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        bad.append("provenance 不可解析：%s" % e)
    snap_rel = "snapshots/pool_snapshot_v%s.db" % version
    meta_rel = "snapshots/pool_snapshot_v%s.meta.json" % version
    if snap_rel not in files or meta_rel not in files:
        bad.append("清单缺快照或 meta 条目（v%s）" % version)
    else:
        try:
            meta = json.loads((bundle_dir / meta_rel)
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            bad.append("meta 不可解析：%s" % e)
    if prov is not None:
        if prov.get("snapshot_version") != version:
            bad.append("provenance.snapshot_version=%r ≠ 清单 %r"
                       % (prov.get("snapshot_version"), version))
        if manifest.get("bundle_version") != version:
            bad.append("清单 bundle_version=%r ≠ snapshot_"
                       "version %r"
                       % (manifest.get("bundle_version"), version))
        if prov.get("delivery_id") is not None and \
                manifest.get("delivery_id") is not None and \
                prov["delivery_id"] != manifest["delivery_id"]:
            bad.append("delivery_id 清单与 provenance 不一致")
        pw = bundle_dir / "pool_work.db"
        if pw.exists() and prov.get("pool_work_sha256") != \
                sha256_file(pw):
            bad.append("pool_work SHA 与 provenance 不一致")
        if prov.get("trial_sha256") is not None:
            t = bundle_dir / "trial.db"
            if not t.exists():
                bad.append("provenance 声明 trial 展品但 bundle "
                           "内 trial.db 缺失")
            elif sha256_file(t) != prov["trial_sha256"]:
                bad.append("trial.db SHA 与 provenance trial "
                           "组不一致")
    if meta is not None:
        if meta.get("version") != version:
            bad.append("meta.version=%r ≠ 清单 %r"
                       % (meta.get("version"), version))
        if prov is not None and \
                prov.get("snapshot_sha256") != meta.get("sha256"):
            bad.append("快照 SHA：provenance 与 meta 不一致")
        if manifest.get("content_digest_total") != \
                (meta.get("content_digest") or {}).get("total"):
            bad.append("content_digest_total 清单与 meta 不一致")
        if manifest.get("source_counts") != \
                meta.get("source_counts"):
            bad.append("source_counts 清单与 meta 不一致")
        chk = delivery.verify_snapshot(bundle_dir / snap_rel,
                                       bundle_dir / meta_rel)
        if chk["status"] != "VALID":
            bad.append("快照 verify 非 VALID：%s" % chk["reasons"])
    checks["identity"] = {
        "ok": not bad,
        "detail": "；".join(bad) if bad else
        "清单/provenance/meta/快照四方交叉一致（v%s）" % version}
    if bad:
        reasons.extend(bad)
    # ---- 新鲜度：datastate 现行口径对 bundle 内副本判定 ----
    from market_first.terminal import datastate
    pw_status = datastate.assess_pool_work(
        bundle_dir / "pool_work.db", thresholds=thresholds,
        today=today)
    tr_status = datastate.assess_trial_db(
        bundle_dir / "trial.db", thresholds=thresholds, now=now)
    fresh_bad = []
    if pw_status.state != datastate.READY:
        fresh_bad.append("pool_work 判定 %s（%s）"
                         % (pw_status.state, pw_status.detail))
    if tr_status.state not in (datastate.READY, datastate.STALE):
        fresh_bad.append("trial 判定 %s（%s）"
                         % (tr_status.state, tr_status.detail))
    detail = "pool_work=%s，trial=%s" % (pw_status.state,
                                         tr_status.state)
    if tr_status.state == datastate.STALE:
        detail += ("（trial 过期为呈现口径，不阻断 pool 交付，"
                     "见模块文档）")
    checks["freshness"] = {
        "ok": not fresh_bad,
        "detail": "；".join(fresh_bad) if fresh_bad else detail}
    if fresh_bad:
        reasons.extend(fresh_bad)
    return done()


# ------------------------------------------------------------------
# 传输层（本批实测本地目录模拟仓；GitHub 为适配层未实测）
# ------------------------------------------------------------------

class TransportError(DeliveryError):
    pass


def _safe_rel(rel: str) -> str:
    parts = [p for p in rel.replace("\\", "/").split("/")
             if p not in ("", ".")]
    if any(p == ".." for p in parts) or not parts:
        raise TransportError("非法相对路径：%r" % rel)
    return "/".join(parts)


class LocalDirTransport:
    """本地目录模拟仓：root 下按 relpath 落文件，put 走
    tmp+replace 原子落位。用于 dry-run/隔离实测，语义与
    GitHub 逐文件推送等价（无跨文件事务、清单最后到达
    才算提交）。"""

    def __init__(self, root):
        self.root = Path(root)

    def _path(self, rel):
        return self.root / _safe_rel(rel)

    def get(self, rel):
        p = self._path(rel)
        if not p.exists():
            return None
        return p.read_bytes()

    def put(self, rel, data: bytes):
        p = self._path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp-%d" % os.getpid())
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return True


class GitHubTransport:
    """私有仓 GitHub Contents API 传输（适配 sync_8502
    _github 的传输与读回函数，延迟 import）。

    **本批未对真实远端执行**：仅供生产接入阶段在单独批准
    后启用；凭证经 sync 脚本既有连接器通道（gh_api
    surrogate），本类不接触明文 token。逐文件 PUT 的
    幂等/重试/读回核对复用 sync._put_file_contents。
    """

    def __init__(self, repo=DEFAULT_DATA_REPO,
                 branch=DEFAULT_BRANCH):
        self.repo = repo
        self.branch = branch

    def _sync(self):
        import sync_8502_github as sync
        return sync

    def get(self, rel):
        import base64
        sync = self._sync()
        rel = _safe_rel(rel)
        try:
            r = sync.api(
                "GET", "/repos/%s/contents/%s?ref=%s"
                % (self.repo, rel, self.branch))
        except Exception:
            return None
        if not isinstance(r, dict) or "content" not in r:
            return None
        return base64.b64decode(r["content"])

    def put(self, rel, data: bytes):
        import base64
        import hashlib as _hl
        sync = self._sync()
        rel = _safe_rel(rel)
        blob_sha = _hl.sha1(
            b"blob %d\0" % len(data) + data).hexdigest()
        payload = {"message": "8502 数据交付：%s" % rel,
                   "content": base64.b64encode(data).decode(),
                   "branch": self.branch}
        rsha = sync.remote_sha(rel, repo=self.repo)
        if rsha:
            payload["sha"] = rsha
        sync._put_file_contents(rel, self.repo, payload, blob_sha)
        return True


# ------------------------------------------------------------------
# 推送（数据先行、清单最后；R10 轮换前置校验）
# ------------------------------------------------------------------

def _verify_remote_generation(transport, prefix: str,
                              manifest_bytes: bytes):
    """按清单逐文件校验远端一代的完整性（R10 前置）。
    返回 (ok, reason, manifest)。"""
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        files = manifest["files"]
    except (ValueError, KeyError, UnicodeDecodeError) as e:
        return False, "远端清单不可解析：%s" % e, None
    for rel, spec in files.items():
        data = transport.get("%s/%s" % (prefix, rel))
        if data is None:
            return False, "远端当前代文件缺失：%s" % rel, None
        if len(data) != spec.get("size"):
            return False, "远端当前代 %s 大小不符" % rel, None
        if hashlib.sha256(data).hexdigest() != spec.get(
                "sha256"):
            return False, "远端当前代 %s SHA 不符" % rel, None
    return True, "", manifest


def push_bundle(bundle_dir, transport, *,
                prefix=DEFAULT_REMOTE_PREFIX) -> dict:
    """把一代 bundle 推到传输目标（prefix 当前代）。

    顺序：R10 轮换前置校验 → 旧代完好才轮换进 prev/（prev
    清单最后落）→ 新代数据文件逐个推送并逐个读回核 SHA →
    清单最后推送并读回核对（提交点）。任一读回不符返回
    FAILED（清单未推则本代未提交，远端消费侧仍认旧代或
    回退 prev）。调用方须先经 verify_bundle 门禁，本函数
    只对清单自洽做最低限度复核（清单不可解析即拒绝）。
    """
    bundle_dir = Path(bundle_dir)
    prefix = _safe_rel(prefix)
    mpath = bundle_dir / MANIFEST_NAME
    if not mpath.exists():
        raise DeliveryError("bundle 清单缺失，拒绝推送")
    manifest_bytes = mpath.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    files = manifest["files"]
    notes = []
    rotated = False
    cur = transport.get("%s/%s" % (prefix, MANIFEST_NAME))
    if cur is not None:
        ok, why, old_manifest = _verify_remote_generation(
            transport, prefix, cur)
        if ok:
            for rel in old_manifest["files"]:
                data = transport.get("%s/%s" % (prefix, rel))
                if data is not None:
                    transport.put("%s/prev/%s" % (prefix, rel),
                                  data)
            transport.put("%s/prev/%s" % (prefix, MANIFEST_NAME),
                          cur)
            rotated = True
        else:
            notes.append(
                "R10：远端当前代校验不过（%s），保留旧 prev、"
                "不轮换，新代照常覆盖当前代" % why)
    for rel in files:
        data = (bundle_dir / rel).read_bytes()
        transport.put("%s/%s" % (prefix, rel), data)
        back = transport.get("%s/%s" % (prefix, rel))
        if back is None or hashlib.sha256(back).hexdigest() != \
                files[rel]["sha256"]:
            return {"status": "FAILED",
                    "reason": "推送读回核验不符：%s" % rel,
                    "rotated_prev": rotated, "notes": notes}
    transport.put("%s/%s" % (prefix, MANIFEST_NAME),
                  manifest_bytes)
    back = transport.get("%s/%s" % (prefix, MANIFEST_NAME))
    if back != manifest_bytes:
        return {"status": "FAILED",
                "reason": "清单推送读回不一致（提交点未确认）",
                "rotated_prev": rotated, "notes": notes}
    return {"status": "PUSHED",
            "snapshot_version": manifest.get("snapshot_version"),
            "rotated_prev": rotated, "notes": notes,
            "files": len(files)}
