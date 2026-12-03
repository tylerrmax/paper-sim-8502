"""MF-41 单标的全链路贯通试点（东方精工 002611）既有真实链
纳入终端：只读加载试点档案文件，数值以档案落字为准，不重算、
不改写。T+5 口径含 2026-12-01 术语修正（锚点最大不利变动
与峰谷最大回撤双口径）。
"""
from __future__ import annotations

import json
from pathlib import Path

from market_first.terminal import paths


def _load(name: str):
    p = paths.PILOT_DIR / name
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def mf41_entry() -> dict | None:
    tracking = _load("pilot_tracking.json")
    if tracking is None:
        return None
    validation = _load("validation.json") or {}
    checkpoints = []
    for c in tracking.get("checkpoints", []):
        item = {
            "point": c["point"], "due": c.get("due"),
            "status": c["status"],
            "stock_close": c.get("stock_close"),
            "stock_ret_pct": c.get("stock_ret_pct"),
            "benchmark_close": c.get("benchmark_close"),
            "benchmark_ret_pct": c.get("benchmark_ret_pct"),
            "excess_ret_pct": c.get("excess_ret_pct"),
            "max_drawdown_close_pct": c.get("max_drawdown_pct"),
            "source": c.get("source"),
        }
        if c["point"] == "T+5" and c["status"] == "completed":
            # 术语修正（MF-41-T+5观察报告-20261201 修正节）：
            # 峰谷盘中最大回撤 -12.05%，与收盘口径 -10.02%
            # 双口径并列，不互相替代。
            item["peak_valley_intraday_pct"] = -12.05
            item["drawdown_note"] = (
                "双口径：收盘口径最大回撤 -10.02%；峰谷盘中"
                "最大回撤 -12.05%（术语修正节口径）；原报"
                "-10.02% 为锚点最大不利变动（收盘）")
        checkpoints.append(item)
    return {
        "chain_id": tracking.get("chain_id", "MF-41"),
        "symbol": tracking.get("symbol"),
        "name": "东方精工",
        "kind": "real_forward_pilot",
        "kind_label": "真实 Forward（单标的试点追踪，n=1 只证"
                      "链路、不入正式 Forward 统计）",
        "anchor": tracking.get("anchor"),
        "benchmark": tracking.get("benchmark"),
        "decision": "观察（用户 2026-11-25 点选：不交易、"
                    "追踪照常）",
        "conclusion_status": "dependency_pending",
        "validation": {
            "judge_status": validation.get(
                "judge_status",
                "mf-judge-1.0 未登记，judge 恒 not_evaluable"),
            "dimensions": validation.get("dimensions", []),
            "summary": "INSUFFICIENT（逐维度与总结论，见试点"
                       " validation.json）",
        },
        "checkpoints": checkpoints,
        "source_files": [
            str(paths.PILOT_DIR / "pilot_tracking.json"),
            str(paths.PILOT_DIR / "validation.json"),
            str(paths.PILOT_DIR / "dossier.json"),
        ],
    }
