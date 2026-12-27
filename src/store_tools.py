"""Loopback-only, read-only O5 tools. No camera, microphone or network API clients."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

SHANGHAI = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "config" / "inventory.yaml"
LIMIT = 6
ROUTES = {
    "/tools/pending": set(),
    "/tools/ledger": {"date", "keyword"},
    "/tools/inventory": {"sku"},
}


def today():
    return datetime.now(SHANGHAI).date().isoformat()


def _ledger_source(c):
    """Read native sales from stock movements and only independent legacy rows."""
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    parts = []
    if "stall_stock_ledger" in tables:
        parts.append("""SELECT move_id id, biz_date day, variety_name ||
            CASE WHEN grade='' THEN '' ELSE '('||grade||')' END item,
            -delta_base_qty qty, base_unit unit, amount_cents cents, 'sale' direction
            FROM stall_stock_ledger WHERE kind='sale'""")
    if "ledger" in tables:
        meta = "ledger_meta" in tables
        direction = "m.direction" if meta else "NULL"
        join = "LEFT JOIN ledger_meta m ON m.ledger_id=l.id" if meta else ""
        exclude = "AND COALESCE(l.source_image,'') NOT LIKE 'stall_draft:%'" if parts else ""
        parts.append(f"""SELECT l.id, l.date day, l.item, l.qty, l.unit,
            CAST(ROUND(l.amount*100) AS INTEGER) cents, {direction} direction
            FROM ledger l {join} WHERE l.needs_review=0 {exclude}""")
    if not parts:
        raise sqlite3.OperationalError("缺少账本")
    return "(" + " UNION ALL ".join(parts) + ")"


def sales_metrics(c, day):
    row = c.execute(f"""SELECT COUNT(*), COALESCE(SUM(cents),0) FROM {_ledger_source(c)}
                        WHERE day=? AND direction='sale'""", (day,)).fetchone()
    return {"cnt": row[0], "cents": row[1]}


def pending_counts(c, day, now=None):
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"ledger", "stall_drafts"} & tables:
        raise sqlite3.OperationalError("缺少账本")
    legacy = drafts = 0
    if "ledger" in tables:
        legacy = c.execute("SELECT COUNT(*) FROM ledger WHERE date=? AND needs_review=1", (day,)).fetchone()[0]
    if "stall_drafts" in tables:
        at = (now or datetime.now(SHANGHAI)).isoformat(timespec="seconds")
        drafts = c.execute("SELECT COUNT(*) FROM stall_drafts WHERE state='pending' AND expires_at>=?",
                           (at,)).fetchone()[0]
    return legacy, drafts


def _rows(c, day, keyword):
    source = f"FROM {_ledger_source(c)} WHERE day=? AND instr(coalesce(item,''),?)>0"
    args = day, keyword
    summary = c.execute(f"""SELECT COUNT(*) n,
        SUM(CASE WHEN direction='sale' THEN cents ELSE 0 END) sales,
        SUM(CASE WHEN direction IS NULL THEN 1 ELSE 0 END) unclassified
        {source}""", args).fetchone()
    lines = c.execute(f"""SELECT id, substr(item,1,48) item, qty, substr(unit,1,12) unit,
                      cents/100.0 amount, direction {source} ORDER BY id DESC LIMIT ?""",
                      (*args, LIMIT)).fetchall()
    unclassified = summary["unclassified"] or 0
    total = None
    if not summary["n"]:
        answer = "未查到匹配的已确认流水。"
    elif unclassified == summary["n"]:
        answer = "匹配的流水尚未区分进货和销售，暂时查不到销售额。"
    else:
        total = summary["sales"] / 100
        answer = f"已确认销售额为{total:.2f}元。"
        if unclassified:
            answer += f"另有{unclassified}笔未分类，未计入。"
    return {"date": day, "confirmed_count": summary["n"], "answer": answer,
            "confirmed_sales_yuan": total, "unclassified_count": unclassified,
            "recent": [dict(row) for row in lines], "truncated": summary["n"] > LIMIT}


def _stock(c, sku, catalog):
    rows = []
    for product in catalog:
        if sku and sku not in (product["name"], product["id"]):
            continue
        r = c.execute("""SELECT ts,est_qty FROM inventory_snapshots WHERE sku_id=?
                         ORDER BY ts DESC,id DESC LIMIT 1""", (product["id"],)).fetchone()
        qty = r["est_qty"] if r else None
        rows.append({"id": product["id"], "name": product["name"], "unit": product["unit"],
                     "threshold": product["reorder_threshold"], "observed_at": r["ts"] if r else None,
                     "visible_qty": qty if type(qty) is int and qty >= 0 else None})
    return {"items": rows[:LIMIT], "truncated": len(rows) > LIMIT,
            "scope": "仅最近可见数量，空值表示未知。不可当作账面或当前库存。未核账不建议调货。"}


def query(db_path, path, args, catalog, *, demo=False):
    """One read transaction per request. Never initialise a missing database."""
    if path not in ROUTES or not isinstance(args, dict) or not set(args) <= ROUTES[path]:
        raise ValueError("工具或参数不支持")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 64 for v in args.values()):
        raise ValueError("参数应为非空短文本")
    day = args.get("date", today())
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("日期须为 YYYY-MM-DD")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        c.execute("PRAGMA trusted_schema=OFF")
        c.execute("BEGIN")
        if path == "/tools/pending":
            legacy, drafts = pending_counts(c, day)
            n = legacy + drafts
            result = {"date": day, "pending_count": n,
                      "answer": ("演示账本，" if demo else "") + f"今天有{n}笔账待确认。"}
            if drafts:
                result["drafts"] = [dict(r) for r in c.execute(
                    """SELECT draft_id, version, kind, total_amount_cents, substr(summary,1,180) AS summary
                       FROM stall_drafts WHERE state='pending' AND expires_at>=?
                       ORDER BY draft_id DESC LIMIT ?""",
                    (datetime.now(SHANGHAI).isoformat(timespec="seconds"), LIMIT))]
        elif path == "/tools/ledger":
            result = _rows(c, day, args.get("keyword", "").strip())
            if demo:
                result["answer"] = "演示账本，" + result["answer"]
        else:
            result = _stock(c, args.get("sku", "").strip(), catalog)
    return {"ok": True, "demo": demo, **result}


class ToolHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *args):
        pass  # Never log arbitrary request parameters, OCR text, or responses.

    def _reply(self, status, data):
        try:
            body = json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
            if len(body.decode()) > 3900:
                raise ValueError("oversize")
        except (ValueError, UnicodeError):
            status = 503
            body = json.dumps({"ok": False, "error": "结果异常，暂时查不到"}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ROUTES:
            return self._reply(404, {"ok": False, "error": "未知工具"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if (not 0 < size <= 4096 or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError("invalid request")
            args = json.loads(self.rfile.read(size).decode("utf-8"))
            result = query(self.server.db_path, self.path, args, self.server.catalog, demo=self.server.demo)
        except (ValueError, RecursionError):
            return self._reply(400, {"ok": False, "error": "查询参数无效，暂时查不到"})
        except (sqlite3.Error, OSError):
            return self._reply(503, {"ok": False, "error": "账本不可用，暂时查不到，请勿猜测数字"})
        print(f"{self.path} ok demo={self.server.demo}", flush=True)
        self._reply(200, result)


def make_server(db_path, *, demo=False, port=8000):
    catalog = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))["inventory"]["skus"]
    if demo:
        catalog = [dict(catalog[0], reorder_threshold=3, target_stock=6)]
    server = HTTPServer(("127.0.0.1", port), ToolHandler)
    server.db_path = Path(db_path)
    server.demo = demo
    server.catalog = catalog
    return server
