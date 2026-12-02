#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""证据链补齐专项测试（四项补齐① 甲，2026-10-27）。

覆盖：
- 甲1 新闻入账工具 tools/news_ingest.py：合法入账 + 回执留痕；
  非法条目矩阵逐项整批拒绝且账文件逐字不变；完全重复拒、同日
  同板块同源异证据允许（现存账形态）；market 条目 scope 规则；
  --check 只校验不写账。
- 甲2 母板映射核对 tools/check_workbook_map.py（INV-20261201-01
  职责拆分）：历史封存可复现性（封存 V8.2.1 母板推导 ↔ 封存映射
  快照互验）与现行生产一致性（来源锚 sha256 先行 + 现行母板全字段
  推导 diff）各归其位；篡改一格 → diff 检出且被核对文件不被改动
  （不自动覆盖）。
- 甲3 分项分数落库：screen_perf 新增 tech/news/board_score 三列，
  回填值与 screen_runs.results_json 逐项一致；回填不触碰
  screen_runs / 成交表（只加存储）；旧表缺列幂等补列；
  screen_all 同输入回放总分/评级/闸门/分项逐项不变（确定性对照）。

安全：写操作只在 tmp 副本；真实文件只读。运行:
.venv/bin/python -m pytest tests/test_evidence_chain.py -q
"""
import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import zipfile
from datetime import date

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))

import news_ingest  # noqa: E402
import check_workbook_map  # noqa: E402

REAL_MAP = os.path.join(BASE, "config", "workbook_map.json")
# INV-20261201-01 职责拆分：封存母板（历史证据）与现行母板（生产真源）
# 两个锚点分开，互不复用。
SEALED_XLSX = os.path.expanduser(
    "~/workspace/your_files/交易母版V8.2.1-Final.xlsx")
# 现行母板落点（2026-12-02 治理）：独立落点 current-master 内的
# B31 授权修改件字节副本（sha 89c6e629…，与现行映射 source_sha256
# 一致）；不再经 your_files 符号链接落到受损的 goals 归档件。
# 正式基准待用户裁定（见 current-master/MANIFEST.md）。
CURRENT_XLSX = os.path.expanduser(
    "~/workspace/current-master/量化交易执行版-20261201-B31.xlsx")
SEALED_MAP_FIXTURE = os.path.join(
    BASE, "tests", "fixtures", "workbook_map_sealed_20251025.json")
TODAY = date(2026, 10, 27)

GOOD = {"date": "2026-10-27", "sector_key": "semi", "direction": 1,
        "strength": 2, "source": "Serenity", "evidence": "测试证据甲",
        "tags": ["memory"]}


def _setup_book(tmp_path, entries=()):
    news = tmp_path / "sector_news.json"
    news.write_text(json.dumps({"entries": list(entries), "note": "t"},
                               ensure_ascii=False, indent=2,
                               sort_keys=True), encoding="utf-8")
    return str(news), str(tmp_path / "receipts.jsonl")


def _ingest(tmp_path, batch, news, receipt, **kw):
    return news_ingest.ingest(batch, news_path=news, map_path=REAL_MAP,
                              receipt_path=receipt, today=TODAY, **kw)


# ---------------- 甲1：新闻入账 ----------------

def test_news_ingest_happy_and_receipt(tmp_path):
    news, receipt = _setup_book(tmp_path)
    res = _ingest(tmp_path, [GOOD], news, receipt)
    assert res["ok"] and res["added"] == 1 and res["total"] == 1
    assert res["latest_date"] == "2026-10-27"
    book = json.loads(open(news, encoding="utf-8").read())
    assert book["entries"][0]["evidence"] == "测试证据甲"
    assert book["note"] == "t"  # 原 note 保留
    lines = open(receipt, encoding="utf-8").read().strip().split("\n")
    rec = json.loads(lines[-1])
    assert rec["status"] == "ok" and rec["added"] == 1
    assert rec["sources"] == ["Serenity"] and rec["entries_sha256"]


def test_news_ingest_check_only_writes_nothing(tmp_path):
    news, receipt = _setup_book(tmp_path)
    before = open(news, "rb").read()
    res = _ingest(tmp_path, [GOOD], news, receipt, check_only=True)
    assert res["ok"]
    assert open(news, "rb").read() == before


def test_news_ingest_rejects_bad_entries(tmp_path):
    news, receipt = _setup_book(tmp_path)
    before = open(news, "rb").read()
    bad_variants = [
        dict(GOOD, sector_key="no_such_sector"),     # 白名单外
        dict(GOOD, direction=0),                      # direction 非 ±1
        dict(GOOD, direction=True),                   # bool 不算整数
        dict(GOOD, strength=0),                       # strength 越界
        dict(GOOD, strength=4),
        dict(GOOD, date="2026-10-28"),                # 晚于当日
        dict(GOOD, date="2026-13-01"),                # 非真实日期
        dict(GOOD, source="Bloomberg"),               # 来源枚举外
        dict(GOOD, evidence="  "),                   # 证据为空
        dict(GOOD, tags="memory"),                    # tags 非数组
        dict(GOOD, scope="sector"),                   # scope 非法值
        dict(GOOD, sector_key="market"),              # market 缺 scope
    ]
    for i, bad in enumerate(bad_variants):
        res = _ingest(tmp_path, [bad], news, receipt)
        assert not res["ok"], (i, bad, res)
        assert res["errors"], (i, bad)
    assert open(news, "rb").read() == before  # 整批拒绝，账文件逐字不动
    recs = [json.loads(x) for x in
            open(receipt, encoding="utf-8").read().strip().split("\n")]
    assert all(r["status"] == "rejected" for r in recs)


def test_news_ingest_dedup_rules(tmp_path):
    news, receipt = _setup_book(tmp_path, entries=[GOOD])
    # 与账内完全重复 → 拒
    res = _ingest(tmp_path, [dict(GOOD)], news, receipt)
    assert not res["ok"] and "完全重复" in res["errors"][0]
    # 同日同板块同源、证据不同 → 允许（现存账即有此形态）
    res = _ingest(tmp_path, [dict(GOOD, evidence="另一条不同证据")],
                  news, receipt)
    assert res["ok"] and res["total"] == 2
    # 批内两条完全重复 → 整批拒
    e = dict(GOOD, evidence="第三条证据")
    res = _ingest(tmp_path, [e, dict(e)], news, receipt)
    assert not res["ok"]


def test_news_ingest_market_and_secondary_sectors(tmp_path):
    news, receipt = _setup_book(tmp_path)
    mkt = {"date": "2026-10-27", "sector_key": "market", "direction": -1,
           "strength": 1, "source": "Serenity", "scope": "market_risk",
           "evidence": "市场级去杠杆风险提示"}
    assert _ingest(tmp_path, [mkt], news, receipt)["ok"]
    # semi_equip 是新闻侧独有板块（Danny 历史条目口径），在白名单内
    equip = {"date": "2026-10-27", "sector_key": "semi_equip",
             "direction": -1, "strength": 2, "source": "Musk",
             "evidence": "设备板块测试证据"}
    assert _ingest(tmp_path, [equip], news, receipt)["ok"]


# ---------------- 甲2：母板映射核对（INV-20261201-01 职责拆分） ----------------

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _source_anchor_ok(map_dict, xlsx_path):
    """来源锚：母板文件实际 sha256 必须等于映射自带的 source_sha256。
    现行一致性测试在字段 diff 之前先过此锚（N3 守此顺序）。"""
    return _sha256_file(xlsx_path) == (map_dict or {}).get("source_sha256")


def _xlsx_sheet_path(zf, sheet_name):
    wbxml = zf.read("xl/workbook.xml").decode("utf-8")
    rels = zf.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    m = re.search(r'<sheet[^>]*name="%s"[^>]*r:id="(rId\d+)"'
                  % re.escape(sheet_name), wbxml)
    rid = m.group(1)
    t = re.search(r'Id="%s"[^>]*Target="([^"]+)"' % rid, rels)
    target = t.group(1)
    return "xl/" + target if not target.startswith("xl/") else target


def _xml_patch_cell(src, dst, sheet_name, cell_ref, new_value=None):
    """XML 定点改一个单元格（N4/N5 用）：new_value=None 表示整格删除
    （模拟用户清行）；否则只替换该格 <v> 缓存值（公式格保留公式）。
    绝不用 openpyxl 保存——那会清掉全表公式缓存值。返回 dst。"""
    zin = zipfile.ZipFile(src)
    spath = _xlsx_sheet_path(zin, sheet_name)
    data = zin.read(spath).decode("utf-8")
    m = re.search(r'<c r="%s"[^>]*?(?:/>|>.*?</c>)' % cell_ref,
                  data, re.S)
    assert m, (sheet_name, cell_ref)
    if new_value is None:
        repl = ""
    else:
        repl, n = re.subn(r"<v>[^<]*</v>", "<v>%s</v>" % new_value,
                          m.group(0), count=1)
        assert n == 1, m.group(0)
    data = data[:m.start()] + repl + data[m.end():]
    zout = zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        content = zin.read(item.filename)
        if item.filename == spath:
            content = data.encode("utf-8")
        zout.writestr(item, content)
    zout.close()
    zin.close()
    return str(dst)


def test_workbook_map_check_sealed_master_reproducible():
    """历史封存可复现性：从封存 V8.2.1 母板推导，与封存映射快照
    （2026-10-25，16 只）全字段互验；与现行映射完全解耦。
    16/11 是封存时代的钉死数字，只在本测试内合法。"""
    ok, diffs, summary = check_workbook_map.run(
        xlsx=SEALED_XLSX, map_path=SEALED_MAP_FIXTURE)
    assert ok, diffs[:5]
    assert summary["symbols"] == 16 and summary["sectors"] == 11


def test_workbook_map_check_consistent_with_current_master():
    """现行生产一致性（原 sealed_master 测试改设）：先来源锚——现行
    母板文件 sha256 必须等于现行映射的 source_sha256，不等即失败
    （先于字段 diff）；再以现行母板推导与现行映射全字段 diff；
    计数断言由推导 summary 与现行映射自身计数互验，不写死。"""
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    assert _source_anchor_ok(wmap, CURRENT_XLSX), \
        "来源锚不一致：现行母板 sha256 与映射 source_sha256 不符"
    ok, diffs, summary = check_workbook_map.run(
        xlsx=CURRENT_XLSX, map_path=REAL_MAP)
    assert ok, diffs[:5]
    assert summary["symbols"] == len(wmap.get("symbols") or {})
    assert summary["sectors"] == len(wmap.get("sectors") or {})


def test_workbook_map_check_detects_tamper_without_overwrite(tmp_path):
    """N1：篡改现行映射副本一格（stop_ref）→ 现行锚检查必须失败、
    diffs 含字段路径、且核对绝不改写被核对文件。"""
    m = json.loads(open(REAL_MAP, encoding="utf-8").read())
    m["symbols"]["002446"]["stop_ref"] = 1.23
    p = tmp_path / "tampered_map.json"
    p.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    before = p.read_bytes()
    ok, diffs, _ = check_workbook_map.run(xlsx=CURRENT_XLSX,
                                          map_path=str(p))
    assert not ok
    assert any("symbols.002446.stop_ref" in d for d in diffs), diffs[:5]
    assert p.read_bytes() == before  # 核对绝不自动覆盖现行 json


def test_workbook_map_check_detects_sealed_fixture_tamper(tmp_path):
    """N2：篡改封存快照 fixture 副本一格（breakout）→ 封存互验
    必须失败、diffs 含字段路径。"""
    m = json.loads(open(SEALED_MAP_FIXTURE, encoding="utf-8").read())
    m["symbols"]["002446"]["breakout"] = 999999.0
    p = tmp_path / "tampered_sealed.json"
    p.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    ok, diffs, _ = check_workbook_map.run(xlsx=SEALED_XLSX,
                                          map_path=str(p))
    assert not ok
    assert any("symbols.002446.breakout" in d for d in diffs), diffs[:5]


def test_workbook_map_source_anchor_guard():
    """N3：source_sha256 被改乱的映射副本，来源锚校验必须失败；
    未改的现行映射锚校验通过（正对照）。锚逻辑与现行一致性测试
    共用 _source_anchor_ok，且在该测试中位于字段 diff 之前。"""
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    assert _source_anchor_ok(wmap, CURRENT_XLSX)
    bad = copy.deepcopy(wmap)
    bad["source_sha256"] = "0" * 64
    assert not _source_anchor_ok(bad, CURRENT_XLSX)


def test_workbook_map_source_anchor_rejects_end_to_end(tmp_path,
                                                        monkeypatch):
    """N3 端到端（2026-12-02 补证）：走现行一致性检查的完整调用
    路径——与 test_workbook_map_check_consistent_with_current_master
    完全相同的两步顺序（先 _source_anchor_ok 锚断言、后
    check_workbook_map.run 字段 diff），被检对象换成 source_sha256
    被篡改的映射副本文件。断言：①拒绝发生在来源锚步骤、错误信息
    指向来源锚不一致；②字段 diff（run）根本未被调用（spy 计数
    为零）——即拒绝先于字段 diff，不是 diff 阶段的副产物。
    与单元级 test_workbook_map_source_anchor_guard 的差异：彼测
    只直调锚助手；此测证明套件实际入口路径上的拒绝顺序。"""
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    bad = copy.deepcopy(wmap)
    bad["source_sha256"] = "0" * 64
    # 篡改仅限 source_sha256 一字段，其余与真映射逐字相同
    strip = lambda m: {k: v for k, v in m.items()
                       if k != "source_sha256"}
    assert strip(bad) == strip(wmap)
    p = tmp_path / "bad_anchor_map.json"
    p.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")

    calls = []
    real_run = check_workbook_map.run

    def spy(**kw):
        calls.append(kw)
        return real_run(**kw)

    monkeypatch.setattr(check_workbook_map, "run", spy)

    with pytest.raises(AssertionError, match="来源锚不一致"):
        m = json.loads(p.read_text(encoding="utf-8"))
        assert _source_anchor_ok(m, CURRENT_XLSX), \
            "来源锚不一致：现行母板 sha256 与映射 source_sha256 不符"
        check_workbook_map.run(xlsx=CURRENT_XLSX, map_path=str(p))
    assert calls == [], "字段 diff 不应在锚拒绝后被执行"


def test_build_workbook_map_skips_cleared_rows(tmp_path):
    """N4：构建器清行回归（守 3e877dd）——把现行母板副本中段一行
    （第 6 行 002472）的代码格 XML 定点清空，提取结果必须恰少该只、
    且空行之后的全部标的（601100 等）仍在列。"""
    patched = _xml_patch_cell(CURRENT_XLSX, tmp_path / "cleared.xlsx",
                              "Watchlist观察池", "A6", new_value=None)
    out = tmp_path / "map_from_cleared.json"
    python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") \
        else sys.executable
    import subprocess
    r = subprocess.run([python, os.path.join(BASE, "tools",
                                             "build_workbook_map.py"),
                        "--xlsx", patched, "--out", str(out)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, (r.stdout, r.stderr)
    got = set(json.loads(out.read_text(encoding="utf-8"))["symbols"])
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    expected = set(wmap["symbols"]) - {"002472"}
    assert got == expected and len(got) == 14
    assert "601100" in got  # 空行之后的标的不许被丢弃


def test_workbook_map_current_master_cell_change_detected(tmp_path):
    """N5：现行母板副本被改一格（002446 的 G 列止损参考）而映射未
    重建 → 必须被检出。检出路径有二，任一即算检出：①来源锚——
    文件 sha256 已变、与映射 source_sha256 不符，锚校验先失败；
    ②字段 diff——run() 全字段比对报 symbols.002446.stop_ref 差异。
    本测试对两条路径都断言成立。"""
    patched = _xml_patch_cell(CURRENT_XLSX, tmp_path / "patched.xlsx",
                              "Watchlist观察池", "G4", new_value="999.5")
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    assert not _source_anchor_ok(wmap, patched)  # 路径①：来源锚先响
    ok, diffs, _ = check_workbook_map.run(xlsx=patched,
                                          map_path=REAL_MAP)
    assert not ok  # 路径②：字段 diff 同样检出
    assert any("symbols.002446.stop_ref" in d for d in diffs), diffs[:5]


# ---------------- 甲3：分项分数落库 ----------------

def _perf_fixture_db(tmp_path, with_old_perf=False):
    db = str(tmp_path / "perf.db")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE market_data(symbol TEXT, date TEXT,"
                " open REAL, high REAL, low REAL, close REAL,"
                " volume REAL, market TEXT)")
    closes = [10.0 + i * 0.1 for i in range(30)]
    from datetime import timedelta
    rows = [("002446", (date(2026, 9, 28) + timedelta(days=i)).isoformat(),
             c, c, c, c, 1000.0, "a") for i, c in enumerate(closes)]
    con.executemany("INSERT INTO market_data VALUES(?,?,?,?,?,?,?,?)",
                    rows)
    results = [{"symbol": "002446", "grade": "A", "total": 37.75,
                "close": 10.0, "tech": 20.5, "news": 10.25, "board": 7.0,
                "capped": False, "gates": []}]
    con.execute("CREATE TABLE screen_runs(id INTEGER PRIMARY KEY,"
                " run_at TEXT, asof TEXT, rule_version TEXT,"
                " news_sha256 TEXT, map_sha256 TEXT, results_json TEXT)")
    con.execute("INSERT INTO screen_runs VALUES(1,'2026-10-25 16:05',"
                "'2026-10-25','screen-v1.6-test','n','m',?)",
                (json.dumps(results, ensure_ascii=False),))
    con.execute("CREATE TABLE fills(id INTEGER PRIMARY KEY, date TEXT)")
    if with_old_perf:
        # 旧版 screen_perf（无分项三列）→ 验证幂等补列
        con.execute("CREATE TABLE screen_perf(run_id INTEGER NOT NULL,"
                    " asof TEXT NOT NULL, symbol TEXT NOT NULL,"
                    " grade TEXT, total REAL, base_close REAL,"
                    " capped INTEGER DEFAULT 0, gates TEXT, grp TEXT,"
                    " fwd5_date TEXT, fwd5_ret REAL, fwd5_excess REAL,"
                    " fwd20_date TEXT, fwd20_ret REAL, fwd20_excess REAL,"
                    " updated_at TEXT, PRIMARY KEY(run_id, symbol))")
    con.commit()
    con.close()
    return db


def _run_perf(db):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "screen_perf_tool", os.path.join(BASE, "tools", "screen_perf.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run(db)


def test_screen_perf_component_scores_stored(tmp_path):
    db = _perf_fixture_db(tmp_path)
    runs_before = sqlite3.connect(db).execute(
        "SELECT results_json FROM screen_runs").fetchall()
    _run_perf(db)
    con = sqlite3.connect(db)
    row = con.execute(
        "SELECT tech_score, news_score, board_score, grade, total"
        " FROM screen_perf WHERE symbol='002446'").fetchone()
    runs_after = con.execute(
        "SELECT results_json FROM screen_runs").fetchall()
    fills_n = con.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
    con.close()
    assert row == (20.5, 10.25, 7.0, "A", 37.75), row
    assert runs_before == runs_after  # 只读 screen_runs，不改一行
    assert fills_n == 0               # 不触碰成交表


def test_screen_perf_component_scores_migrate_old_table(tmp_path):
    db = _perf_fixture_db(tmp_path, with_old_perf=True)
    _run_perf(db)
    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(screen_perf)")}
    row = con.execute(
        "SELECT tech_score, news_score, board_score FROM screen_perf"
        ).fetchone()
    con.close()
    assert {"tech_score", "news_score", "board_score"} <= cols
    assert row == (20.5, 10.25, 7.0)


def test_screen_all_replay_deterministic(tmp_path):
    """甲3 对照：同一输入回放 screen_all 两次，总分/评级/闸门/三项
    分项逐项全等（加存储不得改变评分口径）。生产库副本只读数据，
    record=False 不落库。
    宇宙断言（INV-20261201-02 改设）：回放符号集必须恰等于现行
    映射符号集、行数与之相等——计数由现行映射派生、不写死
    （封存时代的 16 已过期；改数字冒充标准不采用）。"""
    from engine.screen import screen_all
    db = str(tmp_path / "prod_copy.db")
    shutil.copy2(os.path.join(BASE, "db", "sim.db"), db)
    runs = []
    for _ in range(2):
        rows = screen_all(db, "2026-10-26", record=False)
        runs.append([(r["symbol"], r["total"], r["grade"],
                      tuple(r["gates"]), r["tech"], r["news"], r["board"])
                     for r in rows])
    assert runs[0] == runs[1]
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    expected = set((wmap.get("symbols") or {}).keys())
    got = {r[0] for r in runs[0]}
    assert got == expected and len(runs[0]) == len(expected)


def test_screen_all_replay_universe_guard_negative(tmp_path):
    """N6（INV-20261201-02 负向）：以缺一只符号的映射副本回放，
    产出符号集必须恰少该只——证明宇宙断言在真实比对而非恒真：
    对全集的断言在此必然失败。"""
    from engine.screen import screen_all
    db = str(tmp_path / "prod_copy.db")
    shutil.copy2(os.path.join(BASE, "db", "sim.db"), db)
    wmap = json.loads(open(REAL_MAP, encoding="utf-8").read())
    broken = copy.deepcopy(wmap)
    removed = sorted(broken["symbols"])[0]
    del broken["symbols"][removed]
    mp = tmp_path / "map_missing_one.json"
    mp.write_text(json.dumps(broken, ensure_ascii=False),
                  encoding="utf-8")
    rows = screen_all(db, "2026-10-26", map_path=str(mp), record=False)
    got = {r["symbol"] for r in rows}
    assert got == set(wmap["symbols"]) - {removed}
    assert got != set(wmap["symbols"])


def test_screen_all_replay_determinism_guard_negative(tmp_path):
    """N7（INV-20261201-02 负向）：两个除一根 bar 外完全相同的输入
    回放，结果必须不等——证明确定性断言不是恒真。改法：002446 在
    asof 前最后一根 bar 的 OHLC 整体 ×3。"""
    from engine.screen import screen_all
    db_a = str(tmp_path / "prod_a.db")
    db_b = str(tmp_path / "prod_b.db")
    shutil.copy2(os.path.join(BASE, "db", "sim.db"), db_a)
    shutil.copy2(os.path.join(BASE, "db", "sim.db"), db_b)
    con = sqlite3.connect(db_b)
    con.execute(
        "UPDATE market_data SET open=open*3, high=high*3, low=low*3,"
        " close=close*3 WHERE symbol='002446' AND date="
        "(SELECT MAX(date) FROM market_data WHERE symbol='002446'"
        " AND date<='2026-10-26')")
    con.commit()
    con.close()

    def _run(db):
        rows = screen_all(db, "2026-10-26", record=False)
        return [(r["symbol"], r["total"], r["grade"],
                 tuple(r["gates"]), r["tech"], r["news"], r["board"])
                for r in rows]

    assert _run(db_a) != _run(db_b)
