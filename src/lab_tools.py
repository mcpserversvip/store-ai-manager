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

from src import jobs, store_tools, work_db

READ_ROUTES = set(store_tools.ROUTES)                 # /tools/pending, /tools/ledger, /tools/inventory
CAPTURE_ROUTES = {"/tools/request_capture", "/tools/query_job"}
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
        if self.path not in READ_ROUTES and self.path not in CAPTURE_ROUTES:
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
            else:
                result = self._query_job(args)
        except AuthRequired:
            return self._reply(403, {"ok": False, "error": "无有效授权窗口，不能抓拍"})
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


def make_lab_server(ledger_path, work_path, *, auth=None, port=0):
    """仅回环的实验工具服务：三只读工具（复用 store_tools）+ request_capture/query_job。"""
    catalog = yaml.safe_load(store_tools.INVENTORY.read_text(encoding="utf-8"))["inventory"]["skus"]
    server = HTTPServer(("127.0.0.1", port), LabHandler)
    server.ledger_path = Path(ledger_path)
    server.work_path = Path(work_path)
    server.auth = auth if auth is not None else CaptureAuth()
    server.catalog = catalog
    return server
