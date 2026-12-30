#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板块归属（V3.0 第四阶段 S4-1 / C-04）。

归属口径（12 号 C-04 定版）：母板 = 板块/共振/规则唯一基准，
备料的板块归属不得自创口径——以母板映射为唯一权威来源，
**只读引用**；无映射记 UNKNOWN。sector_strength_push2 等未获
启用批准的来源，其板块数据不得用作归属依据（本模块不读它）。

映射载体：config/workbook_map.json（母版导出快照，含 source
声明与 source_sha256）。本模块只读该文件：每次加载实算文件
SHA256 并连同映射自声明的 source / source_sha256 /
generated_at 组成 provenance，随每次归属结果落字——归属可信
度以 provenance 中的映射版本为准（仓内快照源于母版 V8.2.1，
现行 V8.3.2；快照刷新是母板侧维护动作，本模块不伪造新版）。

命中口径（SEC-P5-01 定点修正，2026-12-03）：四类口径分
字段、不得混写——
- formal_industry（证监会/申万标准行业）：母板映射不提供
  -> None 明示，绝不以 sector_label 冒充标准行业；
- concept（概念板块）：映射未提供概念归属字段 -> 条目原
  值（现行映射恒为 None），不以 sector_key 内部键冒充
  概念名；
- theme_tag（主题标签）：映射未提供 -> None；
- manual_observation（人工观察分类）：映射 sector_label
  本身——它是母板人工维护的观察分类（如「卫星通信（商业
  航天）」），不是标准行业。此前 lookup 以 sector_industry
  之名直接落该值，与标准行业同名异义（SEC-P5-01 结构
  问题）；现以 sector_manual_label + sector_label_kind
  明示其口径，sector_industry 保留为兼容别名（值不变、
  既有映射数据与下游落字口径不变）。
- 映射条目原文进 evidence（resonance_flag / catalyst 等
  母板字段即母板侧证据），evidence 增 sector_categories
  四分字段与 sector_label_kind。
未命中 / 映射文件缺失或损坏：industry = concept = 'UNKNOWN'
（指令第二段出口：板块归属未知必须明确标记 UNKNOWN），
evidence 记 matched=False 与缺失原因，不抛错、不猜测。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

UNKNOWN = "UNKNOWN"

_DEFAULT_MAP_PATH = (Path(__file__).resolve().parent.parent
                     / "config" / "workbook_map.json")
# P4 回退映射：正式池申万行业分类（config/sector_map_pool.json）。
# 由 P3 板块丰富化脚本（hidden_files/p3_sector_enrich_20261230.py）
# 经 akshare stock_industry_clf_hist_sw 批量取数生成；文件不存在
# 时回退静默不可用（lookup 记 UNKNOWN），不伪造、不抛错。
# 回退条目格式：symbols[symbol] = {"sector_label": <申万三级行业
# 代码>, "sector_formal_industry": <同代码>}。代码即分组键，
# 中文名称另行解析。
_DEFAULT_FALLBACK_MAP_PATH = (Path(__file__).resolve().parent.parent
                              / "config" / "sector_map_pool.json")


