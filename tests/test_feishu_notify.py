"""松果掌柜（PineaKeeper）飞书群机器人通知、签名校验、幂等补发与网页/语音接口回归测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from board import pineakeeper, pineakeeper_web
from src import chestnut_ops, feishu_notify, imu_guard
from src.clients import feishu


class _FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FeishuNotifyTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = pineakeeper.ensure_persistent_db(self.root / "store.db")
        self._old_webhook = os.environ.pop("FEISHU_WEBHOOK", None)
        self._old_secret = os.environ.pop("FEISHU_SECRET", None)
        self._old_app_id = os.environ.pop("FEISHU_APP_ID", None)
        self._old_app_secret = os.environ.pop("FEISHU_APP_SECRET", None)
        feishu._TOKEN_CACHE.clear()

    def tearDown(self):
        for k, v in (
            ("FEISHU_WEBHOOK", self._old_webhook),
            ("FEISHU_SECRET", self._old_secret),
            ("FEISHU_APP_ID", self._old_app_id),
            ("FEISHU_APP_SECRET", self._old_app_secret),
        ):
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        feishu._TOKEN_CACHE.clear()
        self.td.cleanup()

    def test_hmac_signing_and_config_masking(self):
        # 1. 保存私有配置：0600 权限，脱敏输出不泄露完整 URL 和签名密钥
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/11223344-5566-7788-99aa-bbccddeeff00"
        feishu_notify.save_config(self.db_path, webhook_url=url, secret="my-top-secret-key", enabled=True)
        cfg_file = feishu_notify.config_path_for_db(self.db_path)
        self.assertTrue(cfg_file.is_file())
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

        pub = feishu_notify.public_config_status(self.db_path)
        self.assertTrue(pub["configured"])
        self.assertTrue(pub["active"])
        self.assertTrue(pub["has_secret"])
        self.assertNotIn("11223344-5566", pub["masked_url"])
        self.assertNotIn("my-top-secret-key", json.dumps(pub))

        # 2. 发送测试卡片应携带官方 v2 timestamp + sign
        captured: list[dict] = []

        def fake_urlopen(req, timeout=15):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"code": 0})

        with patch.object(feishu.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = feishu_notify.send_test_card(self.db_path)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured), 1)
        body = captured[0]
        self.assertEqual(body["msg_type"], "interactive")
        self.assertIn("timestamp", body)
        self.assertEqual(body["sign"], feishu.make_sign(body["timestamp"], "my-top-secret-key"))

        # 3. 清除配置后环境变量与状态均归零
        feishu_notify.save_config(self.db_path, clear=True)
        self.assertFalse(feishu_notify.is_enabled(self.db_path))
        self.assertIsNone(os.environ.get("FEISHU_WEBHOOK"))

    def test_tamper_alert_failure_and_idempotent_retry(self):
        feishu_notify.save_config(
            self.db_path,
            webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-tamper-hook",
            enabled=True,
            notify_alert=True,
        )
        rec = imu_guard.record_tamper_event(self.db_path, "倾角偏移 24.5°")
        aid = rec["alert_id"]

        # 首次断网失败 -> 落库 feishu='failed'，告警保留
        with patch.object(feishu, "send_card", side_effect=OSError("network down")):
            r1 = feishu_notify.push_tamper_alert(self.db_path, aid, "倾角偏移 24.5°")
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["status"], "failed")
        self.assertEqual(feishu_notify.count_failed_alerts(self.db_path), 1)

        # 恢复网络后一键补发 -> 成功置为 sent，alerts.notified=1；二次补发 0 重复
        calls: list[tuple] = []

        def ok_send(kind, title, fields, **kw):
            calls.append((kind, title, fields))
            return {"code": 0}

        with patch.object(feishu, "send_card", side_effect=ok_send):
            r2 = feishu_notify.retry_failed_alerts(self.db_path)
            r3 = feishu_notify.retry_failed_alerts(self.db_path)

        self.assertEqual((r2["attempted"], r2["sent"], r2["failed"]), (1, 1, 0))
        self.assertEqual((r3["attempted"], r3["sent"], r3["failed"]), (0, 0, 0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "alert")

        with closing(sqlite3.connect(self.db_path)) as c:
            row = c.execute("SELECT feishu FROM patrol_checks WHERE alert_id=?", (aid,)).fetchone()
            al = c.execute("SELECT notified FROM alerts WHERE id=?", (aid,)).fetchone()
        self.assertEqual(row[0], "sent")
        self.assertEqual(al[0], 1)

    def test_shortage_card_and_voice_daily_report_tool(self):
        feishu_notify.save_config(
            self.db_path,
            webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-report-hook",
            enabled=True,
            notify_shortage=True,
        )
        # 造一笔取货 + 一笔销售（触发冰板栗 2A 欠库）
        p = chestnut_ops.create_draft(
            self.db_path, kind="pickup",
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 8, "unit": "袋", "bag_weight_jin": 100}],
        )
        chestnut_ops.confirm_draft(self.db_path, p["draft_id"], version=p["version"])
        s = chestnut_ops.create_draft(
            self.db_path, kind="sale", customer="老王",
            lines=[{"variety": "冰板栗", "qty": 100, "unit": "斤", "amount": 500}],
        )
        res = chestnut_ops.confirm_draft(self.db_path, s["draft_id"], version=s["version"])
        self.assertEqual(len(res["shortages"]), 1)

        sent_cards: list[tuple] = []

        def fake_send(kind, title, fields, **kw):
            sent_cards.append((kind, title, fields))
            return {"code": 0}

        with patch.object(feishu, "send_card", side_effect=fake_send):
            feishu_notify.push_shortage_alert(self.db_path, res["shortages"], draft_summary=res["draft"]["summary"])
            self.assertEqual(sent_cards[-1][0], "restock")
            self.assertIn("冰板栗", sent_cards[-1][2]["欠库明细"])

            # 通过 O5 本地 HTTP 工具 /tools/send_feishu_report 语音推送日报
            srv = pineakeeper.make_observable_lab_server(self.db_path, port=0)
            srv.auth.grant(120)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/tools/send_feishu_report",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertIn("500.00", data["answer"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

        self.assertEqual(sent_cards[-1][0], "daily_report")
        self.assertIn("¥500.00", sent_cards[-1][2]["已确认销售"])
        self.assertIn("冰板栗", sent_cards[-1][2]["2A 欠库提醒"])

    def test_web_feishu_endpoints(self):
        ctrl = pineakeeper_web.WebConsoleController(self.db_path, port=0)
        st = ctrl.start()
        try:
            base = f"http://127.0.0.1:{st['port']}"
            # 登录获取会话 Cookie
            req_login = urllib.request.Request(
                f"{base}/api/login",
                data=json.dumps({"pin": st["pin"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_login, timeout=3) as resp:
                cookie = resp.headers["Set-Cookie"].split(";", 1)[0]

            def call(method: str, path: str, body: dict | None = None) -> dict:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Cookie": cookie}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
                with urllib.request.urlopen(r, timeout=3) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # 1. 初始未配置
            g0 = call("GET", "/api/feishu")
            self.assertFalse(g0["feishu"]["configured"])

            # 2. 保存合法 Webhook 后状态为已启用
            g1 = call("POST", "/api/feishu/config", {
                "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/web-ui-test-hook-1234",
                "enabled": True,
                "notify_alert": True,
                "notify_shortage": True,
            })
            self.assertTrue(g1["feishu"]["active"])

            # 3. 发送测试卡片 & 推送经营日报
            with patch.object(feishu, "send_card", return_value={"code": 0}):
                t_res = call("POST", "/api/feishu/test", {})
                self.assertTrue(t_res["ok"])
                r_res = call("POST", "/api/feishu/daily-report", {})
                self.assertTrue(r_res["ok"])
                rt_res = call("POST", "/api/feishu/retry-alerts", {})
                self.assertTrue(rt_res["ok"])

            # 4. 保存自建应用 App ID / App Secret 后脱敏且开启高清大图标志
            g2 = call("POST", "/api/feishu/config", {
                "app_id": "cli_a1234567890abcdef",
                "app_secret": "super-secret-app-token",
            })
            self.assertTrue(g2["feishu"]["has_image_upload"])
            self.assertNotIn("super-secret-app-token", json.dumps(g2))
            self.assertNotIn("a1234567890ab", g2["feishu"]["masked_app_id"])

            # 5. 保存一条高清告警图，网页 /api/logs 返回 image_url，/api/evidence/<fname> 返回 JPEG 且拦截穿越
            rec = imu_guard.record_tamper_event(self.db_path, "倾角偏移 31.2°")
            fake_jpg = b"\xff\xd8\xff\xe0" + b"JFIF-HD-TEST" * 16 + b"\xff\xd9"
            ev_path = feishu_notify.save_alert_evidence(self.db_path, rec["alert_id"], fake_jpg, kind="tamper")
            self.assertEqual(stat.S_IMODE(ev_path.stat().st_mode), 0o600)

            logs = call("GET", "/api/logs")
            matched = [p for p in logs["patrol_checks"] if p["alert_id"] == rec["alert_id"]]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["image_url"], f"/api/evidence/{ev_path.name}")

            req_img = urllib.request.Request(f"{base}{matched[0]['image_url']}", headers={"Cookie": cookie})
            with urllib.request.urlopen(req_img, timeout=3) as resp:
                self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                self.assertEqual(resp.read(), fake_jpg)

            req_bad = urllib.request.Request(f"{base}/api/evidence/../feishu.json", headers={"Cookie": cookie})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=3)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            ctrl.stop()

    def test_alert_hd_evidence_upload_and_graceful_fallback(self):
        fake_jpg = b"\xff\xd8\xff\xe0" + b"HD1080P-FRAME" * 20 + b"\xff\xd9"

        # 1. 未配 App ID 时：不阻塞红卡发送，文字注明本机已高清存档
        feishu_notify.save_config(
            self.db_path,
            webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-photo-hook",
            enabled=True,
            notify_alert=True,
        )
        rec1 = imu_guard.record_tamper_event(self.db_path, "倾角偏移 26.0°")
        ev1 = feishu_notify.save_alert_evidence(self.db_path, rec1["alert_id"], fake_jpg, kind="tamper")
        posted_payloads: list[dict] = []

        def fake_urlopen(req, timeout=15):
            url = req.full_url
            if "tenant_access_token" in url:
                return _FakeResp({"code": 0, "tenant_access_token": "t-fake-token", "expire": 7200})
            if "/im/v1/images" in url:
                self.assertIn(b'name="image_type"', req.data)
                self.assertIn(b"HD1080P-FRAME", req.data)
                return _FakeResp({"code": 0, "data": {"image_key": "img_mock_1"}})
            posted_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"code": 0})

        with patch.object(feishu.urllib.request, "urlopen", side_effect=fake_urlopen):
            r1 = feishu_notify.push_tamper_alert(self.db_path, rec1["alert_id"], "倾角偏移 26.0°", image_path=ev1)
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["image_sent"])
        self.assertEqual(r1["image_state"], "no_app_credentials")
        self.assertEqual(len(posted_payloads[-1]["card"]["elements"]), 1)

        # 2. 配置 App ID + App Secret 后：先传图拿 img_key，再直接嵌进红色交互卡片
        feishu_notify.save_config(
            self.db_path,
            app_id="cli_test_app_id",
            app_secret="cli_test_app_secret",
        )
        rec2 = imu_guard.record_tamper_event(self.db_path, "剧烈晃动 92°/s")
        ev2 = feishu_notify.save_alert_evidence(self.db_path, rec2["alert_id"], fake_jpg, kind="intrusion")
        with patch.object(feishu.urllib.request, "urlopen", side_effect=fake_urlopen):
            r2 = feishu_notify.push_patrol_alert(self.db_path, rec2["alert_id"], "首帧入口有人，复拍入口有人", image_path=ev2)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["image_sent"])
        elems = posted_payloads[-1]["card"]["elements"]
        self.assertEqual(len(elems), 2)
        self.assertEqual(elems[1]["tag"], "img")
        self.assertEqual(elems[1]["img_key"], "img_mock_1")
        self.assertEqual(elems[1]["mode"], "fit_horizontal")

        # 3. 传图接口异常时：优雅降级为纯文字红卡，绝不丢告警
        rec3 = imu_guard.record_tamper_event(self.db_path, "倾角偏移 35.0°")
        ev3 = feishu_notify.save_alert_evidence(self.db_path, rec3["alert_id"], fake_jpg, kind="tamper")
        with patch.object(feishu, "upload_image", side_effect=RuntimeError("permission denied")):
            with patch.object(feishu.urllib.request, "urlopen", side_effect=fake_urlopen):
                r3 = feishu_notify.push_tamper_alert(self.db_path, rec3["alert_id"], "倾角偏移 35.0°", image_path=ev3)
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["image_sent"])
        self.assertTrue(r3["image_state"].startswith("upload_failed:"))


if __name__ == "__main__":
    unittest.main()
