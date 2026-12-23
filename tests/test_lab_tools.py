"""V01 O5 实验工具回归：回环、登记名、授权窗口、结构化拒绝、幂等、503/400、并发查询。

只用临时账本 + 任务库；禁联网、不触真实相机。慢任务用独立连接模拟，不依赖真实采集。
"""
import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from scripts.store_tools import seed_demo
from src import jobs, lab_tools, work_db
from src.store_tools import ROOT


class LabToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.ledger = self.folder / "ledger.db"
        seed_demo(self.ledger)
        self.work = self.folder / "work.db"
        work_db.init(self.work)
        conn = work_db.connect(self.work)
        jobs.ensure_schema(conn)
        conn.close()
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self.server = self._serve(self.ledger, self.work)

    def _serve(self, ledger, work):
        server = lab_tools.make_lab_server(ledger, work, port=0)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        return server

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def post(self, route, args, code=200, server=None):
        target = server or self.server
        with closing(HTTPConnection(*target.server_address, timeout=3)) as client:
            client.request("POST", route, json.dumps(args), {"Content-Type": "application/json"})
            resp = client.getresponse()
            self.assertEqual(resp.status, code)
            return json.load(resp)

    def test_loopback_only(self):
        # 反例/验收：仅回环地址
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_registered_names_and_demo_unchanged(self):
        # 验收：登记名（V01 五工具 + J02 增 draft_reservation/stock_status = 七）；原演示配置仍 3 工具（未批准实验不向原版注册）；实验配置纯音频/视频关/自动会话与记忆关
        lab = json.loads((ROOT / "config/o5_lab.json").read_text(encoding="utf-8"))
        names = {t["name"] for t in lab["tools"]["custom"]["http"]}
        self.assertEqual(names, {"query_inventory", "query_ledger", "query_pending_reviews",
                                 "request_capture", "query_job",
                                 "draft_reservation", "stock_status"})
        for t in lab["tools"]["custom"]["http"]:
            self.assertTrue(t["url"].startswith("http://127.0.0.1:"))  # 仅回环
        demo = json.loads((ROOT / "config/o5_harness.draft.json").read_text(encoding="utf-8"))
        demo_names = {t["name"] for t in demo["tools"]["custom"]["http"]}
        self.assertNotIn("request_capture", demo_names)
        self.assertNotIn("query_job", demo_names)
        self.assertEqual(len(demo_names), 3)
        self.assertEqual(lab["foreground"]["mode"], "audio")
        self.assertFalse(lab["foreground"]["autoStartSession"])
        self.assertFalse(lab["foregroundMemory"]["enabled"])
        self.assertFalse(lab["video"]["enabled"])

    def test_readonly_tools_reused(self):
        # 验收：复用三个只读工具，结果与 store_tools 一致
        self.assertEqual(self.post("/tools/pending", {})["pending_count"], 1)
        self.assertEqual(self.post("/tools/ledger", {})["confirmed_sales_yuan"], 240)
        self.assertIn("items", self.post("/tools/inventory", {}))

    def test_request_capture_requires_window(self):
        # 反例：无有效授权窗口不能抓拍
        self.post("/tools/request_capture", {"kind": "receipt"}, code=403)
        self.server.auth.grant(seconds=60)
        r = self.post("/tools/request_capture", {"kind": "receipt"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["state"], "queued")
        self.assertIn("job_id", r)

    def test_duplicate_request_same_task(self):
        # 验收：重复请求同任务（同窗口+同 kind → 确定性请求号 → 幂等重放）
        self.server.auth.grant(seconds=60)
        a = self.post("/tools/request_capture", {"kind": "receipt"})
        b = self.post("/tools/request_capture", {"kind": "receipt"})
        self.assertEqual(a["job_id"], b["job_id"])
        c = self.post("/tools/request_capture", {"kind": "shelf"})  # 异类 → 不同任务
        self.assertNotEqual(a["job_id"], c["job_id"])

    def test_structural_rejections(self):
        # 反例：模型不能提供文件路径/命令/外部URL/确认标志/通知开关——多余参数一律 400（非提示词拒绝）
        self.server.auth.grant(seconds=60)
        for bad in ({"kind": "receipt", "path": "/etc/passwd"},
                    {"kind": "receipt", "url": "http://evil"},
                    {"kind": "receipt", "confirm": True},
                    {"kind": "receipt", "notify": True},
                    {"kind": "receipt", "exec": "rm"},
                    {"kind": "receipt", "bypass": True}):
            self.post("/tools/request_capture", bad, code=400)
        self.post("/tools/request_capture", {"kind": "smoke_fire"}, code=400)  # 伪造 kind
        self.post("/tools/query_job", {"job_id": 1, "path": "/x"}, code=400)  # 多余参数
        self.post("/tools/confirm", {"id": 1}, code=404)  # 未知路由

    def test_missing_work_db_503(self):
        # 验收：缺库 503，且不创建库
        missing = self.folder / "missing.db"
        server = self._serve(self.ledger, missing)
        server.auth.grant(seconds=60)
        result = self.post("/tools/request_capture", {"kind": "receipt"}, code=503, server=server)
        self.assertFalse(result["ok"])
        self.assertFalse(missing.exists())  # 缺库保持缺失，不创建

    def test_query_job(self):
        # 验收：query_job 返回状态；未知/非法 job_id → 400
        self.server.auth.grant(seconds=60)
        r = self.post("/tools/request_capture", {"kind": "receipt"})
        q = self.post("/tools/query_job", {"job_id": r["job_id"]})
        self.assertEqual(q["state"], "queued")
        self.post("/tools/query_job", {"job_id": 99999}, code=400)  # 不存在 → JobError → 400
        self.post("/tools/query_job", {"job_id": "abc"}, code=400)  # 类型校验

    def test_query_during_slow_task(self):
        # 验收：伪慢任务并发查询——任务认领为 running 后模拟慢处理，query_job 不被阻塞
        self.server.auth.grant(seconds=60)
        r = self.post("/tools/request_capture", {"kind": "receipt"})
        jid = r["job_id"]
        conn = work_db.connect(self.work)
        version = jobs.get(conn, jid)["version"]
        jobs.claim(conn, jid, version)  # → running
        conn.close()
        done = threading.Event()

        def slow_finish():
            time.sleep(0.5)  # 模拟慢识别
            c = work_db.connect(self.work)
            row = jobs.get(c, jid)
            jobs.finish(c, jid, row["version"], "succeeded", {"candidates": {"rows": 1}})
            c.close()
            done.set()

        t = threading.Thread(target=slow_finish, daemon=True)
        t.start()
        self.addCleanup(done.wait, 3)
        started = time.monotonic()
        q = self.post("/tools/query_job", {"job_id": jid})
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.3)  # 查询未被慢处理阻塞
        self.assertEqual(q["state"], "running")  # 慢处理期间任务在 running 可查

    def test_window_expiry(self):
        # 验收：授权窗口过期 → 拒绝（无有效授权不能抓拍）
        self.server.auth.grant(seconds=0.05)
        time.sleep(0.12)
        self.post("/tools/request_capture", {"kind": "receipt"}, code=403)


if __name__ == "__main__":
    unittest.main()
