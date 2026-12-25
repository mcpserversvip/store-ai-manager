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
        self.state.tap(px, py)
        self.assertEqual(events, ["stop_voice"])
        self.clock.advance(0.5)
        hx, hy = _btn_center(self.state, "go_home")
        self.state.tap(hx, hy)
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
            c1 = post("/tools/confirm_draft", {})
            self.assertTrue(c1["ok"])

            # 报袋缺每袋斤数 → 返回追问
            clar = post("/tools/draft_sale_order", {"customer": "老王", "variety": "迁西大标", "qty": 6, "unit": "袋", "amount": 900})
            self.assertFalse(clar["ok"])
            self.assertTrue(clar["needs_clarification"])

            s1 = post("/tools/draft_sale_order", {"customer": "老王", "variety": "迁西大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 900})
            self.assertTrue(s1["ok"])
            c2 = post("/tools/confirm_draft", {})
            self.assertTrue(c2["ok"])
            self.assertEqual(c2["shortages"], [])

            stk = post("/tools/query_store_stock", {"variety": "迁西大标"})
            self.assertTrue(stk["ok"])
            self.assertAlmostEqual(stk["items"][0]["balance"], 500.0)
            self.assertAlmostEqual(stk["items"][0]["today_sales_yuan"], 900.0)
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
                "foreground": {"mode": "video", "voice": "v1"},
                "foregroundMemory": {"enabled": True, "prewarm": True},
                "background": {"enabled": True},
                "video": {"enabled": True},
                "audio": {"micGateWhilePlaying": False, "residualEchoGuard": False},
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8001, vendor_dir=fake_vendor)
        self.assertTrue(cfg["audio"]["micGateWhilePlaying"])
        self.assertTrue(cfg["audio"]["residualEchoGuard"])
        self.assertEqual(cfg["audio"]["gateTailMs"], 350)
        tool_names = {t["name"] for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("send_feishu_report", tool_names)
        self.assertIn("draft_sale_order", tool_names)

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


if __name__ == "__main__":
    unittest.main()
