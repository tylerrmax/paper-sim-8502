"""试用运行时路径解析。

运行时目录（工作副本/试用库/备料包/档案/日志）默认在仓库根
trial_runtime/（不入仓，见 .gitignore），可用环境变量
MF_TRIAL_RUNTIME 覆盖（测试用）。生产正式池路径只读引用。
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROD_REPO = Path(os.environ.get(
    "MF_PROD_REPO", Path.home() / "workspace" / "paper-trading-sim"))
PROD_POOL_DB = PROD_REPO / "market_first" / "market_first.db"
WORKBOOK_MAP = REPO_ROOT / "config" / "workbook_map.json"
PILOT_DIR = Path.home() / "workspace" / "goals" / \
    "paper-trading-simulator" / "files" / "pilot-002611"
STAGE2_REGISTRY_DB = Path(os.environ.get(
    "MF_STAGE2_DB",
    Path.home() / "workspace" / "l2-remediation"
    / "market-first-stage2" / "stage2" / "stage2.db"))


def runtime_dir() -> Path:
    env = os.environ.get("MF_TRIAL_RUNTIME")
    d = Path(env) if env else REPO_ROOT / "trial_runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d


def work_db_path() -> Path:
    return runtime_dir() / "pool_work.db"


def trial_db_path() -> Path:
    return runtime_dir() / "trial.db"


def packs_dir() -> Path:
    d = runtime_dir() / "packs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def dossiers_dir() -> Path:
    d = runtime_dir() / "dossiers"
    d.mkdir(parents=True, exist_ok=True)
    return d
