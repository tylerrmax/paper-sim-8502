"""统一工作终端六区域只读查询层（页面与测试共用）。

所有函数对缺失的运行时数据返回 available=False + 原因，
绝不以空/0 冒充正常。状态口径：
- clean 仅表示「落字与重算一致」，不是核验通过、更不是
  交易资格；
- 正式晋升判定 judge 未登记 approved 规则 → NOT_EVALUABLE；
- 发现源为单一来源（inst_lhb_live），不得包装成双源验证；
- 缺失显示缺失（None），不转 0。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from market_first.terminal import mf41, paths, store

COVERAGE_NOTE = (
    "覆盖范围：A 股龙虎榜机构专用席位单一来源"
    "（inst_lhb_live），仅覆盖登上龙虎榜且机构席位净买入"
    ">0 的标的，**不是全市场覆盖**")
SOURCE_NOTE = "单一来源（inst_lhb_live），未经独立双源核验"
JUDGE_NOTE = (
    "正式晋升判定 NOT_EVALUABLE：mf-judge-1.0 未在正式库"
    "登记 approved 记录，未登记规则不产生正式判断")

STATE_NEW = "新发现"
STATE_PREP = "待备料"
STATE_RESEARCH = "研究中"
STATE_VALIDATE = "待验证"
STATE_WATCH = "观察中"
STATE_ARCHIVED = "已归档"
POOL_STATES = (STATE_NEW, STATE_PREP, STATE_RESEARCH,
               STATE_VALIDATE, STATE_WATCH, STATE_ARCHIVED)


def _ro(db: Path):
    if not db.exists():
        return None
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse(text, default):
    try:
        data = json.loads(text) if text else default
        return data
    except (TypeError, ValueError):
        return default


def _latest_trading_day(today: date) -> str | None:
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


def freshness(today: date | None = None) -> dict:
    """数据新鲜度：工作副本最新事件日 vs 最近交易日；过期
    显式标 stale，禁止静默展示旧数据。

    today 为业务日期注入口：调用方（如 home_overview）已有
    业务日期时透传，保证同一函数内日期口径一致；不传参时
    以真实今日（date.today()）判定，生产默认行为不变。"""
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    row = work.execute(
        "SELECT MAX(date(discovered_at)) d FROM discovery_events"
    ).fetchone()
    latest = row["d"]
    expected = _latest_trading_day(today or date.today())
    trial = _ro(paths.trial_db_path())
    last_run = None
    if trial is not None:
        r = trial.execute(
            "SELECT * FROM trial_runs ORDER BY run_id DESC"
            " LIMIT 1").fetchone()
        last_run = dict(r) if r else None
    return {
        "available": True,
        "latest_event_date": latest,
        "expected_latest_trading_day": expected,
        "stale": bool(latest and expected and latest < expected),
        "last_run": last_run,
    }


# ------------------------------------------------------------------
# 区域 1：市场发现中心
# ------------------------------------------------------------------

def discovery_center(on_date: str | None = None) -> dict:
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    if on_date is None:
        on_date = work.execute(
            "SELECT MAX(date(discovered_at)) d"
            " FROM discovery_events").fetchone()["d"]
    events = []
    for r in work.execute(
            "SELECT e.*, c.name, c.first_seen_at FROM"
            " discovery_events e JOIN candidates c"
            " ON c.id = e.candidate_id"
            " WHERE date(e.discovered_at) = ? ORDER BY e.id",
            (on_date,)):
        e = dict(r)
        ev = _parse(e.pop("evidence_json", None), {})
        e["inst_net"] = ev.get("inst_net")
        e["data_date"] = ev.get("data_date")
        e["obtained_via"] = ev.get("obtained_via")
        e["is_new"] = str(e["first_seen_at"] or "")[:10] == on_date
        events.append(e)
    return {
        "available": True,
        "date": on_date,
        "events": len(events),
        "new_candidates": sum(1 for e in events if e["is_new"]),
        "updated_candidates": sum(
            1 for e in events if not e["is_new"]),
        "sources": sorted({e["source_id"] for e in events}),
        "coverage_note": COVERAGE_NOTE,
        "source_note": SOURCE_NOTE,
        "rows": events,
    }


# ------------------------------------------------------------------
# 区域 2：候选工作池
# ------------------------------------------------------------------

def _display_state(cand, brief, review, decision,
                   latest_event_date) -> str:
    if decision and decision["decision"] == "drop":
        return STATE_ARCHIVED
    if decision and decision["decision"] == "watch":
        return STATE_WATCH
    if brief is None:
        if str(cand["first_seen_at"] or "")[:10] == \
                latest_event_date:
            return STATE_NEW
        return STATE_PREP
    if brief["status"] == "pending_evidence":
        return STATE_VALIDATE
    if review is None:
        return STATE_VALIDATE
    return STATE_RESEARCH


def candidate_pool(opportunity_type=None, display_state=None,
                   verdict=None, dq_status=None) -> dict:
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    trial = _ro(paths.trial_db_path())
    decisions = {}
    if trial is not None:
        for r in trial.execute(
                "SELECT * FROM trial_decisions ORDER BY"
                " chain_id, version ASC"):
            decisions[r["chain_id"]] = dict(r)
    latest_event_date = work.execute(
        "SELECT MAX(date(discovered_at)) d FROM discovery_events"
    ).fetchone()["d"]
    asof = None
    try:
        asof = work.execute(
            "SELECT MAX(asof_date) d FROM pool_briefs").fetchone()["d"]
    except sqlite3.OperationalError:
        asof = None
    briefs = {}
    reviews = {}
    if asof:
        from market_first import brief_review as _review
        from market_first import briefs as _briefs
        wconn = sqlite3.connect(
            "file:%s?mode=ro" % paths.work_db_path(), uri=True)
        wconn.row_factory = sqlite3.Row
        for b in _briefs.get_briefs(wconn, asof_date=asof,
                                    view="HRV"):
            briefs[b["candidate_id"]] = b
        for r in _review.get_reviews(wconn, asof_date=asof,
                                     view="HRV"):
            reviews[r["candidate_id"]] = r
        wconn.close()
    rows = []
    for cand in work.execute("SELECT * FROM candidates"
                             " ORDER BY id"):
        cand = dict(cand)
        cid = cand["id"]
        chain_id = "MF-%d" % cid
        brief = briefs.get(cid)
        review = reviews.get(cid)
        last_bar = work.execute(
            "SELECT date, close FROM fetched_bars"
            " WHERE symbol = ? ORDER BY date DESC LIMIT 1",
            (cand["symbol"],)).fetchone()
        ev = work.execute(
            "SELECT trigger_condition FROM discovery_events"
            " WHERE candidate_id = ? ORDER BY id DESC LIMIT 1",
            (cid,)).fetchone()
        row = {
            "chain_id": chain_id,
            "candidate_id": cid,
            "symbol": cand["symbol"],
            "name": cand["name"],
            "market": cand["market"],
            "sector": (brief or {}).get("sector_industry"),
            "discovery_reason": ev["trigger_condition"]
            if ev else None,
            "latest_close": last_bar["close"] if last_bar else None,
            "data_date": last_bar["date"] if last_bar else None,
            "opportunity_type": (brief or {}).get(
                "opportunity_type") or "unclassified",
            "brief_status": (brief or {}).get("status"),
            "review_verdict": (review or {}).get("verdict"),
            "dq_status": (brief or {}).get("dq_status"),
            "coverage_status": (brief or {}).get(
                "coverage_status"),
            "decision": (decisions.get(chain_id) or {}).get(
                "decision"),
        }
        row["display_state"] = _display_state(
            cand, brief, review, decisions.get(chain_id),
            latest_event_date)
        if opportunity_type and \
                row["opportunity_type"] != opportunity_type:
            continue
        if display_state and row["display_state"] != display_state:
            continue
        if verdict and row["review_verdict"] != verdict:
            continue
        if dq_status and row["dq_status"] != dq_status:
            continue
        rows.append(row)
    return {"available": True, "asof_date": asof,
            "total": len(rows), "rows": rows,
            "states": list(POOL_STATES)}


# ------------------------------------------------------------------
# 区域 3：单标的研究档案
# ------------------------------------------------------------------

def dossier(chain_id: str) -> dict:
    trial = _ro(paths.trial_db_path())
    if trial is None:
        return {"available": False, "reason": "试用库不存在"}
    row = trial.execute(
        "SELECT * FROM trial_archives WHERE chain_id = ?",
        (chain_id,)).fetchone()
    if row is None:
        if chain_id == "MF-41":
            entry = mf41.mf41_entry()
            return {"available": entry is not None,
                    "mf41": entry,
                    "reason": None if entry else "试点档案缺失"}
        return {"available": False,
                "reason": "该候选尚无研究档案（未备料）"}
    data = json.loads(Path(row["dossier_path"]).read_text(
        encoding="utf-8"))
    data["archive"] = {"content_sha256": row["content_sha256"],
                       "generated_at": row["generated_at"]}
    tconn = store.connect()
    data["decisions"] = store.decision_history(tconn, chain_id)
    data["tracking"] = [t for t in store.tracking_board(tconn)
                        if t["chain_id"] == chain_id]
    tconn.close()
    out = {"available": True, "dossier": data}
    if chain_id == "MF-41":
        # MF-41 同时是单标的试点历史链：并列返回，不互相遮蔽
        out["mf41"] = mf41.mf41_entry()
    return out


# ------------------------------------------------------------------
# 区域 4：验证工作台
# ------------------------------------------------------------------

def validation_board() -> dict:
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    asof = None
    try:
        asof = work.execute(
            "SELECT MAX(asof_date) d FROM pool_briefs").fetchone()["d"]
    except sqlite3.OperationalError:
        pass
    rows = []
    if asof:
        wconn = sqlite3.connect(
            "file:%s?mode=ro" % paths.work_db_path(), uri=True)
        wconn.row_factory = sqlite3.Row
        from market_first import brief_review as _review
        for r in _review.get_reviews(wconn, asof_date=asof,
                                     view="HRV"):
            rows.append({
                "chain_id": r["chain_id"],
                "candidate_id": r["candidate_id"],
                "verdict": r["verdict"],
                "reviewer": r["reviewer"],
                "reviewed_at": r["reviewed_at"],
                "items": _parse(r["items_json"], []),
                "discrepancies": _parse(
                    r["discrepancies_json"], []),
            })
        wconn.close()
    formal = work.execute(
        "SELECT COUNT(*) n FROM validation_decisions").fetchone()
    return {
        "available": True,
        "asof_date": asof,
        "judge_status": "NOT_EVALUABLE",
        "judge_note": JUDGE_NOTE,
        "formal_decisions": formal["n"],
        "clean_semantics": (
            "clean 仅表示落字与重算一致（mf-review-1.1 复核），"
            "不代表上游核验通过、不代表交易资格"),
        "source_note": SOURCE_NOTE,
        "rows": rows,
    }


# ------------------------------------------------------------------
# 区域 5/6：决策与追踪
# ------------------------------------------------------------------

def decisions_board(chain_id=None) -> dict:
    trial = _ro(paths.trial_db_path())
    if trial is None:
        return {"available": False, "reason": "试用库不存在"}
    sql = "SELECT * FROM trial_decisions"
    params = ()
    if chain_id:
        sql += " WHERE chain_id = ?"
        params = (chain_id,)
    sql += " ORDER BY chain_id, version ASC"
    return {"available": True,
            "rows": [dict(r) for r in trial.execute(sql, params)],
            "allowed": list(store.DECISIONS),
            "note": "仅研究性决策（观察/放弃/继续研究），"
                    "不生成任何买卖指令"}


def tracking_board() -> dict:
    trial = _ro(paths.trial_db_path())
    trial_rows = []
    if trial is not None:
        tconn = store.connect()
        trial_rows = store.tracking_board(tconn)
        tconn.close()
    work = _ro(paths.work_db_path())
    formal_samples = None
    if work is not None:
        formal_samples = work.execute(
            "SELECT COUNT(*) n FROM validation_samples"
        ).fetchone()["n"]
    return {
        "available": True,
        "categories": {
            "historical_replay": (
                "HRV 历史回放视角的备料/复核（见候选工作池与"
                "验证工作台），不计入 Forward 样本"),
            "real_forward_formal": formal_samples,
            "real_forward_pilot": mf41.mf41_entry(),
            "trial_forward": trial_rows,
            "sim_trading": (
                "模拟交易属 8502 模拟盘账本（sim.db），不在"
                "本终端统计口径内"),
            "real_trading": (
                "真实成交属实盘战绩本，不在本终端统计口径内"),
        },
        "sample_warning": (
            "正式 Forward 样本 %s 条，成熟样本未达"
            " mf-judge-1.0 门槛（≥20），不得宣称策略有效性"
            % (formal_samples if formal_samples is not None
               else "未知")),
    }


# ------------------------------------------------------------------
# 首页：日常工作首页（结果先行，用户 2026-12-02 22:26 标准）
# ------------------------------------------------------------------

HOME_COUNT_DEFINITIONS = (
    "今日新发现 = 最近一轮运行器当日摘要"
    "（trial_daily_summary）的新增候选数；无当日摘要时"
    "显示「—」，不以旧数充当日数",
    "待研究候选 = 备料状态非 ready 的链数（无备料行 / "
    "unclassified / pending_evidence）",
    "待验证候选 = 备料 ready 但无正式验证结论的链数"
    "（正式口径 pending_formal_validation）；与「待复核」"
    "（pending_review = 备料 ready 但未做备料复核）是两个"
    "不同指标，禁止同名混用（AUD-P4-02 拆分）；正式晋升"
    "判定 judge 未登记 approved 规则、恒为 NOT_EVALUABLE，"
    "备料复核 clean 不等于正式验证结论",
    "重点候选排序仅为展示顺序（备料状态 → PROPOSAL 评分"
    " → 同类排名），不改变候选资格；评分均为 PROPOSAL "
    "研究方案（未冻结）",
    "证据完整度 = 研究档案六项齐备度（四窗口 / 发现证据"
    " / 复核记录 / 数据质量状态 / 板块归属 / 评分分项），"
    "缺项逐项列明",
    "下一步动作由管线状态派生（待备料 / 等待数据补证 / "
    "待复核 / 待研判 / 可研判 / 观察跟踪中 / 继续研究 / "
    "已归档），不含任何买卖措辞",
)

STATUS_PRIORITY = {"ready": 0, "unclassified": 1,
                   "pending_evidence": 2}
FOCUS_LIMIT = 10
_WINDOW_PERIODS = ("W5", "W10", "W20", "W60")
_COMPLETENESS_ITEMS = ("四窗口", "发现证据", "复核记录",
                       "数据质量状态", "板块归属", "评分分项")


def _evidence_completeness(dossier: dict | None) -> dict | None:
    """证据完整度：由研究档案字段齐全度派生（六项），缺项
    逐项列明；无档案返回 None（页面显示缺失，不编造）。"""
    if dossier is None:
        return None
    brief = dossier.get("brief") or {}
    events = dossier.get("discovery_events") or []
    windows = dossier.get("windows") or []
    periods = {w.get("period") or w.get("window")
               for w in windows}
    checks = {
        "四窗口": all(p in periods for p in _WINDOW_PERIODS),
        "发现证据": bool(events) and any(
            (e.get("evidence") or {}).get("inst_net")
            is not None for e in events),
        "复核记录": dossier.get("review") is not None,
        "数据质量状态": brief.get("dq_status") is not None,
        "板块归属": brief.get("sector_industry") not in (
            None, "", "UNKNOWN"),
        "评分分项": bool((brief.get("score") or {}).get(
            "sub_scores")),
    }
    missing = [k for k in _COMPLETENESS_ITEMS if not checks[k]]
    present = len(_COMPLETENESS_ITEMS) - len(missing)
    return {"present": present, "total": len(
        _COMPLETENESS_ITEMS), "missing": missing,
        "label": "%d/%d" % (present, len(
            _COMPLETENESS_ITEMS))}


def _next_action(brief, review, decision) -> str:
    """下一步动作：只由管线状态派生，不含买卖措辞。"""
    if decision and decision.get("decision") == "drop":
        return "已归档"
    if brief is None:
        return "待备料"
    if brief["status"] == "pending_evidence":
        return "等待数据补证"
    if review is None:
        return "待复核"
    if decision and decision.get("decision") == "watch":
        return "观察跟踪中"
    if decision and \
            decision.get("decision") == "continue_research":
        return "继续研究"
    if brief["status"] == "unclassified":
        return "待研判（未分类）"
    return "可研判"


def _order_points(points: list) -> list:
    """检查点按到期日排序（store 按 point 字符串序返回，
    T+10 会排在 T+5 之前；下一检查点必须按时间取）。"""
    order = {p: i for i, p in enumerate(store.TRACK_POINTS)}
    return sorted(points, key=lambda p: (
        p["due_date"] is None, p["due_date"] or "",
        order.get(p["point"], 99)))


def _lag_days(newer: str | None, older: str | None) -> int | None:
    if not newer or not older:
        return None
    try:
        return (date.fromisoformat(newer)
                - date.fromisoformat(older)).days
    except ValueError:
        return None


def home_overview(today: str | None = None) -> dict:
    """日常工作首页聚合：三计数 / 市场机会 / 重点候选 /
    风险与异常 / 持续跟踪。全部口径由既有字段派生；无当日
    运行摘要时今日计数为 None（页面显示「—」），禁止拿旧
    数冒充今日数。新鲜度只标实际数据截至日期（日线节奏，
    不使用「实时」字样）。"""
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    today = today or date.today().isoformat()
    trial = _ro(paths.trial_db_path())

    # ---- 最近运行与当日摘要 --------------------------------
    summary = None
    last_run = None
    if trial is not None:
        r = trial.execute(
            "SELECT * FROM trial_daily_summary ORDER BY"
            " run_date DESC LIMIT 1").fetchone()
        summary = dict(r) if r else None
        r = trial.execute(
            "SELECT * FROM trial_runs ORDER BY run_id DESC"
            " LIMIT 1").fetchone()
        last_run = dict(r) if r else None
    today_new = None
    today_events = None
    if summary is not None and summary["run_date"] == today:
        today_new = summary["new_candidates"]
        today_events = summary["events_today"]

    # ---- 备料 / 复核 / 正式结论（现态计数与重点候选共用） --
    asof = None
    try:
        asof = work.execute(
            "SELECT MAX(asof_date) d FROM pool_briefs"
        ).fetchone()["d"]
    except sqlite3.OperationalError:
        asof = None
    briefs = {}
    reviews = {}
    if asof:
        from market_first import brief_review as _review
        from market_first import briefs as _briefs
        wconn = sqlite3.connect(
            "file:%s?mode=ro" % paths.work_db_path(), uri=True)
        wconn.row_factory = sqlite3.Row
        for b in _briefs.get_briefs(wconn, asof_date=asof,
                                    view="HRV"):
            briefs[b["candidate_id"]] = b
        for r in _review.get_reviews(wconn, asof_date=asof,
                                     view="HRV"):
            reviews[r["candidate_id"]] = r
        wconn.close()
    candidates = [dict(r) for r in work.execute(
        "SELECT * FROM candidates ORDER BY id")]
    formal_decided = set()
    try:
        formal_decided = {r["candidate_id"] for r in work.execute(
            "SELECT DISTINCT candidate_id"
            " FROM validation_decisions")}
    except sqlite3.OperationalError:
        formal_decided = set()
    decisions = {}
    if trial is not None:
        for r in trial.execute(
                "SELECT * FROM trial_decisions ORDER BY"
                " chain_id, version ASC"):
            decisions[r["chain_id"]] = dict(r)

    pending_research = 0
    pending_formal_validation = 0
    pending_review = 0
    for cand in candidates:
        brief = briefs.get(cand["id"])
        if brief is None or brief["status"] != "ready":
            pending_research += 1
        else:
            if cand["id"] not in formal_decided:
                pending_formal_validation += 1
            if cand["id"] not in reviews:
                pending_review += 1

    # ---- 市场机会 ------------------------------------------
    dc = discovery_center()
    bars_date = work.execute(
        "SELECT MAX(date) d FROM fetched_bars").fetchone()["d"]
    sector_counts: dict = {}
    sector_unknown = 0
    for cand in candidates:
        brief = briefs.get(cand["id"])
        sector = (brief or {}).get("sector_industry")
        if brief is None:
            key = "未备料"
        elif sector in (None, "", "UNKNOWN"):
            key = "UNKNOWN"
            sector_unknown += 1
        else:
            key = sector
        sector_counts[key] = sector_counts.get(key, 0) + 1
    total_chains = len(candidates)
    opportunities = {
        "date": dc.get("date"),
        "events": [{
            "symbol": e["symbol"], "name": e["name"],
            "event": e["trigger_condition"],
            "inst_net": e["inst_net"],
            "data_date": e["data_date"],
            "is_new": e["is_new"],
        } for e in dc.get("rows", [])],
        "events_count": dc.get("events"),
        "sector_distribution": {
            "counts": sector_counts,
            "unknown": sector_unknown,
            "total": total_chains,
            "unknown_pct": (round(
                100.0 * sector_unknown / total_chains, 1)
                if total_chains else None),
        },
        "coverage_note": COVERAGE_NOTE,
        "source_note": SOURCE_NOTE,
        "data_as_of": {"events_date": dc.get("date"),
                       "bars_date": bars_date},
    }

    # ---- 重点候选（展示排序不改变资格字段） ----------------
    focus_pool = []
    for cand in candidates:
        brief = briefs.get(cand["id"])
        if brief is None:
            continue
        cid = cand["id"]
        chain_id = "MF-%d" % cid
        score = _parse(brief.get("score_json"), {}).get("score")
        ev = work.execute(
            "SELECT trigger_condition FROM discovery_events"
            " WHERE candidate_id = ? ORDER BY id DESC"
            " LIMIT 1", (cid,)).fetchone()
        focus_pool.append({
            "chain_id": chain_id,
            "candidate_id": cid,
            "symbol": cand["symbol"],
            "name": cand["name"],
            "discovery_reason": ev["trigger_condition"]
            if ev else None,
            "brief_status": brief["status"],
            "opportunity_type": brief["opportunity_type"]
            or "unclassified",
            "display_state": _display_state(
                cand, brief, reviews.get(cid),
                decisions.get(chain_id), dc.get("date")),
            "score": score,
            "rank_in_type": brief["rank_in_type"],
            "_sort": (STATUS_PRIORITY.get(brief["status"], 9),
                      -(score if score is not None else -1.0),
                      brief["rank_in_type"]
                      if brief["rank_in_type"] is not None
                      else 10 ** 9,
                      cid),
            "_review": reviews.get(cid),
            "_decision": decisions.get(chain_id),
        })
    focus_pool.sort(key=lambda r: r["_sort"])
    focus = []
    for row in focus_pool[:FOCUS_LIMIT]:
        dossier_data = None
        if trial is not None:
            ar = trial.execute(
                "SELECT dossier_path FROM trial_archives"
                " WHERE chain_id = ?",
                (row["chain_id"],)).fetchone()
            if ar is not None:
                try:
                    dossier_data = json.loads(Path(
                        ar["dossier_path"]).read_text(
                        encoding="utf-8"))
                except (OSError, ValueError):
                    dossier_data = None
        focus.append({
            "chain_id": row["chain_id"],
            "symbol": row["symbol"],
            "name": row["name"],
            "stock_label": "%s %s（%s）" % (
                row["symbol"], row["name"], row["chain_id"]),
            "discovery_reason": row["discovery_reason"],
            "display_state": row["display_state"],
            "brief_status": row["brief_status"],
            "opportunity_type": row["opportunity_type"],
            "score": row["score"],
            "completeness": _evidence_completeness(
                dossier_data),
            "next_action": _next_action(
                briefs[row["candidate_id"]], row["_review"],
                row["_decision"]),
        })

    # ---- 风险与异常（条件成立才出现，不留空警告框） --------
    anomalies = []
    linkage = _run_linkage()
    # 业务日期透传：新鲜度判定与本页 today 同口径，不再各自取墙钟
    fresh = freshness(today=date.fromisoformat(today))
    expected = fresh.get("expected_latest_trading_day")
    latest_event = fresh.get("latest_event_date")
    if last_run is not None and last_run["status"] == "failed":
        detail = "run #%s：%s" % (last_run["run_id"],
                                  last_run.get("error"))
        bound0 = linkage.get("bound_run") or {}
        if bound0:
            detail += ("；首页数字为最近成功运行 #%s"
                       "（%s，结束于 %s）的结果，未静默"
                       "沿用" % (bound0.get("legacy_run_id"),
                                 bound0.get("status"),
                                 bound0.get("finished_at")))
        anomalies.append({
            "level": "error", "title": "最近一轮运行失败",
            "detail": detail})
    bound_rec = linkage.get("bound_run") or {}
    if bound_rec.get("status") == "PARTIAL_SUCCESS":
        anomalies.append({
            "level": "warning", "title": "最近成功运行部分成功",
            "detail": "run #%s 为 PARTIAL_SUCCESS：%s"
                      "（部分成功不等于完全成功，明细见"
                      "运行中心）" % (
                          bound_rec.get("legacy_run_id"),
                          bound_rec.get("error_summary"))})
    if fresh.get("stale"):
        lag = _lag_days(expected, latest_event)
        anomalies.append({
            "level": "error", "title": "发现数据断更",
            "detail": "最新发现日 %s，滞后于最近交易日 %s"
                      "（滞后 %s 天），请先运行试用运行器"
                      % (latest_event, expected, lag)})
    bars_lag = _lag_days(expected, bars_date)
    if bars_lag and bars_lag > 0:
        anomalies.append({
            "level": "warning", "title": "行情数据滞后",
            "detail": "bars 截至 %s，滞后于最近交易日 %s"
                      "（%d 天）" % (bars_date, expected,
                                     bars_lag)})
    anomalies.append({
        "level": "warning", "title": "单一来源",
        "detail": "发现（inst_lhb_live）与行情（腾讯 qfq）"
                  "均为单源，未经独立双源核验；事件质量状态"
                  " UNVERIFIED，复核 clean 不得读作已核验"})
    if sector_unknown:
        anomalies.append({
            "level": "warning", "title": "板块证据缺失",
            "detail": "板块 UNKNOWN %d/%d（%.1f%%，"
                      "MF-SECTOR-001 未关闭），行业分布以"
                      "未知如实呈现，不猜测补齐"
                      % (sector_unknown, total_chains,
                         100.0 * sector_unknown
                         / total_chains if total_chains else 0)})
    unexplained = sum(1 for r in reviews.values()
                      if r["verdict"] == "unexplained")
    disc_total = sum(len(_parse(r["discrepancies_json"], []))
                     for r in reviews.values())
    if unexplained or disc_total:
        anomalies.append({
            "level": "error", "title": "复核差异未解释",
            "detail": "unexplained %d 条、差异项共 %d 项"
                      "（见验证工作台逐项引用）"
                      % (unexplained, disc_total)})
    blocked = sum(1 for r in reviews.values()
                  if r["verdict"] == "blocked_upstream")
    if blocked:
        anomalies.append({
            "level": "error", "title": "研究阻断（上游）",
            "detail": "复核 blocked_upstream %d 项" % blocked})
    pending_evidence = sum(
        1 for b in briefs.values()
        if b["status"] == "pending_evidence")
    if pending_evidence:
        anomalies.append({
            "level": "warning", "title": "研究阻断（待补证）",
            "detail": "备料 pending_evidence %d 只，证据"
                      "齐全性门禁未过" % pending_evidence})
    no_bars = work.execute(
        "SELECT COUNT(*) n FROM candidates c WHERE NOT EXISTS"
        " (SELECT 1 FROM fetched_bars b WHERE b.symbol ="
        " c.symbol)").fetchone()["n"]
    if no_bars:
        anomalies.append({
            "level": "warning", "title": "无行情覆盖",
            "detail": "%d 只候选无 bars（北交所 / 可转债等"
                      "市场段行情包不支持），备料与窗口"
                      "无法计算" % no_bars})

    # ---- 持续跟踪 ------------------------------------------
    chains = []
    entry = mf41.mf41_entry()
    if entry is not None:
        points = _order_points([{
            "point": c["point"], "due_date": c.get("due"),
            "status": c["status"],
            "stock_ret_pct": c.get("stock_ret_pct"),
            "excess_ret_pct": c.get("excess_ret_pct"),
            "adverse_pct": c.get("max_drawdown_close_pct"),
        } for c in entry["checkpoints"]])
        chains.append({
            "chain_id": entry["chain_id"],
            "symbol": entry["symbol"],
            "name": entry["name"],
            "kind_label": entry["kind_label"],
            "anchor_date": (entry.get("anchor") or {}).get(
                "date"),
            "anchor_close": (entry.get("anchor") or {}).get(
                "close"),
            "points": points,
            "next_checkpoint": next(
                (p for p in points
                 if p["status"] != "completed"), None),
        })
    if trial is not None:
        tconn = store.connect()
        for t in store.tracking_board(tconn):
            points = _order_points([{
                "point": p["point"],
                "due_date": p.get("due_date"),
                "status": p["status"],
                "stock_ret_pct": p.get("stock_ret_pct"),
                "excess_ret_pct": p.get("excess_ret_pct"),
                "adverse_pct": p.get("max_adverse_pct"),
            } for p in t["points"]])
            chains.append({
                "chain_id": t["chain_id"],
                "symbol": t["symbol"],
                "name": t["name"],
                "kind_label": "试用 Forward（本终端登记，"
                              "与正式统计分开）",
                "anchor_date": t["anchor_date"],
                "anchor_close": t["anchor_close"],
                "points": points,
                "next_checkpoint": next(
                    (p for p in points
                     if p["status"] != "completed"), None),
            })
        tconn.close()

    # ---- P1 可复核映射：每个首页数字 → 查询/来源/口径 ----
    queried_at = store.now_iso()
    mf54_focus = next((f for f in focus
                       if f["chain_id"] == "MF-54"), None)
    traceability = [
        {"key": "today_new", "label": "今日新发现",
         "value": today_new,
         "source": "试用库 trial_daily_summary",
         "query": "run_date = %s 的当日摘要 new_candidates"
                  % today,
         "data_date": summary["run_date"] if summary else None,
         "definition": HOME_COUNT_DEFINITIONS[0],
         "queried_at": queried_at},
        {"key": "today_events", "label": "今日发现事件",
         "value": today_events,
         "source": "试用库 trial_daily_summary",
         "query": "run_date = %s 的当日摘要 events_today"
                  % today,
         "data_date": summary["run_date"] if summary else None,
         "definition": "当日摘要口径（发现事件数，与新增"
                       "候选不同口径、不可相加）",
         "queried_at": queried_at},
        {"key": "pending_research", "label": "待研究候选",
         "value": pending_research,
         "source": "工作副本 pool_briefs / candidates",
         "query": "asof=%s 备料状态非 ready 的链数" % asof,
         "data_date": asof,
         "definition": HOME_COUNT_DEFINITIONS[1],
         "queried_at": queried_at},
        {"key": "pending_formal_validation",
         "label": "待验证候选（正式口径）",
         "value": pending_formal_validation,
         "source": "工作副本 pool_briefs / "
                   "validation_decisions",
         "query": "asof=%s 备料 ready 且无正式验证结论"
                  "的链数" % asof,
         "data_date": asof,
         "definition": HOME_COUNT_DEFINITIONS[2],
         "queried_at": queried_at},
        {"key": "pending_review",
         "label": "待复核（复核口径）",
         "value": pending_review,
         "source": "工作副本 pool_briefs / brief_reviews",
         "query": "asof=%s 备料 ready 且未做备料复核"
                  "的链数" % asof,
         "data_date": asof,
         "definition": "与待验证（正式口径）为不同指标，"
                       "禁止同名混用（AUD-P4-02）；历史"
                       " trial_daily_summary 列 "
                       "pending_validation 存的即此口径",
         "queried_at": queried_at},
        {"key": "sector_unknown", "label": "板块 UNKNOWN",
         "value": sector_unknown,
         "source": "工作副本 pool_briefs",
         "query": "asof=%s 板块归属为空/UNKNOWN 的备料数"
                  % asof,
         "data_date": asof,
         "definition": "MF-SECTOR-001 未关闭：映射与候选"
                       "无重叠，如实呈现、不猜测补齐",
         "queried_at": queried_at},
        {"key": "mf54_completeness",
         "label": "MF-54 证据完整度",
         "value": (mf54_focus["completeness"]["label"]
                   if mf54_focus and
                   mf54_focus.get("completeness") else None),
         "source": "试用库 trial_archives 研究档案",
         "query": "MF-54 档案六项齐备度派生（缺项见重点"
                  "候选表）",
         "data_date": asof,
         "definition": HOME_COUNT_DEFINITIONS[4],
         "queried_at": queried_at},
    ]

    _bound = linkage.get("bound_run") or {}
    for _t in traceability:
        _t["bound_run_id"] = _bound.get("legacy_run_id")
        _t["bound_run_finished_at"] = _bound.get(
            "finished_at")

    return {
        "available": True,
        "today": today,
        "asof_date": asof,
        "page_generated_at": queried_at,
        "run_linkage": linkage,
        "traceability": traceability,
        "counts": {
            "today_new": today_new,
            "today_events": today_events,
            "pending_research": pending_research,
            "pending_formal_validation":
                pending_formal_validation,
            "pending_review": pending_review,
            "total_chains": total_chains,
            "judge_status": "NOT_EVALUABLE",
        },
        "last_run": last_run,
        "last_summary": ({"run_date": summary["run_date"],
                          "asof_date": summary["asof_date"]}
                         if summary else None),
        "opportunities": opportunities,
        "focus": focus,
        "anomalies": anomalies,
        "tracking": {"chains": chains,
                     "sample_warning":
                     tracking_board()["sample_warning"]},
        "definitions": list(HOME_COUNT_DEFINITIONS),
    }


# ------------------------------------------------------------------
# P1 首页与运行状态联动（DEC TRIAL 第四阶段）
# ------------------------------------------------------------------

def _run_linkage() -> dict:
    """首页数字与运行状态的联动关系：绑定最近成功运行
    （SUCCESS / PARTIAL_SUCCESS / ALREADY_INGESTED）的
    产物；最新运行 FAILED 时给出显式 warning 与最近成功
    运行时间，禁止把旧结果静默当作最新。"""
    out = {"bound_run": None, "latest_run": None,
           "latest_failed": False, "warning": None,
           "source": "trial_run_records"}
    try:
        conn = store.connect()
    except Exception:  # noqa: BLE001
        out["source"] = "试用库不可用"
        return out
    try:
        recs = store.run_records(conn)
    finally:
        conn.close()
    if not recs:
        out["source"] = "运行中心尚无记录"
        return out

    def _slim(r):
        return {"record_id": r["record_id"],
                "legacy_run_id": r["legacy_run_id"],
                "status": r["status"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "asof_date": r["asof_date"],
                "error_summary": r["error_summary"]}

    latest = recs[-1]
    bound = None
    for r in reversed(recs):
        if r["status"] in store.SUCCESSFUL_STATUSES:
            bound = r
            break
    out["latest_run"] = _slim(latest)
    out["bound_run"] = _slim(bound) if bound else None
    out["latest_failed"] = latest["status"] == "FAILED"
    if out["latest_failed"]:
        out["warning"] = (
            "最新一轮运行 #%s 已 FAILED；首页数字绑定最近"
            "成功运行 #%s（结束于 %s），旧结果已显式标注、"
            "未伪装为最新" % (
                latest["legacy_run_id"],
                bound["legacy_run_id"] if bound else "—",
                bound["finished_at"] if bound else "—"))
    elif bound is not None and \
            bound["status"] == "PARTIAL_SUCCESS":
        out["warning"] = (
            "最近成功运行 #%s 为 PARTIAL_SUCCESS（部分"
            "成功）：%s" % (bound["legacy_run_id"],
                            bound["error_summary"]))
    return out


# ------------------------------------------------------------------
# P2 运行中心 / P4 每日摘要历史（DEC TRIAL 第四阶段）
# ------------------------------------------------------------------

def run_center() -> dict:
    try:
        conn = store.connect()
    except Exception as e:  # noqa: BLE001
        return {"available": False,
                "reason": "试用库不可用：%s" % e}
    try:
        recs = store.run_records(conn)
    finally:
        conn.close()
    counts = {s: 0 for s in store.RUN_STATUSES}
    for r in recs:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {
        "available": True,
        "records": recs,
        "status_counts": counts,
        "statuses": list(store.RUN_STATUSES),
        "note": "PARTIAL_SUCCESS 为部分成功（有逐候选"
                "失败），与 SUCCESS 严格区分、禁止合并"
                "显示；历史轮（#1-#5）迁入时原记录没有的"
                "字段为缺失（None），未补造；二值时代"
                "（ok/failed）含逐候选失败仍记 ok 的轮次，"
                "迁入按 failures 实数改记 PARTIAL_SUCCESS"
                "并在此注明，不改记为 SUCCESS"
                "（AUD-P4-04）",
    }


def daily_summaries() -> dict:
    try:
        conn = store.connect()
    except Exception as e:  # noqa: BLE001
        return {"available": False,
                "reason": "试用库不可用：%s" % e}
    try:
        rows = store.summary_history(conn)
    finally:
        conn.close()
    return {
        "available": True,
        "rows": rows,
        "note": "按日追加、历史保留不覆盖；无数据的项为"
                "缺失（None）、不填零；待研究与待验证为"
                "不同管线口径、不可相加",
    }


# ------------------------------------------------------------------
# P5 候选全链路操作闭环（DEC TRIAL 第四阶段）
# ------------------------------------------------------------------

_CHAIN_STEPS = ("发现证据", "候选入池", "备料", "研究档案",
                "验证状态", "人工决策", "后续追踪")

# AUD-P4-06：档案 instance sha 锚的是运行实例——档案内
# 含逐轮重算时间戳（复核 reviewed_at、窗口 computed_at），
# 同内容跨轮 sha 必漂移。内容锚 = 剔除这两类易变键后的
# 规范化 JSON sha256，内容不变则跨轮不变、可独立复算。
_VOLATILE_KEYS = {"reviewed_at", "computed_at"}


def content_anchor(dossier: dict) -> str:
    def _strip(o):
        if isinstance(o, dict):
            return {k: _strip(v) for k, v in o.items()
                    if k not in _VOLATILE_KEYS}
        if isinstance(o, list):
            return [_strip(v) for v in o]
        return o

    import hashlib
    canon = json.dumps(_strip(dossier), ensure_ascii=False,
                       sort_keys=True)
    return hashlib.sha256(canon.encode()).hexdigest()


def _step(name, chain_id, ref, version, generated_at, status,
          block_reason, next_actions):
    return {"step": name, "chain_id": chain_id,
            "upstream_ref": ref, "data_version": version,
            "generated_at": generated_at, "status": status,
            "block_reason": block_reason,
            "next_actions": list(next_actions)}


def chain_view(chain_id: str) -> dict:
    """单链六步闭环视图：每步含 chain_id / 上游证据引用 /
    数据版本 / 生成时间 / 当前状态 / 阻断原因 / 下一步允许
    动作（仅管线动作，无任何交易措辞与入口）。"""
    if chain_id == "MF-41":
        return _chain_view_mf41()
    try:
        cid = int(str(chain_id).split("-")[-1])
    except (ValueError, IndexError):
        return {"available": False,
                "reason": "chain_id 格式不识别：%s" % chain_id}
    work = _ro(paths.work_db_path())
    if work is None:
        return {"available": False,
                "reason": "试用运行器尚未运行（无工作副本）"}
    cand = work.execute(
        "SELECT * FROM candidates WHERE id = ?",
        (cid,)).fetchone()
    if cand is None:
        return {"available": False,
                "reason": "候选不存在：%s" % chain_id}
    cand = dict(cand)
    steps = []
    ev = work.execute(
        "SELECT * FROM discovery_events WHERE candidate_id = ?"
        " ORDER BY id ASC LIMIT 1", (cid,)).fetchone()
    if ev is not None:
        ev = dict(ev)
        ev_last = dict(work.execute(
            "SELECT * FROM discovery_events"
            " WHERE candidate_id = ? ORDER BY id DESC"
            " LIMIT 1", (cid,)).fetchone())
        ev_n = work.execute(
            "SELECT COUNT(*) n FROM discovery_events"
            " WHERE candidate_id = ?", (cid,)).fetchone()["n"]
        steps.append(_step(
            "发现证据", chain_id,
            "discovery_events#%d（首见）…#%d（最新），共 %d 条"
            % (ev["id"], ev_last["id"], ev_n),
            ev.get("source_version") or ev.get("source_id"),
            ev.get("discovered_at"), "completed", None,
            ["查看原始证据（研究档案）"]))
    else:
        steps.append(_step(
            "发现证据", chain_id, None, None, None, "missing",
            "无发现事件记录", []))
    steps.append(_step(
        "候选入池", chain_id, "candidates#%d" % cid,
        "promotion_status=%s" % cand.get("promotion_status"),
        cand.get("first_seen_at"), "completed", None,
        ["等待备料"]))
    asof = None
    try:
        asof = work.execute(
            "SELECT MAX(asof_date) d FROM pool_briefs"
        ).fetchone()["d"]
    except sqlite3.OperationalError:
        asof = None
    brief = None
    review = None
    if asof:
        wconn = sqlite3.connect(
            "file:%s?mode=ro" % paths.work_db_path(), uri=True)
        wconn.row_factory = sqlite3.Row
        from market_first import brief_review as _review
        from market_first import briefs as _briefs
        brief = next((b for b in _briefs.get_briefs(
            wconn, asof_date=asof, view="HRV")
            if b["candidate_id"] == cid), None)
        review = next((r for r in _review.get_reviews(
            wconn, asof_date=asof, view="HRV")
            if r["candidate_id"] == cid), None)
        wconn.close()
    if brief is not None:
        block = None
        nxt = ["查看研究档案"]
        if brief["status"] == "pending_evidence":
            block = "证据齐全性门禁未过（备料待补证）"
            nxt = ["等待数据补证"]
        elif brief["status"] == "unclassified":
            nxt = ["待研判（未分类）"]
        steps.append(_step(
            "备料", chain_id, "pool_briefs#%s" % brief["id"],
            brief["brief_version"], brief["created_at"],
            brief["status"], block, nxt))
    else:
        steps.append(_step(
            "备料", chain_id, None, None, None, "missing",
            "尚无备料行", ["等待备料"]))
    trial = store.connect()
    try:
        arch = trial.execute(
            "SELECT * FROM trial_archives WHERE chain_id = ?",
            (chain_id,)).fetchone()
        decisions = store.decision_history(trial, chain_id)
        tracking = [t for t in store.tracking_board(trial)
                    if t["chain_id"] == chain_id]
    finally:
        trial.close()
    if arch is not None:
        anchor_txt = None
        try:
            dossier_data = json.loads(Path(
                arch["dossier_path"]).read_text(
                encoding="utf-8"))
            anchor_txt = content_anchor(dossier_data)
        except (OSError, ValueError):
            anchor_txt = None
        steps.append(_step(
            "研究档案", chain_id, arch["dossier_path"],
            "实例 sha256:%s；内容锚 sha256:%s" % (
                (arch["content_sha256"] or "")[:19],
                (anchor_txt or "不可用")[:19]),
            arch["generated_at"], "completed", None,
            ["查看档案", "复算评分分项",
             "按内容锚复算（剔除 reviewed_at/computed_at）"
             ]))
    else:
        steps.append(_step(
            "研究档案", chain_id, None, None, None, "missing",
            "尚无研究档案（未备料）", ["等待备料"]))
    if review is not None:
        steps.append(_step(
            "验证状态", chain_id,
            "brief_reviews（%s）" % review["chain_id"],
            review["reviewer"], review["reviewed_at"],
            "复核 %s；正式判定 NOT_EVALUABLE"
            % review["verdict"],
            "正式晋升判定 NOT_EVALUABLE：mf-judge-1.0 未登记"
            " approved 规则（未登记规则不产生正式判断）；"
            "clean 仅表示落字与重算一致",
            ["查看验证工作台逐项引用"]))
    else:
        steps.append(_step(
            "验证状态", chain_id, None, None, None, "missing",
            "尚无复核记录", ["待复核"]))
    if decisions:
        latest = decisions[-1]
        demo_note = ("演示决策（%s 记录，非用户真实决策，"
                     "不入正式 Forward 样本）"
                     % latest["actor"]) if latest["is_demo"] \
            else "用户决策"
        steps.append(_step(
            "人工决策", chain_id,
            "trial_decisions#%d" % latest["id"],
            "version %d（共 %d 版）" % (latest["version"],
                                        len(decisions)),
            latest["created_at"],
            "%s（%s）" % (store.DECISION_LABELS.get(
                latest["decision"], latest["decision"]),
                demo_note),
            None,
            ["可追加新决策（观察 / 放弃 / 继续研究）"]))
    else:
        steps.append(_step(
            "人工决策", chain_id, None, None, None, "pending",
            "尚无决策记录",
            ["可记录决策（观察 / 放弃 / 继续研究）"]))
    if tracking:
        t = tracking[0]
        pts = ["%s:%s（到期 %s）" % (
            p["point"], p["status"], p["due_date"])
            for p in _order_points(t["points"])]
        nxt_p = next((p for p in _order_points(t["points"])
                      if p["status"] != "completed"), None)
        steps.append(_step(
            "后续追踪", chain_id,
            "trial_tracking#%d" % t["id"],
            t.get("anchor_source"), t["created_at"],
            "tracking：" + "；".join(pts), None,
            ["等待检查点到期回写：%s" % nxt_p["point"]
             if nxt_p else "全部检查点已回写"]))
    else:
        steps.append(_step(
            "后续追踪", chain_id, None, None, None, "pending",
            "未登记追踪（观察决策后自动登记）",
            ["记录观察决策后进入追踪"]))
    return {"available": True, "chain_id": chain_id,
            "symbol": cand["symbol"], "name": cand["name"],
            "steps": steps,
            "note": "MF-54 演示决策为试用记录（is_demo），"
                    "不冒充用户决策、不入正式 Forward"}


def _chain_view_mf41() -> dict:
    """MF-41 试点独立链（只读试点档案文件，数值以落字
    为准）：与试用链并列保留，不并入试用统计。"""
    entry = mf41.mf41_entry()
    if entry is None:
        return {"available": False, "reason": "试点档案缺失"}
    dossier_path = paths.PILOT_DIR / "dossier.json"
    dossier = {}
    if dossier_path.exists():
        dossier = json.loads(dossier_path.read_text(
            encoding="utf-8"))
    s1 = dossier.get("stage1_discovery") or {}
    s2 = dossier.get("stage2_brief") or {}
    s3 = dossier.get("stage3_research") or {}
    s4 = dossier.get("stage4_validation") or {}
    versions = dossier.get("versions") or {}
    src = "pilot-002611/dossier.json"
    steps = [
        _step("发现证据", "MF-41",
              "discovery_events#%s（%s）" % (
                  s1.get("event_id"), src),
              "inst_lhb_live", s1.get("data_date"),
              "completed", None, ["查看发现卡 discovery_card"]),
        _step("候选入池", "MF-41",
              "生产池 candidates id=41（step0 核验 ✓）",
              "promotion_status=discovered", "2026-11-24",
              "completed", None, ["等待备料"]),
        _step("备料", "MF-41", src + ":stage2_brief",
              versions.get("brief"), None,
              s2.get("status") or "missing",
              s2.get("classification"),
              ["待研判（未分类）"]),
        _step("研究档案", "MF-41", src + ":stage3_research",
              s3.get("data_version") or versions.get(
                  "research"),
              s3.get("data_asof"), "completed（dependency_"
              "pending）",
              "结论生效门禁未关：conclusion_status="
              "dependency_pending",
              ["查看试点研究档案"]),
        _step("验证状态", "MF-41", src + ":stage4_validation",
              versions.get("pack_check"), None,
              "INSUFFICIENT；正式判定 NOT_EVALUABLE",
              s4.get("judge_status"),
              ["查看试点 validation.json 逐维度结论"]),
        _step("人工决策", "MF-41",
              "pilot_tracking.json（用户 2026-11-25 点选）",
              "用户决策（非演示）", "2026-11-25",
              "观察（不交易、追踪照常）", None,
              ["持续追踪至 T+20 关闭报告"]),
        _step("后续追踪", "MF-41",
              "pilot_tracking.json:checkpoints",
              (entry.get("anchor") or {}).get("source"),
              (entry.get("anchor") or {}).get("date"),
              "tracking：" + "；".join(
                  "%s:%s（到期 %s）" % (
                      c["point"], c["status"], c.get("due"))
                  for c in entry["checkpoints"]),
              None,
              ["等待检查点到期回写（T+10 12-08 / "
               "T+20 12-22）"]),
    ]
    return {"available": True, "chain_id": "MF-41",
            "symbol": entry["symbol"], "name": entry["name"],
            "steps": steps,
            "note": "试点独立链：只证链路、不入正式 "
                    "Forward 统计（n=1）"}
