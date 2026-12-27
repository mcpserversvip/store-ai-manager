"""SQLite 台账（D3：板子本地唯一源，数据不出档口；可导出 Excel）。"""
from __future__ import annotations  # py3.9 兼容
import sqlite3
from contextvars import ContextVar
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "store.db"

_active_path = ContextVar("store_db", default=None)


def current_path() -> Path:
    return _active_path.get() or DB_PATH


_SCHEMA = """
CREATE TABLE IF NOT EXISTS attendance(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  staff_id TEXT NOT NULL,
  staff_name TEXT,
  direction TEXT CHECK(direction IN ('in','out')),
  clock_time TEXT NOT NULL,
  status TEXT CHECK(status IN ('normal','late','early_leave','pending','abnormal')),
  confidence REAL,
  frame_path TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  source_image TEXT,
  item TEXT, spec TEXT, qty REAL, unit TEXT, price REAL, amount REAL,
  ocr_score REAL,
  needs_review INTEGER DEFAULT 0,
  raw_text TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS inventory_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  sku_id TEXT NOT NULL,
  sku_name TEXT,
  est_qty INTEGER,
  source_image TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  level TEXT,
  detail TEXT,
  frame_path TEXT,
  notified INTEGER DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
"""


def conn() -> sqlite3.Connection:
    path = current_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    return c


def export_excel(path: str | None = None) -> str:
    """导出 CSV（Excel 可直接开）——台账数据主权在店里的兑现出口。"""
    import csv
    out = Path(path or (current_path().parent / f"ledger_export_{__import__('datetime').datetime.now():%Y%m%d}.csv"))
    with conn() as c:
        for table in ("attendance", "ledger", "inventory_snapshots", "alerts"):
            rows = c.execute(f"SELECT * FROM {table}").fetchall()
            with open(out, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow([f"# {table}"])
                if rows:
                    w.writerow(rows[0].keys())
                    for r in rows:
                        w.writerow(tuple(r))
    return str(out)