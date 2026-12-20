# -*- coding: utf-8 -*-
"""案 B 数据通道独立入口（最后一公里隔离实施）。

触发口径（设计 §二，只落字、本批不注册任何 cron）：
本入口设计为**链式触发**——龙虎榜例程（工作日 19:17:03
触发）INGESTED 成功后，由例程侧依次调用生成器（cloud_data
.cli snapshot → workcopy）与本入口（组装 → 门禁 → 推送），
链式完成时点约 19:25（设计 §二.2 时点订正：例程 19:17:03
才触发，「19:15 前完成」为笔误，以本口径为准）。调度启用
须单独批准；本入口可独立单跑，默认 dry 模式（本地模拟
仓），真实远端推送在本隔离实施阶段**未启用**（--repo 只
输出推送计划、不发网络请求）。

门禁：推送前必过 cloud_data.bundle.verify_bundle 轻量
数据门禁（完整性/SHA/身份链/新鲜度四检）。**门禁边界
（审计必办落字）：该门禁只证明完整性、来源身份与
新鲜度，不证明语义正确性，不宣称等同 pytest 全量
门禁。** 任一检失败 → 零推送、exit 2、留痕
（<runtime>/data_push_log.jsonl，写失败降级 stderr）。

目标仓（R7 裁定 (ii)）：私有仓。默认仓名经
DataChannelConfig 注入（默认 = sync_8502_github
.DATA_REPO 既有私有仓 tylerrmax/paper-sim-8502-data 的
独立前缀 trial_runtime/，与该仓既有 sim.db/strategy.yaml
落点互不重叠）；备选「新建专用私有数据仓」的取舍理由见
实施文档（结论：复用既有私有仓+独立前缀——仓已存在、
凭证通道与读回留痕已跑通，新建仓只增加 Cloud 拉取侧的
第二套凭证面；若后续要更强隔离再迁仓，配置项可改）。

用法（全部路径显式注入，无生产默认值）：
  python -m cloud_data.push_data \
      --runtime <生产侧 runtime 目录> \
      --snapshots <快照目录> \
      --bundle-dir <组装 staging 目录> \
      --remote-dir <本地模拟仓根> [--generator-build <HEAD>]
  python -m cloud_data.push_data ... --plan-only
      （只组装+门禁+打印目标仓推送计划，不落任何远端）

退出码：0 组装+门禁+推送（或计划）完成；2 门禁拒绝/
组装失败/推送失败（原因打印 stderr 并留痕）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from cloud_data import bundle as bundle_mod
from cloud_data.delivery import now_iso


@dataclass
class DataChannelConfig:
    """数据通道目标配置（配置项注入，不写死在调用点）。"""
    repo: str = bundle_mod.DEFAULT_DATA_REPO
    branch: str = bundle_mod.DEFAULT_BRANCH
    prefix: str = bundle_mod.DEFAULT_REMOTE_PREFIX

    @classmethod
    def from_env(cls) -> "DataChannelConfig":
        d = cls()
        return cls(
            repo=os.environ.get("CD_DATA_REPO", d.repo),
            branch=os.environ.get("CD_DATA_BRANCH", d.branch),
            prefix=os.environ.get("CD_DATA_PREFIX", d.prefix))


def _log(runtime_dir: Path, event: dict) -> None:
    event = dict(event)
    event["ts"] = now_iso()
    log = Path(runtime_dir) / "data_push_log.jsonl"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as e:
        print("警告：数据通道留痕写入失败（%s）：%s"
              % (log, e), file=sys.stderr)


def run(runtime_dir, snapshots_dir, bundle_dir, *,
        remote_dir=None, plan_only=False,
        config: DataChannelConfig = None,
        generator_build=None, after_lhb=False,
        pilot_dir=None) -> dict:
    """组装 → 门禁 → （计划 | 本地模拟仓推送）全链。

    门禁不过：零推送、返回 status=GATE_REJECTED。
    plan_only：返回推送计划（目标仓/前缀/文件数/总字节），
    不接触任何传输。remote_dir：LocalDirTransport 模拟仓
    实推（隔离实测路径）。pilot_dir：试点档案源目录，未
    指定时按 paths.PILOT_DIR 自动解析（本地 goals 下试点
    目录）；源缺失时本代不含试点档案（见 bundle 组装），
    不阻断交付。
    """
    runtime_dir = Path(runtime_dir)
    config = config or DataChannelConfig.from_env()
    if pilot_dir is None:
        try:
            from market_first.terminal import paths as _paths
            pilot_dir = _paths.PILOT_DIR
        except Exception:
            pilot_dir = None
    asm = bundle_mod.assemble_bundle(
        runtime_dir, snapshots_dir, bundle_dir,
        generator_build=generator_build, pilot_dir=pilot_dir)
    _log(runtime_dir,
         {"event": "assemble", "status": asm["status"],
          "snapshot_version": asm.get("snapshot_version"),
          "reason": asm.get("reason"),
          "after_lhb": bool(after_lhb)})
    if asm["status"] != "ASSEMBLED":
        return {"status": "ASSEMBLE_FAILED", "reason":
                asm.get("reason"), "assemble": asm}
    gate = bundle_mod.verify_bundle(bundle_dir)
    _log(runtime_dir, {"event": "gate", "status": gate["status"],
                       "reasons": gate["reasons"]})
    if gate["status"] != "PASS":
        return {"status": "GATE_REJECTED",
                "reason": "轻量数据门禁未过：%s"
                          % "；".join(gate["reasons"]),
                "gate": gate}
    manifest = gate["manifest"]
    total = sum(s["size"] for s in manifest["files"].values())
    plan = {"repo": config.repo, "branch": config.branch,
            "prefix": config.prefix,
            "snapshot_version": manifest["snapshot_version"],
            "files": len(manifest["files"]), "bytes": total}
    if plan_only or remote_dir is None:
        return {"status": "PLANNED", "plan": plan, "gate": gate,
                "pilot_note": asm.get("pilot_note")}
    transport = bundle_mod.LocalDirTransport(remote_dir)
    pushed = bundle_mod.push_bundle(
        bundle_dir, transport, prefix=config.prefix)
    _log(runtime_dir, {"event": "push", **pushed})
    if pushed["status"] != "PUSHED":
        return {"status": "PUSH_FAILED", "reason":
                pushed.get("reason"), "push": pushed,
                "plan": plan}
    return {"status": "PUSHED", "plan": plan, "push": pushed,
            "gate": gate, "pilot_note": asm.get("pilot_note")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cloud_data.push_data")
    ap.add_argument("--runtime", required=True)
    ap.add_argument("--snapshots", required=True)
    ap.add_argument("--bundle-dir", required=True)
    ap.add_argument("--remote-dir",
                    help="本地模拟仓根目录（隔离实测用）")
    ap.add_argument("--plan-only", action="store_true",
                    help="只组装+门禁+打印推送计划")
    ap.add_argument("--after-lhb", action="store_true",
                    help="链式触发标记（龙虎榜例程成功后调用；"
                         "仅留痕，无行为差异，调度未启用）")
    ap.add_argument("--generator-build",
                    default=os.environ.get("CD_GENERATOR_BUILD"))
    ap.add_argument("--pilot-dir",
                    help="试点档案源目录（缺省按 paths.PILOT_DIR "
                         "自动解析）")
    args = ap.parse_args(argv)
    out = run(args.runtime, args.snapshots, args.bundle_dir,
              remote_dir=args.remote_dir,
              plan_only=args.plan_only,
              generator_build=args.generator_build,
              after_lhb=args.after_lhb,
              pilot_dir=args.pilot_dir)
    print(json.dumps(out, ensure_ascii=False, indent=2,
                     default=str))
    return 0 if out["status"] in ("PUSHED", "PLANNED") else 2


if __name__ == "__main__":
    sys.exit(main())
