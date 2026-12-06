#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两类机会分类框架 + 评分原型（V3.0 第四阶段 S4-1）。

设计依据：docs/S4-1-DESIGN-20261124.md（分类框架 §1、评分
提案 §5）。纪律要点：

- CLASSIFY_VERSION 为模块常量，**调用方不可覆盖**（函数签名
  不接受版本参数，与 windows.CALC_VERSION 同纪律）。
- 判别阈值与评分权重全部是 **PROPOSAL（待用户确认）**：以
  config 结构承载，含 status='PROPOSAL_PENDING_USER_
  CONFIRMATION' 显式标记；config 快照哈希写入每次分类/评分
  结果，参数任何变更可检出。**系统内不存在把 status 改为
  confirmed 的路径**——validate 函数对任何非 PROPOSAL 状态
  一律 ValueError（冻结只能经用户裁定在系统外完成）。
- 分类只消费 S3 窗口行（trusted 口径由调用方以
  windows.get_window_stats(trusted_only=True) 保证）；特征
  缺失（None）按未满足处理，不以 0 冒充（NULL 纪律）。
- 两类机会判别条件与评分构成各自独立（指令第三段纪律：
  两类不得使用完全相同的评分逻辑）；共用的只有特征提取
  与数据充分性门禁。
- 分类/评分不产生晋升资格：本模块不写库、不触碰
  promotion/approvals/validation（与 mf-judge-1.0 隔离）。
- asof 不得为未来日期（服务器时钟口径，timeutil）：分类
  时间锚只信服务器时钟，调用方声称的发现时间不进判定。
