"""V02 实验入口回归：替身包装器全生命周期、配置/库隔离、模块导入、资源回收、端口冲突中止。

只用临时账本 + 任务库与替身包装器；禁联网、不触真实硬件、不触原厂包装器、不重跑初装器。
"""
import json
import socket
import tempfile
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from board import lab
from scripts.store_tools import seed_demo
from src import jobs, work_db
from src.store_tools import ROOT

LAB_CONFIG = ROOT / "config" / "o5_lab.json"


class LabEntryTest(unittest.TestCase):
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
        self.isolated = self.folder / "isolated"
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def test_stub_wrapper_full_lifecycle_and_isolation(self):
        # 验收：替身包装器走完整启动、请求、响应、释放；配置和数据库各归其位；退出后回收自己资源
        events, statuses, addr = [], [], {}

        def stub_wrapper(config_path, mode, log_path, ledger_path, server_address):
            events.append("startup")
            addr["v"] = server_address
            with closing(HTTPConnection(*server_address, timeout=3)) as client:
                client.request("POST", "/tools/pending", "{}", {"Content-Type": "application/json"})
                resp = client.getresponse()
                statuses.append(resp.status)
                resp.read()
            time.sleep(0.05)
            events.append("release")

        result = lab.launch(self.work, self.ledger, "audio", run_wrapper=stub_wrapper,
                            port=0, isolated_root=self.isolated, config_path=LAB_CONFIG)
        self.assertEqual(events, ["startup", "release"])  # 启动 → 请求/响应 → 释放
        self.assertEqual(statuses, [200])                  # HTTP 请求得到响应
        # 配置和数据库各归其位
        self.assertTrue((self.isolated / "lab.json").is_file())
        self.assertEqual(result["mode"], "audio")
        self.assertEqual(Path(result["db"]), self.work)
        self.assertEqual(Path(result["ledger"]), self.ledger)
        # 仅应用退出后回收自己资源：HTTP 服务已停（再连被拒）
        time.sleep(0.05)
        with self.assertRaises(OSError):
            with closing(HTTPConnection(*addr["v"], timeout=1)) as client:
                client.request("POST", "/tools/pending", "{}", {"Content-Type": "application/json"})
                client.getresponse()

    def test_build_lab_config_safety_posture(self):
        # 验收：实验配置纯音频、视频关、自动会话与记忆关、无密钥；七工具登记（V01 五 + J02 二）
        config = lab.build_lab_config(LAB_CONFIG)
        self.assertEqual(config["foreground"]["mode"], "audio")
        self.assertFalse(config["video"]["enabled"])
        self.assertFalse(config["foreground"]["autoStartSession"])
        self.assertFalse(config["foregroundMemory"]["enabled"])
        self.assertFalse(config["background"]["enabled"])
        self.assertEqual(config["foreground"]["apiKey"], "")
        names = {t["name"] for t in config["tools"]["custom"]["http"]}
        self.assertEqual(names, {"query_inventory", "query_ledger", "query_pending_reviews",
                                 "request_capture", "query_job",
                                 "draft_reservation", "stock_status"})

    def test_vendor_merge_only_allowed_fields(self):
        # 验收：合并原厂配置仅覆盖允许字段；厂原件零改动；安全 posture 强制
        vendor = {"foreground": {"taskPrompt": "vendor-prompt", "voice": "v-voice",
                                 "mode": "video", "keepMe": "kept"},
                  "tools": {"custom": {"http": [{"name": "vendor-tool"}]}},
                  "video": {"enabled": True}, "foregroundMemory": {"enabled": True},
                  "background": {"enabled": True}}
        vpath = self.folder / "vendor.json"
        vpath.write_text(json.dumps(vendor), encoding="utf-8")
        before = vpath.read_bytes()
        config = lab.build_lab_config(LAB_CONFIG, vpath)
        self.assertEqual(vpath.read_bytes(), before)                 # 厂原件零改动
        self.assertNotEqual(config["foreground"]["taskPrompt"], "vendor-prompt")  # 允许字段被实验配置覆盖
        self.assertEqual(config["foreground"]["keepMe"], "kept")     # 非允许字段保留
        # 七工具替换厂原件（vendor-tool 不再在列；V01 五 + J02 二）
        self.assertEqual({t["name"] for t in config["tools"]["custom"]["http"]},
                         {"query_inventory", "query_ledger", "query_pending_reviews",
                          "request_capture", "query_job",
                          "draft_reservation", "stock_status"})
        self.assertFalse(config["video"]["enabled"])                 # 安全 posture 强制关
        self.assertFalse(config["foregroundMemory"]["enabled"])
        self.assertFalse(config["background"]["enabled"])

    def test_missing_work_db_aborts_without_creating(self):
        # 反例：缺任务库 → 中止，不静默建库
        missing = self.folder / "missing.db"
        with self.assertRaises(OSError):
            lab.launch(missing, self.ledger, "audio", run_wrapper=lambda *a: None,
                       port=0, isolated_root=self.isolated, config_path=LAB_CONFIG)
        self.assertFalse(missing.exists())  # 缺库保持缺失

    def test_port_conflict_aborts_with_launch_error(self):
        # 反例：端口冲突 → 中止（LaunchError），不静默降级
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)
        with self.assertRaises(lab.LaunchError):
            lab.launch(self.work, self.ledger, "audio", run_wrapper=lambda *a: None,
                       port=busy_port, isolated_root=self.isolated, config_path=LAB_CONFIG)

    def test_invalid_mode_aborts(self):
        # 反例：非法模式 → 中止
        with self.assertRaises(lab.LaunchError):
            lab.launch(self.work, self.ledger, "video", run_wrapper=lambda *a: None,
                       port=0, isolated_root=self.isolated, config_path=LAB_CONFIG)

    def test_experimental_package_imports(self):
        # 验收：实验包导入 src/clients、相机和任务模块成功
        from src import camera, capture_worker, jobs as j, lab_tools, work_db as wdb
        from src.clients import feishu, minicpm  # noqa: F401
        self.assertTrue(callable(camera.authorize))
        self.assertTrue(callable(capture_worker.claim_next))
        self.assertTrue(callable(j.submit))
        self.assertTrue(callable(lab_tools.make_lab_server))

    def test_readonly_three_queries_regression_unchanged(self):
        # 验收：原三个查询回归无变化（经实验入口仍正确）
        results = {}

        def stub_wrapper(config_path, mode, log_path, ledger_path, server_address):
            for route in ("/tools/pending", "/tools/ledger", "/tools/inventory"):
                with closing(HTTPConnection(*server_address, timeout=3)) as client:
                    client.request("POST", route, "{}", {"Content-Type": "application/json"})
                    resp = client.getresponse()
                    results[route] = json.load(resp)

        lab.launch(self.work, self.ledger, "audio", run_wrapper=stub_wrapper, port=0,
                   isolated_root=self.isolated, config_path=LAB_CONFIG)
        self.assertEqual(results["/tools/pending"]["pending_count"], 1)
        self.assertEqual(results["/tools/ledger"]["confirmed_sales_yuan"], 240)
        self.assertIn("items", results["/tools/inventory"])


if __name__ == "__main__":
    unittest.main()
