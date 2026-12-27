"""O5 实验工具：仅回环，复用三只读查询 + 受限拍摄请求/任务查询。

边界（V01 卡片 + 接口与真值 §4）：
- 仅回环地址（127.0.0.1）；受限 JSON；独立实验配置（config/o5_lab.json），原演示配置不变。
- request_capture 是显式在场授权的一次性动作：无有效授权窗口不能抓拍；
  参数仅收 kind（receipt/shelf），文件路径、命令、外部 URL、确认标志、通知开关——一律结构化拒绝（400，非提示词拒绝）。
- 长任务先返回编号（jobs.submit），稍后主动查结果（query_job → jobs.get），不等云推理。
- 重复请求同任务：确定性 request_id（kind+授权窗口）+ jobs 幂等重放。
- 三只读工具复用 store_tools.query；任务工具用 work_db 持久任务库（与账本库分离）。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

from src import jobs, reservations, stock, store_tools, work_db

READ_ROUTES = set(store_tools.ROUTES)                 # /tools/pending, /tools/ledger, /tools/inventory
CAPTURE_ROUTES = {"/tools/request_capture", "/tools/query_job"}
ORDER_ROUTES = {"/tools/draft_reservation", "/tools/stock_status"}  # J02：只整理草稿与查可售量
MAX_RESPONSE_CHARS = 3900
WINDOW_SECONDS = 60                                   # 授权窗口默认时长（秒）


class AuthRequired(Exception):
    """无有效授权窗口——不能抓拍。"""


class CaptureAuth:
    """在场授权窗口：由受信任本地入口（grant）开启，不经 HTTP，模型无法伪造。

    限时（默认 60 秒）：窗口内 request_capture 按 kind 幂等（重复请求同任务）；
    窗口过期或从未授权 → 拒绝。「一次性动作」指每次 grant 是一个显式、限时、非永久的授权会话。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._window = None  # (window_id, expires_at)

    def grant(self, seconds=WINDOW_SECONDS) -> str:
        """受信任本地入口开启授权窗口（不经 HTTP 暴露）。"""
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            raise ValueError("授权时长须为正数")
        with self._lock:
            self._window = (secrets.token_hex(8), time.monotonic() + seconds)
            return self._window[0]

    def _current(self):
        with self._lock:
            if self._window is None:
                return None
            window_id, expires = self._window
            if time.monotonic() > expires:
                self._window = None
                return None
            return window_id

    def valid(self) -> bool:
        return self._current() is not None


class LabHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *args):
        pass  # 绝不记录请求参数或响应

    def _reply(self, status, data):
        try:
            body = json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
            if len(body.decode()) > MAX_RESPONSE_CHARS:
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
        if (self.path not in READ_ROUTES and self.path not in CAPTURE_ROUTES
                and self.path not in ORDER_ROUTES):
            return self._reply(404, {"ok": False, "error": "未知工具"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if (not 0 < size <= 4096 or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError("invalid request")
            args = json.loads(self.rfile.read(size).decode("utf-8"))
            if self.path in READ_ROUTES:
                result = store_tools.query(self.server.ledger_path, self.path, args,
                                           self.server.catalog, demo=False)
            elif self.path == "/tools/request_capture":
                result = self._request_capture(args)
            elif self.path == "/tools/query_job":
                result = self._query_job(args)
            elif self.path == "/tools/draft_reservation":
                result = self._draft_reservation(args)
            else:
                result = self._stock_status(args)
        except AuthRequired:
            return self._reply(403, {"ok": False, "error": "无有效授权窗口，不能执行该操作"})
        except (ValueError, RecursionError):
            # jobs.JobError 是 ValueError 子类：未知任务/非法参数 → 400（不是 503）
            return self._reply(400, {"ok": False, "error": "参数或请求无效，暂时办不了"})
        except (sqlite3.Error, OSError, work_db.WorkDBError):
            return self._reply(503, {"ok": False, "error": "账本或任务库不可用，暂时办不了"})
        self._reply(200, result)

    def _request_capture(self, args):
        # 结构化拒绝：参数只收 kind；任何其它键（路径/命令/URL/确认/通知/bypass）一律 400
        if not isinstance(args, dict) or set(args) != {"kind"}:
            raise ValueError("request_capture 仅接受 kind 参数")
        kind = args["kind"]
        if kind not in jobs.KINDS:
            raise ValueError(f"kind 仅允许 {'/'.join(jobs.KINDS)}")
        window_id = self.server.auth._current()
        if window_id is None:
            raise AuthRequired()
        # 确定性请求号：同授权窗口 + 同 kind → 同任务（重复请求同任务）
        request_id = f"lab:{kind}:{window_id}"
        with closing(work_db.connect(self.server.work_path)) as conn:
            job = jobs.submit(conn, request_id, kind, {})
        return {"ok": True, "job_id": job["job_id"], "state": job["state"],
                "answer": f"已登记拍摄任务 {job['job_id']}，稍后用 query_job 查询"}

    def _query_job(self, args):
        if not isinstance(args, dict) or set(args) != {"job_id"}:
            raise ValueError("query_job 仅接受 job_id 参数")
        job_id = args["job_id"]
        if not isinstance(job_id, int) or isinstance(job_id, bool) or job_id < 1:
            raise ValueError("job_id 须为正整数")
        with closing(work_db.connect(self.server.work_path)) as conn:
            row = jobs.get(conn, job_id)  # 不存在 → JobError（ValueError 子类）→ 400，非 503
        return {"ok": True, "job_id": row["job_id"], "state": row["state"],
                "version": row["version"], "result": row["result"]}

    def _draft_reservation(self, args):
        """J02 draft_reservation：只生成草稿候选（不确认、不占货）。确认权留在本地（J01）。

        关联当次授权（窗口）与请求号；缺单位或指代不清先追问；已确认单修改转本地复核。
        结构化拒绝：仅收订单参数，多余键（确认/通知/路径/URL/注入参数）一律 400。
        """
        allowed = {"sku", "qty", "unit", "channel", "delivery", "order_ref"}
        if not isinstance(args, dict) or not set(args) <= allowed:
            raise ValueError("draft_reservation 仅接受 sku/qty/unit/channel/delivery/order_ref")
        window_id = self.server.auth._current()
        if window_id is None:
            raise AuthRequired()  # 关联当次授权：无有效授权窗口不能登记草稿
        sku, qty, unit = args.get("sku"), args.get("qty"), args.get("unit")
        order_ref = args.get("order_ref")
        request_id = f"lab:resv:{window_id}"
        # 缺单位追问（两斤还是两箱）——不生成草稿
        if not isinstance(unit, str) or not unit.strip():
            return {"ok": True, "need": "unit", "question": "请问是两斤还是两箱？",
                    "request_id": request_id}
        # 指代不清（缺订单号）追问——不猜订单 ID
        if not isinstance(order_ref, str) or not order_ref.strip():
            return {"ok": True, "need": "order_ref", "question": "请问为哪一笔订单留货？请指明订单号",
                    "request_id": request_id}
        if not isinstance(sku, str) or not sku.strip():
            raise ValueError("sku 不能为空")
        if type(qty) is not int or type(qty) is bool or qty <= 0:
            raise ValueError("qty 须为正整数箱")
        with closing(sqlite3.connect(self.server.ledger_path, timeout=10,
                                     isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            try:
                resv = reservations.draft_reservation(
                    conn, order_ref, sku, qty, unit,
                    channel=args.get("channel", ""), delivery=args.get("delivery", ""),
                    operator="voice-draft")
            except reservations.ReservationError as exc:
                if "已确认" in str(exc):
                    # 已确认单修改转本地：语音侧不改已确认订单
                    return {"ok": True, "need": "local", "request_id": request_id,
                            "message": "该订单已确认，修改请走本地复核 review_order.py"}
                raise ValueError(str(exc))
        # 只生成候选：草稿不占货，未人工确认前正式预留始终为 0
        return {"ok": True, "request_id": request_id, "reservation": resv,
                "note": "已生成草稿候选；未确认不占货，确认须本地人工"}

    def _stock_status(self, args):
        """J02 stock_status：可授权的实有/已留/可售/原因/更新时间；不泄露客户明细。询价不占货（只读，无需授权）。"""
        if not isinstance(args, dict) or set(args) != {"sku"}:
            raise ValueError("stock_status 仅接受 sku 参数")
        sku = args["sku"]
        if not isinstance(sku, str) or not sku.strip():
            raise ValueError("sku 不能为空")
        with closing(sqlite3.connect(self.server.ledger_path, timeout=10,
                                     isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            st = stock.stock_status(conn, sku)
            available = reservations.sellable(conn, sku)  # 建 reservations 表并算可售（实有−确认未交付）
            reserved = conn.execute(
                "SELECT COALESCE(SUM(qty),0) AS q FROM reservations "
                "WHERE sku=? AND state='confirmed'", (sku,)).fetchone()["q"]
            if not st["has_opening"]:
                reason = "无期初盘点，不承诺可售"
            elif available is None:
                reason = "可售未知，不承诺"
            else:
                reason = f"可售 = 实有 {st['on_hand']} − 已留(确认未交付) {reserved}"
            ts = conn.execute("SELECT COALESCE(MAX(updated_at),'') AS a FROM reservations "
                              "WHERE sku=?", (sku,)).fetchone()["a"]
            mv = conn.execute("SELECT COALESCE(MAX(created_at),'') AS a FROM stock_moves "
                              "WHERE sku=?", (sku,)).fetchone()["a"]
            updated_at = max([x for x in (ts, mv) if x], default=None)
        # 只报商品级聚合，不泄露单号/渠道等客户明细
        return {"ok": True, "sku": sku, "on_hand": st["on_hand"], "reserved": reserved,
                "available": available, "reason": reason, "updated_at": updated_at}


def make_lab_server(ledger_path, work_path, *, auth=None, port=0):
    """仅回环的实验工具服务：三只读工具（复用 store_tools）+ request_capture/query_job。"""
    catalog = yaml.safe_load(store_tools.INVENTORY.read_text(encoding="utf-8"))["inventory"]["skus"]
    server = HTTPServer(("127.0.0.1", port), LabHandler)
    server.ledger_path = Path(ledger_path)
    server.work_path = Path(work_path)
    server.auth = auth if auth is not None else CaptureAuth()
    server.catalog = catalog
    return server
