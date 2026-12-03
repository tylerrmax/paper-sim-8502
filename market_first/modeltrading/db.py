# -*- coding: utf-8 -*-
"""模型交易库连接：默认试用库（隔离口径）；生产部署经环境变量
PAPER_SIM_MODEL_DB 指向生产 db/sim.db（2026-12-03 生产批次接线：
迁移与播种均落生产库，入口连接随之指向生产库）。"""
import json, os, sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRIAL_DB = Path(os.environ["PAPER_SIM_MODEL_DB"]) \
    if os.environ.get("PAPER_SIM_MODEL_DB") \
    else ROOT / 'trial_runtime' / 'model_trading' / 'sim_model.db'
SRC_DB = ROOT / 'db' / 'sim.db'
TERMINAL = {'FILLED', 'CANCELLED', 'REJECTED', 'EXPIRED'}

def connect(path=None):
    p = Path(path) if path else TRIAL_DB
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    return conn

def init_trial_db(src=None):
    src_path = Path(src) if src else SRC_DB
    TRIAL_DB.parent.mkdir(parents=True, exist_ok=True)
    if TRIAL_DB.exists():
        try:
            _c = sqlite3.connect('file:%s?mode=ro' % TRIAL_DB, uri=True)
            _ok = _c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='fills'").fetchone()[0]
            _c.close()
        except Exception:
            _ok = 0
        if not _ok:
            TRIAL_DB.unlink()
    if not TRIAL_DB.exists():
        s = sqlite3.connect('file:%s?mode=ro' % src_path, uri=True)
        d = sqlite3.connect(str(TRIAL_DB))
        try:
            s.backup(d)
        finally:
            d.close(); s.close()
    conn = connect()
    try:
        migrate(conn)
    finally:
        conn.close()
    return TRIAL_DB

def migrate(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fills)")}
    for col in ('order_id', 'fill_model_version', 'fee_detail'):
        if col not in cols:
            conn.execute("ALTER TABLE fills ADD COLUMN %s TEXT" % col)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS paper_orders(
      order_id TEXT PRIMARY KEY, account TEXT, symbol TEXT, market TEXT,
      side TEXT, order_type TEXT, limit_price REAL, trigger_price REAL,
      trigger_action TEXT, qty REAL, filled_qty REAL DEFAULT 0,
      avg_fill_price REAL, status TEXT, validity TEXT, expire_date TEXT,
      source TEXT, chain_id TEXT, candidate_id TEXT, research_id TEXT,
      decision_id TEXT, basis_grade TEXT, fill_model_version TEXT,
      matching_halted INTEGER DEFAULT 0, halt_reason TEXT,
      terminal_reason TEXT, created_at TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS paper_order_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, ts TEXT,
      event TEXT, from_status TEXT, to_status TEXT, actor TEXT,
      reason TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS intent_inbox(
      id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT UNIQUE,
      account TEXT, symbol TEXT, side TEXT, signal_date TEXT,
      signal_price REAL, block_reason TEXT, entered_at TEXT, status TEXT,
      disposition TEXT, disposed_by TEXT, disposed_at TEXT, note TEXT,
      result_order_id TEXT);
    CREATE TABLE IF NOT EXISTS gate_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, market TEXT,
      action TEXT, reason TEXT);
    CREATE TABLE IF NOT EXISTS instrument_meta(
      symbol TEXT PRIMARY KEY, market TEXT, name TEXT, kind TEXT,
      board TEXT, lot_size INTEGER, tick_kind TEXT, st_flag INTEGER DEFAULT 0,
      listed_days INTEGER, halted INTEGER DEFAULT 0);
    """)
    conn.commit()

def log_event(conn, order_id, event, from_status, to_status, actor, reason=None, detail=None, ts=None):
    conn.execute(
        "INSERT INTO paper_order_events(order_id,ts,event,from_status,to_status,actor,reason,detail)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (order_id, ts, event, from_status, to_status, actor, reason,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None))

def get_meta(conn, symbol):
    r = conn.execute("SELECT * FROM instrument_meta WHERE symbol=?", (symbol,)).fetchone()
    return dict(r) if r else None

def upsert_meta(conn, **kw):
    cols = ['symbol','market','name','kind','board','lot_size','tick_kind','st_flag','listed_days','halted']
    vals = [kw.get(c) for c in cols]
    conn.execute("INSERT OR REPLACE INTO instrument_meta(%s) VALUES(%s)" % (','.join(cols), ','.join('?'*len(cols))), vals)
    conn.commit()