"""
from __future__ import annotations

import hashlib
import json

from market_first import timeutil as _tu
from market_first import windows as _win

CLASSIFY_VERSION = "mf-classify-1.0"
PROPOSAL_STATUS = "PROPOSAL_PENDING_USER_CONFIRMATION"

TYPES = ("breakout", "low_base")

# ---------------------------------------------------------------------------
# 判别条件提案（PROPOSAL，待用户确认；数值不具冻结效力）
# ---------------------------------------------------------------------------
# 条件项：feature（特征名）/ op / threshold / margin_scale
# （margin 归一尺度）。required_windows 为该类型判别的必需
# 窗口（行缺失或 dq_status 非 VALID -> 该类型 INSUFFICIENT）。
DISCRIMINATOR_PROPOSAL = {
    "config_version": "mf-classify-proposal-0.1",
    "status": PROPOSAL_STATUS,
    "types": {
        "breakout": {
            "required_windows": ["W5", "W20"],
            "conditions": [
                {"id": "B1", "feature": "ret_w20", "op": ">",
                 "threshold": 0.0, "margin_scale": 0.10},
                {"id": "B2", "feature": "ma20_gap", "op": ">",
                 "threshold": 0.0, "margin_scale": 0.05},
                {"id": "B3", "feature": "pos_w20", "op": ">=",
                 "threshold": 0.75, "margin_scale": 0.25},
                {"id": "B4", "feature": "vol_ratio_w20", "op": ">=",
                 "threshold": 1.0, "margin_scale": 1.0},
                {"id": "B5", "feature": "w5_w20_dir_pos", "op": "==",
                 "threshold": 1, "margin_scale": 1.0},
            ],
        },
        "low_base": {
            "required_windows": ["W5", "W60"],
            "conditions": [
                {"id": "L1", "feature": "pos_w60", "op": "<=",
                 "threshold": 0.35, "margin_scale": 0.35},
                {"id": "L2", "feature": "ma5_gap", "op": ">=",
                 "threshold": -0.02, "margin_scale": 0.05},
                {"id": "L3", "feature": "ret_w5", "op": ">=",
                 "threshold": -0.03, "margin_scale": 0.05},
                {"id": "L4", "feature": "atr_ratio_5_60", "op": "<=",
                 "threshold": 1.0, "margin_scale": 0.5},
            ],
        },
    },
}

# ---------------------------------------------------------------------------
# 评分提案（PROPOSAL，待用户确认；两类独立构成，权重和=1）
# ---------------------------------------------------------------------------
# 子分归一：数值子分 = clamp01((feature - lo) / (hi - lo))，
# [lo, hi] 在 ranges 内（提案参数）；pos/consistency 类子分
# 由专用函数计算（名字在 _SUB_FEATURES 中声明）。
SCORE_PROPOSAL = {
    "config_version": "mf-score-proposal-0.1",
    "status": PROPOSAL_STATUS,
    "types": {
        "breakout": {
            "weights": {"trend": 0.30, "position": 0.25,
                        "volume": 0.20, "ma_structure": 0.15,
                        "consistency": 0.10},
            "ranges": {"trend": ("ret_w20", 0.0, 0.20),
                       "volume": ("vol_ratio_w20", 0.0, 2.0),
                       "ma_structure": ("ma20_gap", 0.0, 0.10)},
        },
        "low_base": {
            "weights": {"depth": 0.30, "stabilize": 0.25,
                        "vol_convergence": 0.20, "short_momentum": 0.15,
                        "drawdown_convergence": 0.10},
            "ranges": {"stabilize": ("ma5_gap", -0.05, 0.05),
                       "short_momentum": ("ret_w5", -0.05, 0.05),
                       "drawdown_convergence": ("neg_ret_w60",
                                                0.0, 0.30)},
        },
    },
}


def _config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(
        cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _check_proposal_status(cfg: dict, kind: str) -> None:
    status = (cfg or {}).get("status")
    if status != PROPOSAL_STATUS:
        raise ValueError(
            "%s config status must be %r (got %r): 本系统内不存在"
            "将提案标记改为已确认的路径——正式权重/阈值的冻结"
            "只能经用户裁定，裁定前任何 config 只能以 PROPOSAL"
            " 状态运行" % (kind, PROPOSAL_STATUS, status))


def validate_discriminator_config(cfg: dict) -> None:
    _check_proposal_status(cfg, "discriminator")
    types = (cfg or {}).get("types") or {}
    for t in TYPES:
        spec = types.get(t)
        if not spec or not spec.get("conditions"):
            raise ValueError(
                "discriminator config missing conditions for %s" % t)
        for c in spec["conditions"]:
            if c.get("op") not in (">", ">=", "<", "<=", "=="):
                raise ValueError("invalid discriminator op: %r"
                                 % (c.get("op"),))


def validate_score_config(cfg: dict) -> None:
    _check_proposal_status(cfg, "score")
    types = (cfg or {}).get("types") or {}
    for t in TYPES:
        spec = types.get(t)
        if not spec or not spec.get("weights"):
            raise ValueError("score config missing weights for %s" % t)
        total = 0.0
        for name, w in spec["weights"].items():
            if not isinstance(w, (int, float)) or isinstance(w, bool) \
                    or w < 0:
                raise ValueError(
                    "score weight must be a non-negative number:"
                    " %s.%s=%r" % (t, name, w))
            total += float(w)
        if abs(total - 1.0) > 1e-9:
            raise ValueError(
                "score weights for %s must sum to 1, got %r"
                % (t, total))


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


# ---------------------------------------------------------------------------
# 特征提取（只读窗口行，无新计算口径）
# ---------------------------------------------------------------------------

def extract_features(window_rows: list[dict]) -> dict:
    """窗口行（同一 symbol/asof/view）-> 特征 dict。

    缺失窗口/字段一律 None（不补 0）。派生特征：atr_ratio_
    5_60（W5 atr / W60 atr）、neg_ret_w60、w5_w20_dir_pos
    （consistency：W5 与 W20 方向同为正记 1、同为负记 -1、
    其余 0；方向不可判记 None）。
    """
    by = {r["window"]: r for r in window_rows}

    def g(win, col):
        row = by.get(win)
        return row.get(col) if row else None

    cons = _win.window_consistency(window_rows)
    dirs = cons.get("directions") or {}
    if "W5" in dirs and "W20" in dirs:
        dir_pos = 1 if dirs["W5"] == 1 and dirs["W20"] == 1 else (
            -1 if dirs["W5"] == -1 and dirs["W20"] == -1 else 0)
    else:
        dir_pos = None
    atr5, atr60 = g("W5", "atr"), g("W60", "atr")
    ret60 = g("W60", "ret_window")
    return {
        "ret_w5": g("W5", "ret_window"),
        "ret_w20": g("W20", "ret_window"),
        "ret_w60": ret60,
        "neg_ret_w60": (-ret60 if ret60 is not None else None),
        "ma5_gap": g("W5", "close_vs_ma"),
        "ma20_gap": g("W20", "close_vs_ma"),
        "ma60_gap": g("W60", "close_vs_ma"),
        "pos_w20": g("W20", "close_pos"),
        "pos_w60": g("W60", "close_pos"),
        "vol_ratio_w20": g("W20", "vol_ratio"),
        "atr_w5": atr5,
        "atr_w60": atr60,
        "atr_ratio_5_60": (atr5 / atr60
                           if atr5 is not None and atr60 else None),
        "w5_w20_dir_pos": dir_pos,
        "consistency": cons,
        "_rows_by_window": by,
    }


# ---------------------------------------------------------------------------
# 分类评估（纯函数）
# ---------------------------------------------------------------------------

def _eval_condition(cond: dict, features: dict) -> dict:
    value = features.get(cond["feature"])
    out = {"id": cond["id"], "feature": cond["feature"],
           "op": cond["op"], "threshold_proposal": cond["threshold"],
           "value": value, "passed": False, "margin": None}
    if value is None:
        out["note"] = "feature missing (NULL 不冒充数值)"
        return out
    op, thr = cond["op"], cond["threshold"]
    scale = cond.get("margin_scale") or 1.0
    if op == ">":
        out["passed"] = value > thr
        out["margin"] = (value - thr) / scale
    elif op == ">=":
        out["passed"] = value >= thr
        out["margin"] = (value - thr) / scale
    elif op == "<":
        out["passed"] = value < thr
        out["margin"] = (thr - value) / scale
    elif op == "<=":
        out["passed"] = value <= thr
        out["margin"] = (thr - value) / scale
    elif op == "==":
        out["passed"] = value == thr
        out["margin"] = 0.0 if out["passed"] else -1.0
    return out


def evaluate_type(features: dict, type_name: str,
                  cfg: dict = DISCRIMINATOR_PROPOSAL) -> dict:
    """单类型评估：充分性门禁 -> 逐条件判别。

    必需窗口行缺失或 dq_status 非 VALID -> INSUFFICIENT
    （覆盖不全/未核验的窗口不得支撑分类结论）。
    """
    validate_discriminator_config(cfg)
    spec = cfg["types"][type_name]
    rows = features.get("_rows_by_window") or {}
    insufficient_reasons = []
    for w in spec["required_windows"]:
        row = rows.get(w)
        if row is None:
            insufficient_reasons.append("window %s missing" % w)
        elif row.get("dq_status") != "VALID":
            insufficient_reasons.append(
                "window %s dq_status=%s (required VALID)"
                % (w, row.get("dq_status")))
    if insufficient_reasons:
        return {"type": type_name, "status": "insufficient",
                "insufficient_reasons": insufficient_reasons,
                "conditions": [], "margin": None}
    conditions = [_eval_condition(c, features)
                  for c in spec["conditions"]]
    passed = all(c["passed"] for c in conditions)
    margins = [c["margin"] for c in conditions
               if c["margin"] is not None]
    return {"type": type_name,
            "status": "match" if passed else "no_match",
            "insufficient_reasons": [],
            "conditions": conditions,
            "margin": min(margins) if margins else None}


def classify_candidate(window_rows: list[dict], asof_date: str,
                       cfg: dict = DISCRIMINATOR_PROPOSAL) -> dict:
    """两类独立评估 + 兼类裁定。返回分类结果 dict（不落库）。

    asof 为未来日期（服务器时钟口径）直接拒绝——分类不得
    引用未来才可知的数据（PIT 诚实口径）。
    """
    asof = str(asof_date)[:10]
    today = _tu.now_dt().date().isoformat()
    if asof > today:
        raise ValueError(
            "asof %s is in the future (server date %s): 分类不得"
            "使用未来日期" % (asof, today))
    features = extract_features(window_rows)
    evaluations = {t: evaluate_type(features, t, cfg) for t in TYPES}
    matches = [t for t in TYPES if evaluations[t]["status"] == "match"]
    if len(matches) == 1:
        primary, also = matches[0], []
        status = "classified"
    elif len(matches) == 2:
        # 兼类：主类取 margin 较大者（离翻转更远），双方
        # margin 与裁定依据留痕；同 margin 以 breakout 先
        # （确定性定序）。
        primary = max(matches,
                      key=lambda t: (evaluations[t]["margin"]
                                     if evaluations[t]["margin"]
                                     is not None else -1e18,
                                     t == "breakout"))
        also = [t for t in matches if t != primary]
        status = "classified"
    elif any(evaluations[t]["status"] == "insufficient" for t in TYPES):
        # 无一类命中且至少一类不可评估 -> 不能断言 unclassified
        primary, also, status = None, [], "insufficient"
    else:
        primary, also, status = None, [], "unclassified"
    pub_features = {k: v for k, v in features.items()
                    if not k.startswith("_")}
    return {
        "class_version": CLASSIFY_VERSION,
        "config_version": cfg.get("config_version"),
        "config_status": cfg.get("status"),
        "config_hash": _config_hash(cfg),
        "asof_date": asof,
        "status": status,
        "opportunity_type": primary,
        "also_matches": also,
        "evaluations": evaluations,
        "features": pub_features,
    }


# ---------------------------------------------------------------------------
# 评分原型（PROPOSAL；只产出原型分，不构成任何已确认口径）
# ---------------------------------------------------------------------------

def _sub_scores(features: dict, type_name: str, cfg: dict) -> dict:
    spec = cfg["types"][type_name]
    ranges = spec.get("ranges") or {}
    subs: dict = {}

    def ranged(name):
        feat, lo, hi = ranges[name]
        v = features.get(feat)
        if v is None or hi == lo:
            return None
        return _clamp01((v - lo) / (hi - lo))

    if type_name == "breakout":
        subs["trend"] = ranged("trend")
        subs["position"] = features.get("pos_w20")
        subs["volume"] = ranged("volume")
        subs["ma_structure"] = ranged("ma_structure")
        cons = features.get("consistency") or {}
        if cons.get("all_same_direction") is None:
            subs["consistency"] = None
        elif cons["all_same_direction"]:
            dirs = list((cons.get("directions") or {}).values())
            subs["consistency"] = 1.0 if dirs and dirs[0] > 0 else 0.0
        else:
            subs["consistency"] = 0.5
    else:  # low_base
        pos60 = features.get("pos_w60")
        subs["depth"] = (1.0 - pos60) if pos60 is not None else None
        subs["stabilize"] = ranged("stabilize")
        ratio = features.get("atr_ratio_5_60")
        subs["vol_convergence"] = (
            _clamp01(1.5 - ratio) if ratio is not None else None)
        subs["short_momentum"] = ranged("short_momentum")
        subs["drawdown_convergence"] = ranged("drawdown_convergence")
    return subs


def score_candidate(features: dict, type_name: str,
                    cfg: dict = SCORE_PROPOSAL) -> dict:
    """原型评分：子分缺失 -> 总分 None（不以 0 冒充未算）。"""
    validate_score_config(cfg)
    if type_name not in TYPES:
        raise ValueError("invalid opportunity type: %r" % (type_name,))
    weights = cfg["types"][type_name]["weights"]
    subs = _sub_scores(features, type_name, cfg)
    missing = [k for k, v in subs.items() if v is None]
    total = None
    if not missing:
        total = sum(weights[k] * subs[k] for k in weights)
    return {
        "score": total,
        "sub_scores": subs,
        "missing_sub_scores": missing,
        "weights_proposal": dict(weights),
        "config_version": cfg.get("config_version"),
        "config_status": cfg.get("status"),
        "config_hash": _config_hash(cfg),
    }
