# -*- coding: utf-8 -*-
"""Cloud 侧数据拉取层（最后一公里隔离实施，R7 裁定 (ii)
新增件）。

背景：R7 裁定 bundle 改投私有仓后，Streamlit Cloud 应用
无法再从部署仓检出直接读到 trial_runtime/（原设计 §七
「零改动命中」的前提消失）。本层补上这段：应用启动/刷新
时从私有仓按清单拉取 bundle → 逐文件验 SHA 与身份链 →
原子落入本地 trial_runtime 布局（当前代 + 上一代）→
datastate 经现行路径解析（paths.runtime_dir()）零改动
命中、六态口径不变。与原 §七 契约的差异逐项见实施
文档（要点：落点由「部署仓检出目录」变为「运行时可写
的本地缓存目录」；代际选择由读时校验前置门改为安装时
校验，读时回退上一代不再存在——回退语义 = 保留最近
一代已验安装；Cloud 侧对缓存目录有写权这一事实只属
拉取层，页面/判定层仍全程只读）。

凭证纪律：拉取凭证只从 Streamlit secrets 读取（键名
约定见下），代码内不写任何真实凭证值；本地/测试可用
环境变量注入同一组键。secrets 键名约定：
  data_repo         私有仓 "owner/name"（如
                    tylerrmax/paper-sim-8502-data）
  data_repo_branch  分支（缺省 master）
  data_repo_token   具该仓只读权限的 token
  data_repo_prefix  仓内前缀（缺省 trial_runtime）
环境变量同义：MF_DATA_REPO / MF_DATA_REPO_BRANCH /
MF_DATA_REPO_TOKEN / MF_DATA_REPO_PREFIX。

诚实纪律：无凭证/拉取失败/校验失败一律返回明确 status
并留痕（pull_log.jsonl，best-effort），本地既有代保持
不动，页面经 datastate 如实呈现（缺失显缺失、过期显
过期）；本层绝不以不明来源数据填充、绝不静默把撕裂的
当前代当好代。当前代撕裂且上一代完好时，先恢复上一代
（RECOVERED_FROM_PREV），再视远端情况决定是否继续拉取。

接入点（须单独批准，本批未改任何应用入口）：应用启动
时调用一次 ensure_data() 即可，例如在
model_terminal_app.py 顶部、任何页面读数之前：
    from market_first.terminal import cloudpull
    cloudpull.ensure_data()

认证探针（cloudpull 状态语义修复批，2026-12-06）：
raw.githubusercontent.com 对私有仓在凭证无效/已撤销/
已过期时同样答 404 而非 401，raw 路径上「认证失败」
与「文件不存在」不可区分——已失效凭证曾恒报
REMOTE_MISSING（B轨验收 §2 实证）。修复：github_fetch
构造的 fetch 附带 auth_probe（仓元数据端点探针，结果
只来自 GitHub 应答、调用方无从覆盖）；清单拉取为
None 时 pull_bundle 先问探针：探针确认已认证才落
REMOTE_MISSING，认证/授权失败一律 FETCH_FAILED 并在
detail 明示，远端实况未知不得按远端为空处理。注入式
fetch（测试/本地模拟）无探针属性，维持原语义。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from cloud_data import bundle as bundle_mod
from cloud_data.bundle import MANIFEST_NAME, _safe_rel
from cloud_data.delivery import now_iso
from market_first.terminal import paths

DEFAULT_PREFIX = bundle_mod.DEFAULT_REMOTE_PREFIX
DEFAULT_BRANCH = bundle_mod.DEFAULT_BRANCH

_SECRET_KEYS = ("data_repo", "data_repo_branch",
                "data_repo_token", "data_repo_prefix")
_ENV_KEYS = {"data_repo": "MF_DATA_REPO",
             "data_repo_branch": "MF_DATA_REPO_BRANCH",
             "data_repo_token": "MF_DATA_REPO_TOKEN",
             "data_repo_prefix": "MF_DATA_REPO_PREFIX"}


class PullError(Exception):
    """拉取传输失败（非 404 的网络/HTTP 错误）。"""


# ------------------------------------------------------------------
# 配置与凭证（只读 secrets / env，绝不落明文到日志）
# ------------------------------------------------------------------

def _from_secrets() -> dict:
    out = {}
    try:
        import streamlit as st
        secrets = st.secrets
    except Exception:  # noqa: BLE001 - 无 streamlit/无 secrets 文件
        return out
    for key in _SECRET_KEYS:
        try:
            val = secrets.get(key)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - secrets 读取异常按缺失
            val = None
        if val:
            out[key] = str(val)
    return out


def resolve_config(explicit: dict = None):
    """解析拉取配置：explicit > Streamlit secrets > 环境
    变量。repo/token 任一缺失返回 None（无凭证口径）。"""
    cfg = {}
    for key in _SECRET_KEYS:
        val = None
        if explicit and explicit.get(key):
            val = str(explicit[key])
        if val is None:
            val = _from_secrets().get(key)
        if val is None:
            env = os.environ.get(_ENV_KEYS[key])
            if env:
                val = env
        if val is not None:
            cfg[key] = val
    if not cfg.get("data_repo") or not cfg.get("data_repo_token"):
        return None
    cfg.setdefault("data_repo_branch", DEFAULT_BRANCH)
    cfg.setdefault("data_repo_prefix", DEFAULT_PREFIX)
    return cfg


def github_fetch(cfg: dict):
    """构造 GitHub raw 拉取函数 fetch(rel) -> bytes|None。

    404 返回 None；其余 HTTP/网络错误抛 PullError。token
    只进请求头，不落日志/结果。

    注意：raw 端点的 404 对私有仓是歧义的——文件不存在
    与凭证无效/已撤销/已过期（GitHub 不给 401）在 raw
    路径上同形。故 fetch 附带 auth_probe 属性：以仓元
    数据端点（GET /repos/{repo}）判别凭证与仓的可见性，
    返回 "ok" / "unauthenticated"（401）/ "forbidden"
    （403）/ "invisible"（404），传输层错误抛 PullError。
    探针结果只来自 GitHub 应答，不接受任何调用方参数。
    """
    repo = cfg["data_repo"]
    branch = cfg.get("data_repo_branch", DEFAULT_BRANCH)
    token = cfg["data_repo_token"]

    def _open(url: str):
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer %s" % token,
            "User-Agent": "8502-cloud-data-pull"})
        return urllib.request.urlopen(req, timeout=30)

    def fetch(rel: str):
        rel = _safe_rel(rel)
        url = "https://raw.githubusercontent.com/%s/%s/%s" % (
            repo, branch, rel)
        try:
            with _open(url) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise PullError("拉取 %s 失败：HTTP %s"
                            % (rel, e.code)) from e
        except urllib.error.URLError as e:
            raise PullError("拉取 %s 失败：%s"
                            % (rel, e.reason)) from e

    def auth_probe() -> str:
        url = "https://api.github.com/repos/%s" % repo
        try:
            with _open(url) as resp:
                resp.read()
            return "ok"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return "unauthenticated"
            if e.code == 403:
                return "forbidden"
            if e.code == 404:
                return "invisible"
            raise PullError("认证探针失败：HTTP %s"
                            % e.code) from e
        except urllib.error.URLError as e:
            raise PullError("认证探针失败：%s"
                            % e.reason) from e

    fetch.auth_probe = auth_probe
    return fetch


# ------------------------------------------------------------------
# 本地代际管理（当前代在 runtime 根、上一代在 prev/）
# ------------------------------------------------------------------

def _generation_ok(directory: Path):
    """校验一个目录内一代的完整性/身份（新鲜度只报告）。
    返回 (ok, manifest|None, detail)。无清单 = 无代际。"""
    directory = Path(directory)
    if not (directory / MANIFEST_NAME).exists():
        return False, None, "无清单（无已验代际）"
    res = bundle_mod.verify_bundle(directory,
                                   strict_freshness=False)
    manifest = res.get("manifest")
    if manifest is None:
        return False, None, "清单不可解析"
    for name in ("integrity", "sha", "identity"):
        if not res["checks"][name]["ok"]:
            return False, manifest, "%s 检不过：%s" % (
                name, res["checks"][name]["detail"])
    return True, manifest, "完整性/身份校验通过"


def _rotate_current_to_prev(runtime: Path, manifest: dict):
    """把当前代文件移入 prev/（数据文件先行、清单最后）。
    prev 旧内容整代替换。仅在当前代已验完好时调用。"""
    prev = runtime / "prev"
    if prev.exists():
        shutil.rmtree(prev)
    prev.mkdir(parents=True)
    for rel in manifest["files"]:
        src = runtime / rel
        if src.exists():
            dst = prev / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
    src = runtime / MANIFEST_NAME
    if src.exists():
        os.replace(src, prev / MANIFEST_NAME)


def _restore_prev(runtime: Path, prev_manifest: dict):
    """上一代字节复制回当前代落点（数据文件先行、清单
    最后；prev 本体保留不动）。"""
    prev = runtime / "prev"
    for rel in prev_manifest["files"]:
        src = prev / rel
        if src.exists():
            dst = runtime / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    src = prev / MANIFEST_NAME
    if src.exists():
        shutil.copyfile(src, runtime / MANIFEST_NAME)


def _install_staging(runtime: Path, staging: Path,
                     new_manifest: dict) -> dict:
    """把 staging 内已验一代原子落入 runtime 当前代。

    轮换（R10 镜像口径）：当前代已验完好才轮换进 prev/；
    当前代撕裂则保留旧 prev、不轮换（notes 落字），新代
    照常覆盖。落位顺序：数据文件先行、清单最后（提交
    点）。中途异常：已落位文件不回滚（prev 仍在，下一轮
    拉取可按撕裂恢复），异常如实上抛为 FAILED 结果。
    """
    notes = []
    rotated = False
    cur_manifest_path = runtime / MANIFEST_NAME
    if cur_manifest_path.exists():
        ok, cur_manifest, why = _generation_ok(runtime)
        if ok:
            _rotate_current_to_prev(runtime, cur_manifest)
            rotated = True
        else:
            notes.append("当前代校验不过（%s）：按 R10 镜像"
                         "口径保留旧 prev、不轮换" % why)
    for rel in new_manifest["files"]:
        src = staging / rel
        dst = runtime / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
    os.replace(staging / MANIFEST_NAME,
               runtime / MANIFEST_NAME)
    return {"rotated_prev": rotated, "notes": notes}


def _log(runtime: Path, event: dict) -> None:
    event = dict(event)
    event["ts"] = now_iso()
    try:
        with open(runtime / "pull_log.jsonl", "a",
                  encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 留痕失败不阻断拉取，status 本身即结论载体


# ------------------------------------------------------------------
# 拉取主流程
# ------------------------------------------------------------------

def pull_bundle(runtime_dir=None, *, config: dict = None,
                fetch=None, force: bool = False) -> dict:
    """按清单拉取最新一代并落位本地 runtime。

    fetch 可注入（测试/本地模拟）：fetch(rel)->bytes|None，
    rel 为仓内路径（已含 prefix）。未注入时按 config（或
    resolve_config()）构造 GitHub 拉取；无凭证返回
    NO_CREDENTIALS（本地若当前代撕裂且上一代完好，先恢复
    上一代并在 status 中如实标注 recovered）。
    status 全集：NO_CREDENTIALS / REMOTE_MISSING /
    FETCH_FAILED / REJECTED / UP_TO_DATE / INSTALLED /
    RECOVERED_FROM_PREV / TORN_NO_PREV。
    """
    runtime = Path(runtime_dir) if runtime_dir \
        else paths.runtime_dir()
    runtime.mkdir(parents=True, exist_ok=True)
    prefix = DEFAULT_PREFIX
    result = {"status": None, "runtime": str(runtime)}

    def finish(status, **kw):
        result.update(kw)
        result["status"] = status
        _log(runtime, {"event": "pull", **result})
        return result

    # 0) 本地当前代健康先行：撕裂先恢复上一代（不依赖网络）
    recovered = False
    cur_ok, cur_manifest, cur_why = _generation_ok(runtime)
    if not cur_ok and (runtime / MANIFEST_NAME).exists():
        prev_ok, prev_manifest, _ = _generation_ok(
            runtime / "prev")
        if prev_ok:
            _restore_prev(runtime, prev_manifest)
            recovered = True
            cur_ok, cur_manifest, cur_why = _generation_ok(
                runtime)
            result["recovered_from_prev"] = \
                prev_manifest.get("snapshot_version")
        else:
            result["local_torn"] = cur_why
    # 1) 拉取通道就绪
    if fetch is None:
        cfg = config if config is not None \
            else resolve_config()
        if cfg is None:
            if recovered:
                return finish("RECOVERED_FROM_PREV")
            if result.get("local_torn"):
                return finish("TORN_NO_PREV")
            return finish(
                "NO_CREDENTIALS",
                detail="Streamlit secrets/环境变量未提供数据"
                       "仓凭证，页面按本地既有数据经 datastate "
                       "如实判定（缺失显缺失）")
        prefix = cfg.get("data_repo_prefix", DEFAULT_PREFIX)
        fetch = github_fetch(cfg)
    # 2) 远端清单（提交点工件先行）
    try:
        remote_manifest_bytes = fetch(
            "%s/%s" % (prefix, MANIFEST_NAME))
    except PullError as e:
        if recovered:
            return finish("RECOVERED_FROM_PREV",
                          detail="远端拉取失败：%s" % e)
        return finish("FETCH_FAILED", detail=str(e))
    if remote_manifest_bytes is None:
        # raw 404 对私有仓歧义（文件不存在 vs 凭证失效同
        # 形）：fetch 带认证探针时先判别，探针未确认已认
        # 证一律 FETCH_FAILED，远端实况未知不得按远端为
        # 空处理；无探针的注入式 fetch 维持原语义。
        probe = getattr(fetch, "auth_probe", None)
        if probe is not None:
            try:
                outcome = probe()
            except PullError as e:
                if recovered:
                    return finish("RECOVERED_FROM_PREV",
                                  detail="远端认证探针失败："
                                         "%s" % e)
                return finish("FETCH_FAILED", detail=str(e))
            if outcome != "ok":
                detail = {
                    "unauthenticated":
                        "远端认证失败：凭证无效或已撤销/"
                        "已过期（认证探针 HTTP 401），远端"
                        "实况未知，不得按远端为空处理",
                    "forbidden":
                        "远端认证/授权被拒（认证探针 HTTP "
                        "403）：凭证权限不足，远端实况未知，"
                        "不得按远端为空处理",
                    "invisible":
                        "目标仓对当前凭证不可见（认证探针 "
                        "HTTP 404）：仓名或凭证授权范围不"
                        "符，远端实况未知，不得按远端为空"
                        "处理",
                }.get(outcome,
                      "远端认证探针结论异常：%s" % outcome)
                if recovered:
                    return finish("RECOVERED_FROM_PREV",
                                  detail=detail)
                return finish("FETCH_FAILED", detail=detail)
        if recovered:
            return finish("RECOVERED_FROM_PREV",
                          detail="远端清单缺失")
        return finish("REMOTE_MISSING",
                      detail="私有仓内无交付清单（数据通道尚未"
                             "推送或前缀配置不符）")
    try:
        remote_manifest = json.loads(
            remote_manifest_bytes.decode("utf-8"))
        remote_files = remote_manifest["files"]
    except (ValueError, KeyError, UnicodeDecodeError) as e:
        return finish("REJECTED",
                      detail="远端清单不可解析：%s" % e)
    # 3) 已是最新代：本地清单字节与远端一致且当前代完好
    local_manifest_path = runtime / MANIFEST_NAME
    if not force and cur_ok and \
            local_manifest_path.exists() and \
            local_manifest_path.read_bytes() == \
            remote_manifest_bytes:
        return finish(
            "UP_TO_DATE",
            snapshot_version=cur_manifest.get(
                "snapshot_version"))
    # 4) 逐文件下载到 staging（中断不留半成品）
    # staging 目录每次唯一（PID+线程+uuid）：Streamlit 多会话
    # 同进程共享 PID，并发拉取共用 ".pull-staging-<pid>" 会互
    # 相 rmtree/os.replace 致对方文件消失（Errno 2 落位失败）。
    staging = runtime / (".pull-staging-%d-%d-%s"
                         % (os.getpid(), threading.get_ident(),
                            uuid.uuid4().hex[:12]))
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        for rel in remote_files:
            _safe_rel(rel)
            data = fetch("%s/%s" % (prefix, rel))
            if data is None:
                shutil.rmtree(staging, ignore_errors=True)
                return finish(
                    "FETCH_FAILED",
                    detail="远端文件缺失：%s（清单已达而文件"
                           "未达，本地当前代未动）" % rel)
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        (staging / MANIFEST_NAME).write_bytes(
            remote_manifest_bytes)
    except PullError as e:
        shutil.rmtree(staging, ignore_errors=True)
        return finish("FETCH_FAILED", detail=str(e))
    # 5) staging 全验（完整性/SHA/身份链；新鲜度只报告）
    chk = bundle_mod.verify_bundle(staging,
                                   strict_freshness=False)
    hard_ok = all(chk["checks"][n]["ok"]
                  for n in ("integrity", "sha", "identity"))
    if not hard_ok:
        shutil.rmtree(staging, ignore_errors=True)
        return finish(
            "REJECTED",
            detail="远端一代校验不过，拒绝落位（本地当前代"
                   "未动）：%s" % "；".join(chk["reasons"]),
            checks=chk["checks"])
    # 6) 原子落位（轮换 + 数据先行 + 清单最后）
    try:
        installed = _install_staging(runtime, staging,
                                     remote_manifest)
    except OSError as e:
        shutil.rmtree(staging, ignore_errors=True)
        return finish("FETCH_FAILED",
                      detail="落位失败：%s（prev 保留，下一轮"
                             "拉取可恢复）" % e)
    shutil.rmtree(staging, ignore_errors=True)
    _ver = remote_manifest.get("snapshot_version")
    _did = remote_manifest.get("delivery_id")
    _detail = ("已落位交付一代（快照 v%s），落位前校验通过"
               "（完整性/SHA/身份链）" % _ver)
    if _did:
        _detail += "；delivery_id：%s" % _did
    return finish(
        "INSTALLED",
        detail=_detail,
        snapshot_version=_ver,
        freshness=chk["checks"]["freshness"]["detail"],
        **installed)


def ensure_data(runtime_dir=None, **kw) -> dict:
    """应用启动/刷新入口：解析凭证并拉取最新一代。

    返回 pull_bundle 的结果 dict；调用方（页面层）无需
    处理异常——本函数不外抛（配置/网络/校验问题全部落
    status），页面随后经 datastate 读本地落位结果如实
    呈现。接入方式见模块文档（须单独批准后改应用入口）。
    """
    try:
        return pull_bundle(runtime_dir, **kw)
    except Exception as e:  # noqa: BLE001 - 启动入口不外抛
        return {"status": "FETCH_FAILED",
                "detail": "拉取层未预料异常：%s" % e}