class SectorMap:
    """母板板块映射（只读加载 + provenance）。

    主映射为母板 config/workbook_map.json；未命中时回退到正式池
    申万映射 config/sector_map_pool.json（若文件存在）。回退命中
    的 sector_formal_industry 为申万三级行业代码（标准行业），
    sector_manual_label 同为该代码（分组键，名称未解析）。
    """

    def __init__(self, map_path: str | Path | None = None,
                 fallback_map_path: str | Path | None = None):
        self.map_path = Path(map_path) if map_path else _DEFAULT_MAP_PATH
        self.fallback_map_path = (
            Path(fallback_map_path) if fallback_map_path
            else _DEFAULT_FALLBACK_MAP_PATH)
        self._symbols: dict = {}
        self._fallback_symbols: dict = {}
        self.provenance: dict = {
            "mapping_file": str(self.map_path),
            "mapping_file_sha256": None,
            "mapping_source_declared": None,
            "mapping_source_sha256_declared": None,
            "mapping_generated_at": None,
            "mapping_loaded": False,
            "mapping_error": None,
        }
        self.fallback_provenance: dict = {
            "mapping_file": str(self.fallback_map_path),
            "mapping_file_sha256": None,
            "mapping_source_declared": None,
            "mapping_generated_at": None,
            "mapping_loaded": False,
            "mapping_error": None,
            "coverage": None,
        }
        self._load()
        self._load_fallback()

    def _load(self) -> None:
        try:
            raw = self.map_path.read_bytes()
        except OSError as e:
            self.provenance["mapping_error"] = (
                "mapping file unreadable: %s" % (e,))
            return
        self.provenance["mapping_file_sha256"] = hashlib.sha256(
            raw).hexdigest()
        try:
            data = json.loads(raw.decode("utf-8"))
            symbols = data.get("symbols")
            if not isinstance(symbols, dict):
                raise ValueError("mapping has no symbols dict")
        except (ValueError, UnicodeDecodeError) as e:
            self.provenance["mapping_error"] = (
                "mapping file malformed: %s" % (e,))
            return
        self._symbols = symbols
        self.provenance.update({
            "mapping_source_declared": data.get("source"),
            "mapping_source_sha256_declared": data.get("source_sha256"),
            "mapping_generated_at": data.get("generated_at"),
            "mapping_loaded": True,
        })

    def _load_fallback(self) -> None:
        """加载正式池申万回退映射（P4）。文件不存在或损坏时静默
        不可用（mapping_loaded=False），lookup 回退记 UNKNOWN，
        不抛错、不伪造。"""
        try:
            raw = self.fallback_map_path.read_bytes()
        except OSError as e:
            self.fallback_provenance["mapping_error"] = (
                "fallback mapping file unreadable: %s" % (e,))
            return
        self.fallback_provenance["mapping_file_sha256"] = (
            hashlib.sha256(raw).hexdigest())
        try:
            data = json.loads(raw.decode("utf-8"))
            symbols = data.get("symbols")
            if not isinstance(symbols, dict):
                raise ValueError("fallback mapping has no symbols dict")
        except (ValueError, UnicodeDecodeError) as e:
            self.fallback_provenance["mapping_error"] = (
                "fallback mapping file malformed: %s" % (e,))
            return
        self._fallback_symbols = symbols
        self.fallback_provenance.update({
            "mapping_source_declared": data.get("source"),
            "mapping_generated_at": (
                data.get("fetched_at") or data.get("generated_at")),
            "mapping_loaded": True,
            "coverage": data.get("coverage"),
        })

    def lookup(self, symbol: str) -> dict:
        """单标的归属。返回四类口径分字段（SEC-P5-01）：
        sector_manual_label（人工观察分类，即母板
        sector_label 本身）/ sector_formal_industry（标准
        行业，映射未提供 -> None）/ sector_concept /
        sector_theme_tag（映射未提供 -> None），及兼容
        别名 sector_industry（= sector_manual_label，值
        不变）；evidence 含 sector_categories 四分字段、
        sector_label_kind、映射条目原文与 provenance。
        """
        sym = str(symbol or "")
        entry = self._symbols.get(sym) if self.provenance[
            "mapping_loaded"] else None
        if entry is None:
            # P4 回退：主映射未命中时查正式池申万映射。
            fb = (self._fallback_symbols.get(sym)
                  if self.fallback_provenance["mapping_loaded"] else None)
            if fb is not None:
                code = (fb.get("sector_label")
                        or fb.get("sector_formal_industry") or UNKNOWN)
                return {
                    "sector_industry": code,
                    "sector_manual_label": code,
                    "sector_label_kind": "formal_industry",
                    "sector_formal_industry": code,
                    "sector_concept": UNKNOWN,
                    "sector_theme_tag": None,
                    "matched": True,
                    "evidence": {
                        "matched": True,
                        "reason": "pool fallback mapping "
                                  "(Shenwan industry code)",
                        "sector_label_kind": "formal_industry",
                        "sector_categories": {
                            "formal_industry": code,
                            "concept_sector": UNKNOWN,
                            "theme_tag": None,
                            "manual_observation": code,
                        },
                        "raw_entry": dict(fb),
                        "provenance": dict(self.fallback_provenance),
                    },
                }
            return {
                "sector_industry": UNKNOWN,
                "sector_manual_label": UNKNOWN,
                "sector_label_kind": None,
                "sector_formal_industry": None,
                "sector_concept": UNKNOWN,
                "sector_theme_tag": None,
                "matched": False,
                "evidence": {
                    "matched": False,
                    "reason": ("symbol not in motherboard mapping"
                               if self.provenance["mapping_loaded"]
                               else "motherboard mapping unavailable"),
                    "sector_label_kind": None,
                    "sector_categories": {
                        "formal_industry": None,
                        "concept_sector": UNKNOWN,
                        "theme_tag": None,
                        "manual_observation": UNKNOWN,
                    },
                    "provenance": dict(self.provenance),
                },
            }
        label = entry.get("sector_label") or UNKNOWN
        concept = entry.get("sector_concept")
        return {
            # 兼容别名：值与修正前 sector_industry 逐字相同，
            # 既有落字（pool_briefs.sector_industry）与复核
            # 对照口径不变；其真实口径为人工观察分类，见
            # sector_label_kind。新代码应使用分字段。
            "sector_industry": label,
            "sector_manual_label": label,
            "sector_label_kind": "manual_observation",
            # 母板映射不提供证监会/申万标准行业 -> None 明示
            "sector_formal_industry": None,
            # 母板映射未提供概念归属字段 -> 条目原值，不以
            # sector_key 冒充
            "sector_concept": concept,
            # 母板映射未提供主题标签字段 -> None
            "sector_theme_tag": None,
            "matched": True,
            "evidence": {
                "matched": True,
                "sector_label_kind": "manual_observation",
                "sector_categories": {
                    "formal_industry": None,
                    "concept_sector": concept,
                    "theme_tag": None,
                    "manual_observation": label,
                },
                "raw_entry": dict(entry),
                "provenance": dict(self.provenance),
            },
        }
