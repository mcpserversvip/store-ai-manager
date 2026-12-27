"""松果掌柜（PineaKeeper）离线回归测试：状态机、声光触控反馈、业务联动、busy 互斥与扩展开关。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from board import pineakeeper, pineakeeper_ui
from src import receipt_flow

SHANGHAI = timezone(timedelta(hours=8))


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


def _btn_center(state: pineakeeper_ui.PineaKeeperState, btn_id: str) -> tuple[int, int]:
    for b in state.current_buttons():
        if b.id == btn_id:
            return b.rect.x + b.rect.w // 2, b.rect.y + b.rect.h // 2
    raise AssertionError(f"未找到按钮：{btn_id}（当前页 {state.page}）")


class PineaKeeperTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = pineakeeper.ensure_persistent_db(self.root / "store.db")
        self.clock = FakeClock()
        self.played: list[str] = []
        self.voice_active = False

        def fake_player(wav_path: Path) -> int:
            self.played.append(wav_path.stem)
            return 0

        self.audio = pineakeeper_ui.TactileAudio(
            self.root / "tones",
            is_voice_active=lambda: self.voice_active,
            player=fake_player,
        )
        self.fixed_now = datetime(2026, 12, 23, 5, 15, 0, tzinfo=SHANGHAI)
        self.state = pineakeeper_ui.PineaKeeperState(
            self.db_path,
            enable_stock=False,
            audio=self.audio,
            clock=self.clock,
            now_fn=lambda: self.fixed_now,
            debounce_sec=0.25,
        )

    def tearDown(self):
        self.audio.close()
        self.td.cleanup()

    def _wait_audio(self, expected_count: int) -> None:
        for _ in range(50):
            if len(self.played) >= expected_count:
                return
            time.sleep(0.02)

    def test_tactile_audio_and_visual_feedback(self):
        # 1. 预生成 4 种触控提示音 WAV 文件且内容非空
        for tone in ("tap", "confirm", "shutter", "error"):
            wav = self.audio.files[tone]
            self.assertTrue(wav.is_file() and wav.stat().st_size > 1000)

        # 2. 语音未占声卡时，点按按钮同时触发视觉高亮、触点涟漪与本地音频提示
        x, y = _btn_center(self.state, "go_attendance")
        res = self.state.tap(x, y)
        self.assertEqual(res["event"], "nav")
        self.assertEqual(self.state.page, "attendance")
        self.assertEqual(self.state.pressed_btn_id, "go_attendance")
        self.assertGreater(self.state.pressed_until, self.clock())
        self.assertEqual(len(self.state.ripples), 1)
        self.assertTrue(self.state.ripples[0].hit)
        self._wait_audio(1)
        self.assertEqual(self.played[-1], "tone_tap")

        # 3. 点到空白区域：产生灰色未命中涟漪但不误触发业务动作
        self.clock.advance(0.5)
        miss = self.state.tap(5, 5)
        self.assertEqual(miss["event"], "miss")
        self.assertFalse(self.state.ripples[-1].hit)

        # 4. O5 语音在线占声卡时：跳过 aplay 绝不抢占声卡，仍完整保留视觉高亮与涟漪
        self.voice_active = True
        self.clock.advance(0.5)
        bx, by = _btn_center(self.state, "go_home")
        nav = self.state.tap(bx, by)
        self.assertEqual(nav["event"], "nav")
        self.assertEqual(self.state.page, "home")
        self.assertEqual(self.state.pressed_btn_id, "go_home")
        self.assertEqual(self.audio.history[-1]["status"], "skipped_voice_active")

    def test_touch_edge_and_debounce(self):
        x, y = _btn_center(self.state, "toggle_voice")
        r1 = self.state.handle_touch_event(x, y, True)
        self.assertEqual(r1["event"], "toggle_voice")
        # 持续按住不重复触发
        r2 = self.state.handle_touch_event(x, y, True)
        self.assertEqual(r2["event"], "hold")
        # 抬起后 0.1s 内连点被防抖拦截
        self.state.handle_touch_event(x, y, False)
        self.clock.advance(0.1)
        r3 = self.state.handle_touch_event(x, y, True)
        self.assertEqual(r3["event"], "debounced")

    def test_live_attendance_punch_and_counterexamples(self):
        x, y = _btn_center(self.state, "go_attendance")
        self.state.tap(x, y)
        self.clock.advance(0.5)

        # 反例1：无人入画（0 人）点确认签到应被拦截并播 error 音
        self.state.attendance_person_count = 0
        px, py = _btn_center(self.state, "att_punch_in")
        r_abs = self.state.tap(px, py)
        self.assertFalse(r_abs["result"]["recorded"])
        self.assertEqual(r_abs["result"]["reason"], "absent")
        self._wait_audio(2)
        self.assertEqual(self.played[-1], "tone_error")

        # 正例：单人入画（1 人）在 05:15 签到成功，在岗人数 0 → 1，播 confirm 音
        self.clock.advance(0.5)
        self.state.attendance_person_count = 1
        r_ok = self.state.tap(px, py)
        self.assertTrue(r_ok["result"]["recorded"])
        self.assertEqual(self.state.metrics["clocked_in"], 1)
        self._wait_audio(3)
        self.assertEqual(self.played[-1], "tone_confirm")

        # 反例2：重复签到被幂等拦截不增行
        self.clock.advance(0.5)
        r_dup = self.state.tap(px, py)
        self.assertFalse(r_dup["result"]["recorded"])
        self.assertTrue(r_dup["result"]["duplicate"])
        self.assertEqual(self.state.metrics["clocked_in"], 1)

    def test_receipt_confirm_and_math_mismatch_cancel(self):
        # 写入 A01（正确 240 元）与 A03（错单 2x80!=180）草稿
        day = self.fixed_now.date().isoformat()
        receipt_flow.stage(
            [{"item": "商品A", "qty": 3, "unit": "箱", "price": 80, "amount": 240}],
            db_path=self.db_path, direction="sale", doc_no="A01", date=day, score=0.85,
        )
        receipt_flow.stage(
            [{"item": "商品A", "qty": 2, "unit": "箱", "price": 80, "amount": 180}],
            db_path=self.db_path, direction="sale", doc_no="A03", date=day, score=0.90,
        )
        self.state.refresh_metrics()
        self.assertEqual(self.state.metrics["pending_receipts"], 2)
        self.assertEqual(self.state.metrics["confirmed_sales_yuan"], 0.0)

        # 进入拍单核账页，触屏确认 A01 → 销售额 0 → 240
        gx, gy = _btn_center(self.state, "go_receipt")
        self.state.tap(gx, gy)
        self.clock.advance(0.5)
        cx, cy = _btn_center(self.state, "rcp_confirm")
        r1 = self.state.tap(cx, cy)
        self.assertEqual(r1["event"], "receipt_confirmed")
        self.assertAlmostEqual(self.state.metrics["confirmed_sales_yuan"], 240.0)
        self.assertEqual(self.state.metrics["pending_receipts"], 1)

        # 下一笔为错单 A03，触屏点确认被算术拦截、播 error 音，销售仍为 240
        self.clock.advance(0.5)
        r2 = self.state.tap(cx, cy)
        self.assertEqual(r2["event"], "receipt_confirm_rejected")
        self.assertAlmostEqual(self.state.metrics["confirmed_sales_yuan"], 240.0)

        # 触屏点取消草稿 → 待核归零、销售仍 240
        self.clock.advance(0.5)
        kx, ky = _btn_center(self.state, "rcp_cancel")
        r3 = self.state.tap(kx, ky)
        self.assertEqual(r3["event"], "receipt_cancelled")
        self.assertEqual(self.state.metrics["pending_receipts"], 0)
        self.assertAlmostEqual(self.state.metrics["confirmed_sales_yuan"], 240.0)

    def test_receipt_retake_reopens_live_preview_before_capturing(self):
        # 已有待核草稿停留在核对卡时，点【重新拍单】应先切回实时取景框，再点一次才触发真实拍照
        from src import chestnut_ops

        chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 300}],
        )
        captured = []
        self.state.callbacks["capture_receipt"] = lambda: captured.append("shot")

        rx, ry = _btn_center(self.state, "go_receipt")
        self.state.tap(rx, ry)
        self.assertFalse(self.state.receipt_preview_mode)

        # 第一次点 rcp_capture → 进入取景框，绝不盲拍
        self.clock.advance(0.5)
        cx, cy = _btn_center(self.state, "rcp_capture")
        ev1 = self.state.tap(cx, cy)
        self.assertEqual(ev1["event"], "receipt_enter_preview")
        self.assertTrue(self.state.receipt_preview_mode)
        self.assertEqual(captured, [])

        # 第二次点 rcp_capture（已在取景框内）→ 触发拍照识别
        self.clock.advance(0.5)
        ev2 = self.state.tap(cx, cy)
        self.assertEqual(ev2["event"], "receipt_capture_started")
        self.assertEqual(captured, ["shot"])

    def _type_pin(self, digits="752964"):
        for key in digits:
            self.clock.advance(0.5)
            res = self.state.tap(*_btn_center(self.state, "pin_" + key))
        return res

    def test_patrol_handoff_and_stock_feature_gate(self):
        events: list[str] = []
        self.state.callbacks["on_enter_patrol"] = lambda: events.append("stop_voice")
        self.state.callbacks["on_leave_patrol"] = lambda: events.append("start_voice")

        # 主页固定具备门店板栗库存入口，但未开 --enable-stock 时库存页不暴露视觉箱数盘点按钮
        home_ids = {b.id for b in self.state.current_buttons()}
        self.assertIn("go_stock", home_ids)
        sx, sy = _btn_center(self.state, "go_stock")
        self.state.tap(sx, sy)
        self.assertEqual(self.state.page, "stock")
        self.assertNotIn("stk_count", {b.id for b in self.state.current_buttons()})
        # 可进入预置板栗品种词典页
        self.clock.advance(0.5)
        cx, cy = _btn_center(self.state, "go_catalog")
        self.state.tap(cx, cy)
        self.assertEqual(self.state.page, "catalog")
        self.clock.advance(0.5)
        hx0, hy0 = _btn_center(self.state, "go_home")
        self.state.tap(hx0, hy0)

        # 进入闭店值守自动停止语音，返回主页恢复语音
        self.clock.advance(0.5)
        px, py = _btn_center(self.state, "go_patrol")
        self.assertEqual(self.state.tap(px, py)["event"], "pin_setup")
        self._type_pin()
        self.assertEqual(self._type_pin()["event"], "pin_created")
        self.state.tap(px, py)
        self.assertEqual(events, ["stop_voice"])
        self.clock.advance(0.5)
        hx, hy = _btn_center(self.state, "go_home")
        self.state.tap(hx, hy)
        self.assertEqual(self._type_pin("123456")["event"], "pin_denied")
        self.assertEqual(events, ["stop_voice"])
        self._type_pin()
        self.assertEqual(events, ["stop_voice", "start_voice"])

        # 开启 --enable-stock 后在库存页显示视觉箱数盘点入口
        stock_state = pineakeeper_ui.PineaKeeperState(self.db_path, enable_stock=True)
        stock_state.page = "stock"
        self.assertIn("stk_count", {b.id for b in stock_state.current_buttons()})

    def test_observable_http_tool_server_updates_ui_live(self):
        received: list[tuple[str, dict]] = []

        def on_call(route: str, payload: dict):
            received.append((route, payload))
            if route == "/tools/request_capture":
                self.state.on_voice_event(route, payload.get("answer", ""), auto_page="receipt")
            else:
                self.state.on_voice_event(route, payload.get("answer", ""))

        srv = pineakeeper.make_observable_lab_server(self.db_path, port=0, on_tool_call=on_call)
        srv.auth.grant(120)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 模拟 O5 调用 /tools/pending
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/tools/pending",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertIn("待确认", self.state.voice_ticker)

            # 模拟 O5 调用 /tools/request_capture(receipt) → 自动切入拍单页
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/tools/request_capture",
                data=json.dumps({"kind": "receipt"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=3) as resp:
                data2 = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data2["ok"])
            self.assertEqual(self.state.page, "receipt")

            # 模拟 O5 两阶段语音：冻库取货 800 斤迁西大标 → 语音确认 → 卖老王 300 斤 900 元 → 语音确认 → 查库存 500 斤
            def post(path: str, body: dict) -> dict:
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(r, timeout=3) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            p1 = post("/tools/draft_warehouse_pickup", {"variety": "迁西板栗", "grade": "大标", "qty": 800, "unit": "斤"})
            self.assertTrue(p1["ok"])
            c1 = post("/tools/confirm_draft", {"draft_id": p1["draft_id"], "version": p1["version"]})
            self.assertTrue(c1["ok"])

            # 报袋缺每袋斤数 → 返回追问
            clar = post("/tools/draft_sale_order", {"customer": "老王", "variety": "迁西大标", "qty": 6, "unit": "袋", "amount": 900})
            self.assertFalse(clar["ok"])
            self.assertTrue(clar["needs_clarification"])

            s1 = post("/tools/draft_sale_order", {"customer": "老王", "variety": "迁西大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 900})
            self.assertTrue(s1["ok"])
            c2 = post("/tools/confirm_draft", {"draft_id": s1["draft_id"], "version": s1["version"]})
            self.assertTrue(c2["ok"])
            self.assertEqual(c2["shortages"], [])

            stk = post("/tools/query_store_stock", {"variety": "迁西大标"})
            self.assertTrue(stk["ok"])
            self.assertAlmostEqual(stk["items"][0]["balance"], 500.0)
            self.assertAlmostEqual(stk["items"][0]["today_sales_yuan"], 900.0)

            # 模拟 O5 实时语音查考勤打卡（含正式签到 + 防代签拦截，支持指定日期/yesterday）
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO attendance(date, staff_id, staff_name, direction, clock_time, status, confidence) "
                    "VALUES('2026-12-25', 'S001', '员工一', 'in', '05:15:00', 'normal', 0.91)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS attendance_attempts("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, clock_time TEXT, "
                    "staff_id TEXT, direction TEXT, status TEXT, reason TEXT, confidence REAL)"
                )
                conn.execute(
                    "INSERT INTO attendance_attempts(date, clock_time, staff_id, direction, status, reason, confidence) "
                    "VALUES('2026-12-25', '05:16:00', 'S001', 'in', 'abnormal', 'face_unregistered', 0.52)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS patrol_checks("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, night TEXT, status TEXT, "
                    "detail TEXT, alert_id INTEGER, feishu TEXT, voice TEXT, played_at TEXT, image_file TEXT)"
                )
                conn.execute(
                    "INSERT INTO alerts(ts, type, level, detail, notified) "
                    "VALUES('2026-12-25T23:28:20+08:00', 'camera_moved', 'high', '设备姿态偏移 32.4°', 1)"
                )
                conn.execute(
                    "INSERT INTO patrol_checks(ts, night, status, detail, alert_id, feishu, image_file) "
                    "VALUES('2026-12-25T23:28:20+08:00', '2026-12-25', 'alert', '[六轴防搬动] 设备姿态偏移 32.4°', 1, 'sent', 'alert_1.jpg')"
                )
                conn.commit()

            att = post("/tools/query_attendance", {"date": "2026-12-25"})
            self.assertTrue(att["ok"])
            self.assertEqual(att["clocked_in_count"], 1)
            self.assertEqual(att["rejected_count"], 1)
            self.assertIn("员工一", att["answer"])
            self.assertIn("未录入人脸", att["answer"])
            self.assertIn("考勤", self.state.voice_ticker)

            pat = post("/tools/query_patrol_status", {"date": "2026-12-25"})
            self.assertTrue(pat["ok"])
            self.assertEqual(pat["alert_count"], 1)
            self.assertEqual(pat["tamper_count"], 1)
            self.assertEqual(pat["feishu_sent_count"], 1)
            self.assertEqual(pat["photo_count"], 1)
            self.assertIn("六轴防搬动1次", pat["answer"])
            self.assertIn("23:28", pat["answer"])
            self.assertIn("飞书已推送1次", pat["answer"])
            self.assertIn("值守", self.state.voice_ticker)

            # 无记录日期也返回优雅中文答复
            att_empty = post("/tools/query_attendance", {"date": "2026-12-20"})
            self.assertTrue(att_empty["ok"])
            self.assertIn("暂无", att_empty["answer"])
            pat_empty = post("/tools/query_patrol_status", {"date": "2026-12-20"})
            self.assertTrue(pat_empty["ok"])
            self.assertIn("暂无", pat_empty["answer"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_own_busy_lock_respects_foreign_owner(self):
        busy = self.root / "busy"
        busy.write_text("999999", encoding="utf-8")
        with self.assertRaises(pineakeeper.BusyConflictError):
            pineakeeper.acquire_app_busy(busy, pid=12345)
        # 绝不误删外部 busy
        self.assertEqual(busy.read_text(encoding="utf-8"), "999999")

        # 空闲时写入自身 PID 并成对释放
        busy.unlink()
        pineakeeper.acquire_app_busy(busy, pid=12345)
        self.assertEqual(busy.read_text(encoding="utf-8"), "12345")
        self.assertFalse(pineakeeper.release_app_busy(busy, pid=54321))
        self.assertTrue(pineakeeper.release_app_busy(busy, pid=12345))
        self.assertFalse(busy.exists())

    def test_parse_args_ignores_launcher_empty_arg(self):
        # MaixCAM2 桌面 launcher 启动时会向 main.py 传入空字符串参数 ""
        ns = pineakeeper.parse_args(["", "   "])
        self.assertEqual(ns.port, 8001)
        self.assertFalse(ns.enable_stock)

    def test_modern_renderer_all_pages_rgb888(self):
        from board import pineakeeper_render

        from board import pineakeeper_render

        renderer = pineakeeper_render.ModernRenderer()
        self.state.voice_state = "online"
        self.state.set_toast("测试灵动胶囊通知", pineakeeper_ui.C_GREEN, duration=5.0)
        for page in ("home", "attendance", "receipt", "stock", "catalog", "patrol"):
            self.state.page = page
            im = renderer.render(self.state)
            self.assertEqual(im.size, (640, 480))
            self.assertEqual(im.mode, "RGB")
            self.assertEqual(len(im.tobytes()), 640 * 480 * 3)

        # 验证拍单核对卡带 Jev 质检分时渲染无异常
        from src import chestnut_ops
        chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            source="camera_handwritten",
            customer="老王",
            ocr_score=0.88,
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 300}],
        )
        self.state._reload_pending_receipts()
        self.state.page = "receipt"
        self.state.receipt_preview_mode = False
        im_jev = renderer.render(self.state)
        self.assertEqual(im_jev.size, (640, 480))

    def test_headless_o5_config_enables_plan_b_echo_gate_and_feishu_tool(self):
        fake_vendor = self.root / "vendor"
        fake_vendor.mkdir()
        (fake_vendor / "config.example.json").write_text(
            json.dumps({
                "foreground": {"mode": "video", "voice": "builtin:zh-female-calm.wav"},
                "foregroundMemory": {"enabled": True, "prewarm": True},
                "background": {"enabled": True},
                "video": {"enabled": True},
                "audio": {
                    "outputVolume": 64,
                    "nearAgc": True,
                    "micGateWhilePlaying": False,
                    "micDuckWhilePlaying": 1.0,
                    "residualEchoGuard": True,
                    "gateTailMs": 200,
                },
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8001, vendor_dir=fake_vendor)
        self.assertEqual(cfg["foreground"]["voice"], "builtin:ref_minicpm_signature_fix.wav")
        self.assertIn("不要重复调用工具", cfg["foreground"]["taskPrompt"])
        self.assertTrue(cfg["audio"]["echoCancel"])
        self.assertEqual(cfg["audio"]["outputVolume"], 32)
        self.assertEqual(cfg["audio"]["inputVolume"], 85)
        self.assertFalse(cfg["audio"]["nearAgc"])
        self.assertTrue(cfg["audio"]["micGateWhilePlaying"])
        self.assertEqual(cfg["audio"]["micDuckWhilePlaying"], 0.0)
        self.assertFalse(cfg["audio"]["residualEchoGuard"])
        self.assertEqual(cfg["audio"]["gateTailMs"], 800)
        tool_names = {t["name"] for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("send_feishu_report", tool_names)
        self.assertIn("draft_sale_order", tool_names)
        self.assertIn("query_store_stock", tool_names)
        self.assertIn("query_attendance", tool_names)
        self.assertIn("query_patrol_status", tool_names)
        self.assertIn("sleep_voice", tool_names)
        self.assertNotIn("query_inventory", tool_names)
        self.assertIn("严禁", cfg["foreground"]["taskPrompt"])
        self.assertIn("query_patrol_status", cfg["foreground"]["taskPrompt"])

    def test_headless_voice_controller_manages_mic_analog_gain(self):
        fake_vendor = self.root / "vendor_bin"
        fake_vendor.mkdir()
        fake_bin = fake_vendor / "o5-harness-rs"
        fake_bin.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        cfg_file = self.root / "o5.json"
        cfg_file.write_text("{}", encoding="utf-8")
        log_file = self.root / "o5.log"
        gains: list[int] = []
        ctrl = pineakeeper.HeadlessVoiceController(
            cfg_file,
            log_file,
            vendor_dir=fake_vendor,
            gain_setter=lambda g: gains.append(int(g)) or True,
        )
        try:
            self.assertEqual(ctrl.start(), "starting")
            self.assertEqual(gains, [pineakeeper.O5_MIC_ANA_GAIN_ACTIVE])
        finally:
            self.assertEqual(ctrl.stop(), "paused")
        self.assertEqual(gains, [pineakeeper.O5_MIC_ANA_GAIN_ACTIVE, pineakeeper.O5_MIC_ANA_GAIN_DEFAULT])
        # 重复 stop 不重复下发
        ctrl.stop()
        self.assertEqual(gains, [pineakeeper.O5_MIC_ANA_GAIN_ACTIVE, pineakeeper.O5_MIC_ANA_GAIN_DEFAULT])

        # set_mic_analog_gain 命令构造校验
        calls: list[list[str]] = []

        class _FakeRes:
            returncode = 0

        ok = pineakeeper.set_mic_analog_gain(36, card=0, runner=lambda cmd, **kw: calls.append(cmd) or _FakeRes())
        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [
                ["amixer", "-c", "0", "cset", "name=RX LEFT ANA GAIN", "36"],
                ["amixer", "-c", "0", "cset", "name=RX RIGHT ANA GAIN", "36"],
            ],
        )

    def test_voice_ticker_single_marquee_and_full_modal(self):
        from board import pineakeeper_render

        # 1. 验证单次平滑滚动曲线：开头停顿 -> 匀速滚动 -> 末尾停顿 -> 回到开头静止（不无限循环）
        off0, sc0 = pineakeeper_render.compute_single_marquee_offset(900, 492, 0.3)
        self.assertEqual(off0, 0.0)
        self.assertTrue(sc0)
        off1, sc1 = pineakeeper_render.compute_single_marquee_offset(900, 492, 2.7)
        self.assertGreater(off1, 100.0)
        self.assertTrue(sc1)
        off_tail, sc_tail = pineakeeper_render.compute_single_marquee_offset(900, 492, 7.2)
        self.assertAlmostEqual(off_tail, 900 - 492 + 14.0)
        self.assertTrue(sc_tail)
        off_done, sc_done = pineakeeper_render.compute_single_marquee_offset(900, 492, 12.0)
        self.assertEqual(off_done, 0.0)
        self.assertFalse(sc_done)

        # 2. 长句语音触发字幕更新 + 单次滚动渲染 + 点击主页语音条弹出完整内容弹窗
        long_tool = "门店当前现货：迁西板栗(大标)剩500斤，冰板栗账面缺100斤(待补录取货)，勾七板栗(小标)账面缺150斤(待补录取货)。"
        long_speech = "目前迁西板栗大标红袋还剩五百斤，冰板栗缺一百斤，勾七板栗小标黄袋缺一百五十斤，都需要尽快去冻库补货。"
        self.state.on_voice_event("/tools/query_store_stock", long_tool)
        self.state.on_voice_speech(long_speech)
        from board import pineakeeper_render

        renderer = pineakeeper_render.ModernRenderer()

        # 滚动中帧渲染
        self.clock.advance(2.5)
        im_scroll = renderer.render(self.state)
        self.assertEqual(im_scroll.size, (640, 480))

        # 点击语音条打开弹窗
        vx, vy = _btn_center(self.state, "open_voice_modal")
        open_res = self.state.tap(vx, vy)
        self.assertEqual(open_res["event"], "voice_modal_opened")
        self.assertTrue(self.state.voice_modal_open)
        im_modal = renderer.render(self.state)
        self.assertEqual(im_modal.size, (640, 480))

        # 弹窗打开时点底部原「实时打卡」位置（弹窗内非关闭区）不会误跳打卡页
        self.clock.advance(0.5)
        self.state.tap(120, 300)
        self.assertEqual(self.state.page, "home")
        self.assertTrue(self.state.voice_modal_open)

        # 点底部「关闭弹窗」按钮关闭弹窗
        self.clock.advance(0.5)
        close_res = self.state.tap(320, 372)
        self.assertEqual(close_res["event"], "voice_modal_closed")
        self.assertFalse(self.state.voice_modal_open)

        # 再次打开后点外部暗色遮罩空白处也可关闭
        self.clock.advance(0.5)
        vx2, vy2 = _btn_center(self.state, "open_voice_modal")
        self.assertEqual(self.state.tap(vx2, vy2)["event"], "voice_modal_opened")
        self.clock.advance(0.5)
        bg_close = self.state.tap(10, 460)
        self.assertEqual(bg_close["event"], "voice_modal_closed")
        self.assertFalse(self.state.voice_modal_open)

        # 3. 验证 HeadlessVoiceController 增量监听日志 [口播回合] 触发 on_speech_text
        fake_vendor = self.root / "vendor_speech"
        fake_vendor.mkdir()
        fake_bin = fake_vendor / "o5-harness-rs"
        fake_bin.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        cfg_file = self.root / "o5_sp.json"
        cfg_file.write_text("{}", encoding="utf-8")
        log_file = self.root / "o5_sp.log"
        spoken_seen: list[str] = []
        ctrl = pineakeeper.HeadlessVoiceController(
            cfg_file,
            log_file,
            vendor_dir=fake_vendor,
            on_speech_text=spoken_seen.append,
            gain_setter=lambda g: True,
        )
        try:
            ctrl.start()
            log_file.write_text(
                "10:56:01 INFO o5.session: session.created: id=abc\n"
                "10:56:03 INFO o5.main: [口播回合] 今天已确认销售额二百四十元，门店值守触发一次防搬动告警。\n",
                encoding="utf-8",
            )
            for _ in range(25):
                if spoken_seen:
                    break
                time.sleep(0.05)
        finally:
            ctrl.stop()
        self.assertEqual(spoken_seen, ["今天已确认销售额二百四十元，门店值守触发一次防搬动告警。"])

    def test_top_bar_touch_edges_hit_zero_deadzone(self):
        # 方案 A：顶栏按钮热区向上贴死 y=0、向下延至 y=68、最右贴死 x=640，零盲区
        self.assertEqual(self.state.hit_test(300, 0).id, "go_web")
        self.assertEqual(self.state.hit_test(300, 65).id, "go_web")
        self.assertEqual(self.state.hit_test(430, 0).id, "toggle_voice")
        self.assertEqual(self.state.hit_test(639, 0).id, "exit_app")
        self.assertEqual(self.state.hit_test(580, 65).id, "exit_app")
        # 左上角 LOGO 区域仍为 miss 不误触
        self.assertIsNone(self.state.hit_test(5, 5))

        # 子页顶栏按钮同样贴顶零盲区，且不与右侧 y=72 起的内容按钮冲突
        for page, left_id in (("attendance", "att_face_action"), ("receipt", "rcp_light"), ("patrol", "pat_clone_voice")):
            self.state.page = page
            self.assertEqual(self.state.hit_test(310, 0).id, left_id)
            self.assertEqual(self.state.hit_test(430, 2).id, "toggle_voice")
            self.assertEqual(self.state.hit_test(639, 0).id, "go_home")
        self.state.page = "attendance"
        self.assertEqual(self.state.hit_test(500, 74).id, "att_next_staff")

    def test_confirm_or_cancel_last_draft_returns_home_without_opening_camera(self):
        from src import chestnut_ops

        left_events: list[str] = []
        self.state.callbacks["on_leave_receipt"] = lambda: left_events.append("leave_receipt")

        # 1. 建两笔草稿并跳到核对卡页
        d1 = chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            source="voice",
            customer="老王",
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 300}],
            now_fn=lambda: self.fixed_now,
        )
        d2 = chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            source="voice",
            customer="老李",
            lines=[{"variety": "迁西板栗", "grade": "中标", "qty": 1, "unit": "袋", "bag_weight_jin": 50, "amount": 140}],
            now_fn=lambda: self.fixed_now,
        )
        self.state.receipt_preview_mode = False
        self.state.on_voice_event("/tools/draft_sale_order", "已生成草稿", auto_page="receipt")
        self.assertEqual(self.state.page, "receipt")

        # 2. 触屏确认第 1 笔后仍剩 1 笔待核 → 留在核对页继续展示第 2 笔
        cx, cy = _btn_center(self.state, "rcp_confirm")
        r1 = self.state.tap(cx, cy)
        self.assertEqual(r1["event"], "stall_draft_confirmed")
        self.assertEqual(self.state.page, "receipt")
        self.assertEqual(left_events, [])

        # 3. 语音确认最后 1 笔 → 自动返回主页，绝不留在拍单页误开摄像头
        rem = self.state.current_stall_draft()
        self.assertIsNotNone(rem)
        chestnut_ops.confirm_draft(self.db_path, rem["draft_id"], version=rem["version"], confirmed_by="voice_2step", now_fn=lambda: self.fixed_now)
        self.state.on_voice_event("/tools/confirm_draft", "已入账")
        self.assertTrue(self.state.return_home_if_receipt_empty())
        self.assertEqual(self.state.page, "home")
        self.assertEqual(left_events, ["leave_receipt"])
        self.assertNotEqual(d1["draft_id"], d2["draft_id"])

        # 4. 仅 1 笔草稿被触屏取消 → 同样自动返回主页
        chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            source="voice",
            customer="老张",
            lines=[{"variety": "迁西板栗", "grade": "小标", "qty": 1, "unit": "袋", "bag_weight_jin": 50, "amount": 120}],
            now_fn=lambda: self.fixed_now,
        )
        self.state.on_voice_event("/tools/draft_sale_order", "已生成草稿", auto_page="receipt")
        self.assertEqual(self.state.page, "receipt")
        self.clock.advance(0.5)
        kx, ky = _btn_center(self.state, "rcp_cancel")
        r_can = self.state.tap(kx, ky)
        self.assertEqual(r_can["event"], "stall_draft_cancelled")
        self.assertEqual(self.state.page, "home")
        self.assertEqual(len(left_events), 2)

        # 5. 无草稿时用户手动点【拍单/核账】仍正常留在拍单页取景
        self.clock.advance(0.5)
        gx, gy = _btn_center(self.state, "go_receipt")
        self.state.tap(gx, gy)
        self.assertEqual(self.state.page, "receipt")
        self.assertEqual(d1["draft_id"] > 0, True)

    def test_readonly_screen_mirror_server(self):
        import urllib.error
        from board import pineakeeper_render

        buf = pineakeeper.ScreenMirrorBuffer()
        stop_ev = threading.Event()
        srv = pineakeeper.make_mirror_server(buf, host="127.0.0.1", port=0, stop_event=stop_ev)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 尚无渲染帧时 /mirror/frame.jpg 返回 503
            with self.assertRaises(urllib.error.HTTPError) as ctx503:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/mirror/frame.jpg", timeout=3)
            self.assertEqual(ctx503.exception.code, 503)

            # 写入一帧后可正常拉取 HTML 与 JPEG（SOI 魔数 0xFFD8）
            im = pineakeeper_render.ModernRenderer().render(self.state)
            buf.update(im)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/mirror", timeout=3) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("松果掌柜", html)
            self.assertIn("/mirror/stream.mjpg", html)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/mirror/frame.jpg", timeout=3) as resp:
                jpg = resp.read()
            self.assertTrue(jpg.startswith(b"\xff\xd8"))
            self.assertGreater(len(jpg), 3000)

            # 严格只读：POST 一律 405
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/tools/confirm_draft",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx405:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx405.exception.code, 405)
        finally:
            stop_ev.set()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_voice_control_tools_web_patrol_and_face_attendance(self):
        # 1. 验证 O5 配置已暴露网页开关、闭店值守（含刷脸解除）、人脸打卡开启与确认 4 个语音工具
        self.state.patrol_pin.setup("752964")
        fake_vendor = self.root / "vendor_ctrl"
        fake_vendor.mkdir()
        (fake_vendor / "config.example.json").write_text(
            json.dumps({
                "foreground": {"mode": "video", "voice": "builtin:zh-female-calm.wav"},
                "foregroundMemory": {"enabled": True, "prewarm": True},
                "background": {"enabled": True},
                "video": {"enabled": True},
                "audio": {"echoCancel": True},
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8123, vendor_dir=fake_vendor)
        tool_names = {t["name"] for t in cfg["tools"]["custom"]["http"]}
        for name in (
            "set_web_service",
            "set_patrol_mode",
            "open_attendance",
            "check_attendance_face",
            "confirm_attendance",
            "finish_attendance",
            "go_home",
        ):
            self.assertIn(name, tool_names)
        prompt = cfg["foreground"]["taskPrompt"]
        self.assertIn("set_web_service", prompt)
        self.assertIn("set_patrol_mode", prompt)
        self.assertIn("open_attendance", prompt)
        self.assertIn("check_attendance_face", prompt)
        self.assertIn("confirm_attendance", prompt)
        self.assertIn("finish_attendance", prompt)
        self.assertIn("go_home", prompt)

        # 2. 通过本地 HTTP 工具服务验证网页开关、闭店值守刷脸关闭、多人语音连续人脸签到全链路
        web_running = [False]
        self.state.roster = [{"id": "S001", "name": "员工一"}, {"id": "S002", "name": "员工二"}]
        self.state.enrolled_staff_ids = {"S001", "S002"}

        def hook_web(args: dict) -> dict:
            act = str(args.get("action") or "status").lower()
            if act == "open":
                web_running[0] = True
                self.state.page = "web"
                return {"ok": True, "running": True, "pin": "123456", "answer": "网页服务已开启，口令 123456"}
            if act == "close":
                web_running[0] = False
                if self.state.page == "web":
                    self.state.page = "home"
                return {"ok": True, "running": False, "answer": "网页服务已关闭"}
            return {"ok": True, "running": web_running[0], "answer": "状态查询完成"}

        def hook_patrol(args: dict) -> dict:
            act = str(args.get("action") or "status").lower()
            if act == "open":
                self.state.page = "patrol"
                self.state.patrol_auto_running = True
                return {"ok": True, "patrol_active": True, "answer": "已开启闭店值守"}
            if act == "close":
                res = self.state.try_patrol_disarm(via="voice", record_denial=True)
                if res.get("ok"):
                    return {"ok": True, "verified": True, "patrol_active": False, "answer": res["message"]}
                return {"ok": False, "verified": False, "patrol_active": True, "reason": res["reason"], "answer": res["detail"]}
            return {"ok": True, "patrol_active": self.state.page == "patrol", "answer": "查询完成"}

        def hook_open_att(args: dict) -> dict:
            self.state.page = "attendance"
            self.state.attendance_voice_session = True
            mid = self.state.attendance_matched_staff_id
            if mid:
                sname = self.state.staff_name_by_id(mid)
                return {"ok": True, "page": "attendance", "matched_staff_id": mid, "needs_confirm": True, "answer": f"已检测到{sname}，请问是否确认签到？"}
            return {"ok": True, "page": "attendance", "matched_staff_id": None, "answer": "已打开实时签到"}

        def hook_check_att(args: dict) -> dict:
            mid = self.state.attendance_matched_staff_id
            if mid and self.state.has_staff_punched_today(mid, "in"):
                return {"ok": True, "already_punched": True, "answer": "请下一位同事正对摄像头"}
            if mid:
                sname = self.state.staff_name_by_id(mid)
                return {"ok": True, "matched_staff_id": mid, "needs_confirm": True, "answer": f"已检测到{sname}，请问是否确认签到？"}
            return {"ok": True, "matched_staff_id": None, "answer": "请下一位同事正对摄像头"}

        def hook_confirm_att(args: dict) -> dict:
            d = "out" if args.get("direction") == "out" else "in"
            out = self.state.execute_attendance_punch(direction=d, via="voice")
            if out["result"].get("recorded"):
                self.state.attendance_last_punched_id = out["staff"]["id"]
                return {"ok": True, "recorded": True, "stay_on_attendance": True, "answer": f"{out['message']}。请问还有其他人要签到吗？"}
            return {"ok": False, "recorded": False, "reason": out["result"].get("reason"), "answer": out["message"]}

        def hook_finish_att(args: dict) -> dict:
            self.state.reset_attendance_voice_session()
            self.state.page = "home"
            return {"ok": True, "page": "home", "answer": "打卡结束，已返回主页。"}

        def hook_go_home(args: dict) -> dict:
            if self.state.page == "patrol" and self.state.has_any_enrolled_faces():
                return hook_patrol({"action": "close"})
            self.state.page = "home"
            return {"ok": True, "page": "home", "answer": "已返回主页。"}

        srv = pineakeeper.make_observable_lab_server(
            self.db_path,
            port=0,
            on_tool_call=lambda r, p: self.state.on_voice_event(r, p.get("answer", "")),
            runtime_hooks={
                "set_web_service": hook_web,
                "set_patrol_mode": hook_patrol,
                "open_attendance": hook_open_att,
                "check_attendance_face": hook_check_att,
                "confirm_attendance": hook_confirm_att,
                "finish_attendance": hook_finish_att,
                "go_home": hook_go_home,
            },
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def post(path: str, body: dict) -> dict:
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(r, timeout=3) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # 语音开/关网页服务
            w_open = post("/tools/set_web_service", {"action": "open"})
            self.assertTrue(w_open["ok"] and w_open["running"])
            self.assertEqual(self.state.page, "web")
            w_close = post("/tools/set_web_service", {"action": "close"})
            self.assertTrue(w_close["ok"] and not w_close["running"])
            self.assertEqual(self.state.page, "home")

            # 语音开闭店值守 -> 陌生人语音关值守被拒 -> 员工刷脸语音关值守通过
            p_open = post("/tools/set_patrol_mode", {"action": "open"})
            self.assertTrue(p_open["ok"] and p_open["patrol_active"])
            self.assertEqual(self.state.page, "patrol")
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": None, "score": 0.3, "known": False}])
            p_deny = post("/tools/set_patrol_mode", {"action": "close"})
            self.assertFalse(p_deny["ok"])
            self.assertEqual(p_deny["reason"], "face_unregistered")
            self.assertEqual(self.state.page, "patrol")
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": "S001", "score": 0.92, "known": True}])
            p_ok = post("/tools/set_patrol_mode", {"action": "close"})
            self.assertEqual(p_ok["reason"], "pin_required")
            self.assertEqual(self._type_pin()["event"], "patrol_disarmed")
            self.assertEqual(self.state.page, "home")

            # 多人语音连续人脸签到：
            # 1) 打开实时签到即检测到 S001 询问是否签到 -> 拦截陌生人 -> S001 确认签到后留在打卡页询问是否还有人
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": "S001", "score": 0.93, "known": True}])
            a_open = post("/tools/open_attendance", {"direction": "in"})
            self.assertTrue(a_open["ok"] and a_open["needs_confirm"])
            self.assertEqual(self.state.page, "attendance")
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": None, "score": 0.31, "known": False}])
            a_deny = post("/tools/confirm_attendance", {"direction": "in"})
            self.assertFalse(a_deny["ok"])
            self.assertEqual(a_deny["reason"], "face_unregistered")
            self.assertEqual(self.state.metrics["clocked_in"], 0)
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": "S001", "score": 0.93, "known": True}])
            a_ok1 = post("/tools/confirm_attendance", {"direction": "in"})
            self.assertTrue(a_ok1["ok"] and a_ok1["recorded"] and a_ok1["stay_on_attendance"])
            self.assertEqual(self.state.metrics["clocked_in"], 1)
            self.assertEqual(self.state.page, "attendance")
            self.assertTrue(self.state.has_staff_punched_today("S001", "in"))

            # 2) 检查下一位：仍是已签的 S001 -> 提示换人；换成 S002 -> 询问确认 -> S002 签到成功(在岗 2 人)
            chk_same = post("/tools/check_attendance_face", {})
            self.assertTrue(chk_same["already_punched"])
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": "S002", "score": 0.91, "known": True}])
            chk_s2 = post("/tools/check_attendance_face", {})
            self.assertTrue(chk_s2["needs_confirm"] and chk_s2["matched_staff_id"] == "S002")
            a_ok2 = post("/tools/confirm_attendance", {"direction": "in"})
            self.assertTrue(a_ok2["ok"] and a_ok2["recorded"])
            self.assertEqual(self.state.metrics["clocked_in"], 2)

            # 3) 用户说「没有了」-> finish_attendance 自动结束打卡并返回主页
            a_fin = post("/tools/finish_attendance", {})
            self.assertTrue(a_fin["ok"])
            self.assertEqual(self.state.page, "home")

            # 语音返回主页：普通子页直接回主页；闭店值守下仍强制刷脸验证
            self.state.page = "stock"
            gh1 = post("/tools/go_home", {})
            self.assertTrue(gh1["ok"])
            self.assertEqual(self.state.page, "home")
            post("/tools/set_patrol_mode", {"action": "open"})
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": None, "score": 0.25, "known": False}])
            gh_deny = post("/tools/go_home", {})
            self.assertFalse(gh_deny["ok"])
            self.assertEqual(self.state.page, "patrol")
            self.state.update_attendance_faces([{"box": (10, 10, 90, 90), "staff_id": "S001", "score": 0.91, "known": True}])
            gh_ok = post("/tools/go_home", {})
            self.assertEqual(gh_ok["reason"], "pin_required")
            self.assertEqual(self._type_pin()["event"], "patrol_disarmed")
            self.assertEqual(self.state.page, "home")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_perf_wal_db_skip_ripple_prune_and_visual_dirty_key(self):
        import sqlite3

        # 1. WAL 模式与高频索引生效
        with sqlite3.connect(self.db_path) as c:
            jm = c.execute("PRAGMA journal_mode").fetchone()[0].lower()
            idxs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        self.assertEqual(jm, "wal")
        self.assertIn("idx_ledger_date_rev", idxs)
        self.assertIn("idx_attendance_date_dir", idxs)

        # 2. 无 DB 写入时 refresh_metrics(force=False) 跳过 SQLite 查询，写入后自动感知变化
        self.state.refresh_metrics(force=True)
        rev0 = self.state._metrics_rev
        self.state.refresh_metrics(force=False)
        self.assertEqual(self.state._metrics_rev, rev0)

        # 3. 过期水波纹自动清理，不会让静止页永远卡在高帧率
        self.state.tap(5, 5)
        self.assertTrue(self.state.prune_expired_ripples(self.clock()))
        self.clock.advance(1.0)
        self.assertFalse(self.state.prune_expired_ripples(self.clock()))

        # 4. 静止页 visual_state_key 保持稳定，任一可见态变化立即触发脏标记
        k1 = self.state.visual_state_key(self.clock())
        k2 = self.state.visual_state_key(self.clock())
        self.assertEqual(k1, k2)
        self.state.voice_state = "standby"
        k3 = self.state.visual_state_key(self.clock())
        self.assertNotEqual(k1, k3)

    def test_receipt_idle_countdown_modal_and_system_events_log(self):
        from board import pineakeeper_render, pineakeeper_web

        # 1. 拍单闲置弹窗打开 -> 独占触控按钮 + 渲染无异常 + visual_state_key 随秒数递增变化
        self.state.page = "receipt"
        self.state.open_receipt_idle_modal(countdown_sec=10.0)
        btn_ids = {b.id for b in self.state.current_buttons()}
        self.assertEqual(btn_ids, {"rcp_idle_stay", "rcp_idle_home"})
        k_10 = self.state.visual_state_key(self.clock())
        self.clock.advance(2.0)
        k_8 = self.state.visual_state_key(self.clock())
        self.assertNotEqual(k_10, k_8)

        im = pineakeeper_render.ModernRenderer().render(self.state)
        self.assertEqual(im.size, (640, 480))

        # 2. 点击【继续拍单】关闭弹窗、留在拍单页并触发重置回调
        stayed: list[str] = []
        self.state.callbacks["on_receipt_idle_stay"] = lambda: stayed.append("stay")
        sx, sy = _btn_center(self.state, "rcp_idle_stay")
        ev_stay = self.state.tap(sx, sy)
        self.assertEqual(ev_stay["event"], "receipt_idle_stay")
        self.assertFalse(self.state.receipt_idle_modal_open)
        self.assertEqual(self.state.page, "receipt")
        self.assertEqual(stayed, ["stay"])

        # 3. 再次弹出后按侧边实体键也可取消倒计时继续拍单
        self.state.open_receipt_idle_modal(countdown_sec=10.0)
        self.clock.advance(0.5)
        ev_k = self.state.handle_physical_key("short")
        self.assertEqual(ev_k["event"], "receipt_idle_stay")
        self.assertFalse(self.state.receipt_idle_modal_open)

        # 4. 点击【立即返回】直接回到主页并触发 on_leave_receipt
        left: list[str] = []
        self.state.callbacks["on_leave_receipt"] = lambda: left.append("left")
        self.state.open_receipt_idle_modal(countdown_sec=10.0)
        self.clock.advance(0.5)
        hx, hy = _btn_center(self.state, "rcp_idle_home")
        ev_h = self.state.tap(hx, hy)
        self.assertEqual(ev_h["page"], "home")
        self.assertEqual(self.state.page, "home")
        self.assertEqual(left, ["left"])

        # 5. 双场景自动返主页日志持久化到 SQLite system_events + 文件，并可在网页只读日志中查到
        ev1 = pineakeeper_ui.record_system_event(
            self.db_path,
            page="attendance",
            reason="attendance_no_face_idle",
            detail="实时打卡连续45秒未检测到人脸且实时语音已关闭，已自动返回主页",
            spoken=True,
            moment=self.fixed_now,
        )
        ev2 = pineakeeper_ui.record_system_event(
            self.db_path,
            page="receipt",
            reason="receipt_idle_timeout",
            detail="拍单核账连续45秒未使用拍照功能，10秒倒计时结束已自动返回主页",
            spoken=True,
            moment=self.fixed_now,
        )
        self.assertGreater(ev1["id"], 0)
        self.assertGreater(ev2["id"], ev1["id"])
        self.assertTrue((self.db_path.parent / "system_events.log").is_file())

        logs = pineakeeper_web.query_readonly_logs(self.db_path)
        self.assertEqual(len(logs["system_events"]), 2)
        self.assertEqual(logs["system_events"][0]["reason"], "receipt_idle_timeout")
        self.assertEqual(logs["system_events"][1]["reason"], "attendance_no_face_idle")

        # 6. 实时打卡闲置倒计时弹窗：独占按钮 + 渲染无异常 + 点【继续打卡】/【立即返回】正常
        self.state.page = "attendance"
        self.state.open_attendance_idle_modal(countdown_sec=10.0)
        self.assertEqual({b.id for b in self.state.current_buttons()}, {"att_idle_stay", "att_idle_home"})
        im_att = pineakeeper_render.ModernRenderer().render(self.state)
        self.assertEqual(im_att.size, (640, 480))
        att_stayed: list[str] = []
        self.state.callbacks["on_attendance_idle_stay"] = lambda: att_stayed.append("stay")
        asx, asy = _btn_center(self.state, "att_idle_stay")
        self.clock.advance(0.5)
        self.assertEqual(self.state.tap(asx, asy)["event"], "attendance_idle_stay")
        self.assertFalse(self.state.attendance_idle_modal_open)
        self.assertEqual(att_stayed, ["stay"])
        self.state.open_attendance_idle_modal(countdown_sec=10.0)
        ahx, ahy = _btn_center(self.state, "att_idle_home")
        self.clock.advance(0.5)
        self.assertEqual(self.state.tap(ahx, ahy)["page"], "home")
        self.assertEqual(self.state.page, "home")

    def test_home_weather_refresh_jumps_to_location_when_unset_and_o5_tools(self):
        # 1. 未设置门店位置时，首页点击天气刷新按钮自动跳到 location 位置设置页
        self.state.page = "home"
        self.assertFalse(self.state.weather.get("configured"))
        rx, ry = _btn_center(self.state, "weather_refresh")
        self.clock.advance(0.5)
        res = self.state.tap(rx, ry)
        self.assertEqual(res["event"], "nav")
        self.assertEqual(res["page"], "location")
        self.assertEqual(res["reason"], "location_unset")
        self.assertEqual(self.state.page, "location")

        from board import pineakeeper_render

        renderer = pineakeeper_render.ModernRenderer()
        self.assertEqual(renderer.render(self.state).size, (640, 480))

        # 2. 在位置设置页点击第一个预置城市（迁西）保存门店位置
        px, py = _btn_center(self.state, "loc_pick_0")
        self.clock.advance(0.5)
        pick = self.state.tap(px, py)
        self.assertEqual(pick["event"], "location_selected")
        self.assertEqual(pick["location"], "迁西")
        self.assertTrue(self.state.weather["configured"])
        self.assertEqual(self.state.weather["location"], "迁西")

        # 3. 返回主页后点击天气刷新触发 weather_refresh 回调，不再跳位置页
        hx, hy = _btn_center(self.state, "go_home")
        self.clock.advance(0.5)
        self.state.tap(hx, hy)
        self.assertEqual(self.state.page, "home")

        refreshed: list[str] = []
        self.state.callbacks["weather_refresh"] = lambda: refreshed.append("go")
        rx2, ry2 = _btn_center(self.state, "weather_refresh")
        self.clock.advance(0.5)
        res2 = self.state.tap(rx2, ry2)
        self.assertEqual(res2["event"], "weather_refresh_requested")
        self.assertEqual(refreshed, ["go"])
        self.assertEqual(renderer.render(self.state).size, (640, 480))

        # 4. O5 语音配置已注册 set_store_location 与 query_weather 两个新工具
        fake_vendor = self.root / "vendor_wx"
        fake_vendor.mkdir()
        (fake_vendor / "config.example.json").write_text(
            json.dumps({
                "foreground": {"mode": "video"},
                "foregroundMemory": {},
                "background": {},
                "video": {},
                "audio": {},
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8001, vendor_dir=fake_vendor)
        names = {t["name"] for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("set_store_location", names)
        self.assertIn("query_weather", names)
        self.assertIn("draft_shortage_restock", names)
        self.assertIn("query_weather", cfg["foreground"]["taskPrompt"])
        self.assertIn("set_store_location", cfg["foreground"]["taskPrompt"])
        self.assertIn("draft_shortage_restock", cfg["foreground"]["taskPrompt"])

    def test_stock_page_one_tap_restock_shortage_button_and_confirm(self):
        from board import pineakeeper_render
        from src import chestnut_ops

        # 1. 无欠库时门店库存页按钮禁用显示「暂无欠库」
        self.state.page = "stock"
        self.state.refresh_metrics()
        b_empty = next(b for b in self.state.current_buttons() if b.id == "stk_restock_shortage")
        self.assertFalse(b_empty.enabled)

        # 2. 制造 2 项欠库 -> 刷新后按钮亮绿可用，点按自动生成 1B 补录草稿并跳核对页
        sd = chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            lines=[
                {"variety": "勾七板栗", "qty": 200, "unit": "斤", "amount": 1600},
                {"variety": "冰板栗", "qty": 100, "unit": "斤", "amount": 1000},
            ],
            now_fn=self.state.now_dt,
        )
        chestnut_ops.confirm_draft(self.db_path, sd["draft_id"], version=sd["version"], now_fn=self.state.now_dt)
        self.state.refresh_metrics()
        self.assertEqual(self.state.metrics["shortage_count"], 2)

        b_ready = next(b for b in self.state.current_buttons() if b.id == "stk_restock_shortage")
        self.assertTrue(b_ready.enabled)
        self.assertEqual(pineakeeper_render.ModernRenderer().render(self.state).size, (640, 480))

        bx, by = _btn_center(self.state, "stk_restock_shortage")
        self.clock.advance(0.5)
        res = self.state.tap(bx, by)
        self.assertEqual(res["event"], "stk_restock_drafted")
        self.assertEqual(self.state.page, "receipt")
        self.assertEqual(res["shortage_count"], 2)

        # 3. 点右侧【整单确认】一次补平全部 2 项欠库并自动返主页
        cx, cy = _btn_center(self.state, "rcp_confirm")
        self.clock.advance(0.5)
        self.state.tap(cx, cy)
        self.assertEqual(self.state.metrics["shortage_count"], 0)
        self.assertEqual(self.state.page, "home")

    def test_stock_bottom_edge_zero_deadzone_and_multiline_scroll_and_voice_line_edit(self):
        import threading
        import urllib.request
        from board import pineakeeper_render
        from src import chestnut_ops

        # 1. 门店库存页最底边（y=478）与左右贴边（x=2 / x=636）均能准确命中底部按钮，零盲区
        self.state.page = "stock"
        self.assertEqual(self.state.hit_test(2, 478).id, "stk_restock_shortage")
        self.assertEqual(self.state.hit_test(240, 478).id, "go_catalog")
        self.assertEqual(self.state.hit_test(400, 478).id, "stk_next")
        self.assertEqual(self.state.hit_test(636, 478).id, "stk_refresh")

        # 2. 通过 O5 语音一次录入 6 笔不同客户账目，自动跳到拍单核对页，支持手势滑动滚动 + 按编号语音修正
        nav_events: list[str] = []

        def on_tool(route: str, payload: dict) -> None:
            if route in ("/tools/draft_sale_order", "/tools/edit_draft_line") and payload.get("ok"):
                self.state.receipt_preview_mode = False
                self.state.on_voice_event(route, payload.get("answer", ""), auto_page="receipt")
                if route == "/tools/edit_draft_line" and payload.get("edited_line_no"):
                    self.state.scroll_receipt_lines_to(int(payload["edited_line_no"]))
                nav_events.append(route)

        srv = pineakeeper.make_observable_lab_server(self.db_path, port=0, on_tool_call=on_tool)
        srv.auth.grant(120)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def post_tool(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            r_create = post_tool("/tools/draft_sale_order", {
                "lines": [
                    {"customer": "李三哥", "variety": "勾七板栗", "qty": 200, "unit": "斤", "amount": 1600},
                    {"customer": "老王", "variety": "迁西板栗", "grade": "大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 900},
                    {"customer": "张姐", "variety": "冰板栗", "qty": 100, "unit": "斤", "amount": 1200},
                    {"customer": "赵叔", "variety": "云南板栗", "grade": "小标", "qty": 150, "unit": "斤", "amount": 1050},
                    {"customer": "刘总", "variety": "老树板栗", "qty": 80, "unit": "斤", "amount": 880},
                    {"customer": "周老板", "variety": "勾八板栗", "qty": 60, "unit": "斤", "amount": 540},
                ]
            })
            self.assertTrue(r_create["ok"])
            self.assertEqual(len(r_create["draft"]["lines"]), 6)
            self.assertEqual(self.state.page, "receipt")
            self.assertEqual(self.state.receipt_lines_scroll, 0)

            # 手势向上拖动列表（y=260 -> y=190）滚动查看更多条目
            k0 = self.state.visual_state_key()
            self.assertEqual(self.state.handle_touch_event(200, 260, True)["event"], "receipt_scroll_start")
            ev_drag = self.state.handle_touch_event(200, 190, True)
            self.assertEqual(ev_drag["event"], "receipt_scroll")
            self.assertEqual(self.state.receipt_lines_scroll, 2)
            self.state.handle_touch_event(200, 190, False)
            self.assertNotEqual(k0, self.state.visual_state_key())

            renderer = pineakeeper_render.ModernRenderer()
            self.assertEqual(renderer.render(self.state).size, (640, 480))

            # 语音按编号修正第 2 条金额（900 -> 960）且删除第 6 条，自动滚动并重算总账
            r_edit = post_tool("/tools/edit_draft_line", {"draft_id": r_create["draft_id"], "version": r_create["version"], "line_no": 2, "amount": 960})
            self.assertTrue(r_edit["ok"])
            self.assertEqual(r_edit["edited_line_no"], 2)
            self.assertEqual(r_edit["draft"]["lines"][1]["amount_cents"], 96000)
            self.assertAlmostEqual(r_edit["draft"]["total_amount_yuan"], 6230.0)
            # 自动滚动到可见窗口包含第 2 条
            self.assertLessEqual(self.state.receipt_lines_scroll, 1)

            r_del = post_tool("/tools/edit_draft_line", {"draft_id": r_edit["draft_id"], "version": r_edit["version"], "line_no": 6, "action": "delete"})
            self.assertTrue(r_del["ok"])
            self.assertEqual(len(r_del["draft"]["lines"]), 5)
            self.assertAlmostEqual(r_del["draft"]["total_amount_yuan"], 5690.0)

            # 语音追加一条新账目
            r_add = post_tool("/tools/edit_draft_line", {"draft_id": r_del["draft_id"], "version": r_del["version"],
                "action": "add", "customer": "孙姐", "variety": "3113板栗", "qty": 50, "unit": "斤", "amount": 450
            })
            self.assertTrue(r_add["ok"])
            self.assertEqual(len(r_add["draft"]["lines"]), 6)
            self.assertEqual(r_add["edited_line_no"], 6)
            self.assertEqual(self.state.receipt_lines_scroll, 2)
        finally:
            srv.shutdown()
            srv.server_close()

        # 3. 验证 O5 工具清单已注册 edit_draft_line
        fake_vendor = self.root / "vendor_edit"
        fake_vendor.mkdir()
        (fake_vendor / "config.example.json").write_text(
            json.dumps({
                "foreground": {"mode": "video"},
                "foregroundMemory": {},
                "background": {},
                "video": {},
                "audio": {},
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8001, vendor_dir=fake_vendor)
        self.assertIn("edit_draft_line", {t["name"] for t in cfg["tools"]["custom"]["http"]})

    def test_o5_auto_sleep_does_not_get_stuck_by_draft_or_starting_state(self):
        """验证 O5 静默自动切回待唤醒：普通页 60s 即休眠；拍单核对页有待核草稿给 90s 宽限后照样休眠；starting 卡死也能休眠。"""
        # 1. 主页无草稿：59s 不休眠，60s 立即切回待唤醒
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=59.0, page="home", has_active_draft=False,
            ),
            (False, 60),
        )
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=60.0, page="home", has_active_draft=False,
            ),
            (True, 60),
        )
        # 2. 即使有未确认草稿，离开拍单页回到主页后 60s 照样休眠
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=60.0, page="home", has_active_draft=True,
            ),
            (True, 60),
        )
        # 3. 留在拍单核对页且有未过期草稿时宽限至 90s，超过 90s 同样自动休眠，不再永久烧 Token
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=75.0, page="receipt", has_active_draft=True,
            ),
            (False, 90),
        )
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=90.0, page="receipt", has_active_draft=True,
            ),
            (True, 90),
        )
        # 4. O5 处于 starting 状态（网络慢/状态竞争）超时同样自动回收切回待唤醒
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=True, idle_limit_sec=60, voice_state="starting",
                idle_elapsed_sec=61.0, page="home", has_active_draft=False,
            ),
            (True, 60),
        )
        # 5. 关闭唤醒省流模式或 idle_limit=0 时不自动休眠
        self.assertEqual(
            pineakeeper.should_auto_sleep_o5(
                wake_enabled=False, idle_limit_sec=60, voice_state="online",
                idle_elapsed_sec=300.0, page="home", has_active_draft=False,
            ),
            (False, 0),
        )


if __name__ == "__main__":
    unittest.main()
