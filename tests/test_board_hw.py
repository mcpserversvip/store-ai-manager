"""松果 CAM 板载外设（前置补光灯 B25/PWM6、CW2015 电池电量计、物理快门按键）离线回归测试。"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui, pineakeeper_web
from src import board_hw, chestnut_ops


class FakePwmBackend:
    def __init__(self) -> None:
        self.duties: list[float] = []
        self.closed = False

    def set_duty(self, duty: float) -> None:
        self.duties.append(round(float(duty), 1))

    def close(self) -> None:
        self.closed = True


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class BoardHardwareTests(unittest.TestCase):
    def test_fill_light_modes_active_and_strobe(self):
        backend = FakePwmBackend()
        ctrl = board_hw.FillLightController(backend=backend, auto_probe=False)
        self.assertTrue(ctrl.available)
        self.assertEqual(ctrl.mode, "off")
        self.assertEqual(ctrl.current_duty, 0.0)

        # 未激活取景时切换档位不提前亮灯，防止待机刺眼耗电
        self.assertEqual(ctrl.cycle_mode(), "soft")
        self.assertEqual(ctrl.current_duty, 0.0)

        # 进入拍单取景（active=True）立即按柔光档 28% 点亮
        ctrl.set_active(True)
        self.assertAlmostEqual(ctrl.current_duty, 28.0)

        # 切强光档 85% -> 再切回关 0%
        self.assertEqual(ctrl.cycle_mode(), "bright")
        self.assertAlmostEqual(ctrl.current_duty, 85.0)
        self.assertEqual(ctrl.cycle_mode(), "off")
        self.assertAlmostEqual(ctrl.current_duty, 0.0)

        # 闭店告警频闪：触发后异步闪烁并自动归零
        ctrl.set_active(False)
        self.assertTrue(ctrl.trigger_alert_strobe(pulses=2, on_sec=0.01, off_sec=0.01, duty=95.0))
        time.sleep(0.08)
        ctrl.stop_strobe()
        self.assertIn(95.0, backend.duties)
        self.assertAlmostEqual(ctrl.current_duty, 0.0)

        ctrl.close()
        self.assertTrue(backend.closed)
        self.assertAlmostEqual(ctrl.current_duty, 0.0)

    def test_battery_monitor_sysfs_cache_and_low_warning(self):
        with tempfile.TemporaryDirectory() as td:
            sysfs = Path(td)
            (sysfs / "capacity").write_text("86\n", encoding="utf-8")
            (sysfs / "status").write_text("Discharging\n", encoding="utf-8")
            (sysfs / "voltage_now").write_text("4080000\n", encoding="utf-8")

            clk = FakeClock(10.0)
            mon = board_hw.BatteryMonitor(sysfs, min_interval_sec=10.0, low_threshold=20, clock=clk)
            b1 = mon.read()
            self.assertTrue(b1["available"])
            self.assertEqual(b1["percent"], 86)
            self.assertFalse(b1["charging"])
            self.assertFalse(b1["low"])
            self.assertAlmostEqual(b1["voltage_v"], 4.08)

            # 10 秒内命中缓存
            (sysfs / "capacity").write_text("15\n", encoding="utf-8")
            clk.advance(5.0)
            self.assertEqual(mon.read()["percent"], 86)

            # 超过 10 秒后刷新并触发低电提醒
            clk.advance(6.0)
            b2 = mon.read()
            self.assertEqual(b2["percent"], 15)
            self.assertTrue(b2["low"])

            # 插上充电器后解除低电告警
            (sysfs / "status").write_text("Charging\n", encoding="utf-8")
            b3 = mon.read(force=True)
            self.assertTrue(b3["charging"])
            self.assertFalse(b3["low"])

    def test_physical_key_watcher_debounce_and_state_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = pineakeeper.ensure_persistent_db(Path(td) / "store.db")
            clk = FakeClock(50.0)
            watcher = board_hw.PhysicalKeyWatcher(auto_probe=False, debounce_sec=0.35, clock=clk)
            self.assertTrue(watcher.push_event("short"))
            # 0.1s 内重复按压被防抖忽略
            clk.advance(0.1)
            self.assertFalse(watcher.push_event("short"))
            self.assertEqual(watcher.poll(), "short")
            self.assertIsNone(watcher.poll())

            # 状态机联动：主页短按实体键 -> 进拍单取景 -> 再短按触发实体快门
            state = pineakeeper_ui.PineaKeeperState(db_path, clock=clk, debounce_sec=0.2)
            backend = FakePwmBackend()
            fl = board_hw.FillLightController(backend=backend, auto_probe=False)
            state.callbacks["cycle_fill_light"] = fl.cycle_mode
            shots: list[str] = []
            state.callbacks["capture_receipt"] = lambda: shots.append("snap")

            clk.advance(1.0)
            r1 = state.handle_physical_key("short")
            self.assertEqual(r1["event"], "key_open_receipt")
            self.assertEqual(state.page, "receipt")
            self.assertTrue(state.receipt_preview_mode)

            # 长按实体键切换补光档位
            clk.advance(1.0)
            r_long = state.handle_physical_key("long")
            self.assertEqual(r_long["event"], "key_fill_light")
            self.assertEqual(state.fill_light_mode, "soft")
            self.assertEqual(fl.mode, "soft")

            # 拍单取景页短按实体键 -> 物理快门拍照
            clk.advance(1.0)
            r2 = state.handle_physical_key("short")
            self.assertEqual(r2["event"], "receipt_capture_started")
            self.assertEqual(r2["via"], "physical_key")
            self.assertEqual(shots, ["snap"])

            # 有待核草稿停留核对卡时短按实体键 -> 先切回取景，绝不盲拍
            chestnut_ops.create_draft(
                db_path,
                kind="sale",
                lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 300}],
            )
            state._reload_pending_receipts()
            state.receipt_preview_mode = False
            clk.advance(1.0)
            r3 = state.handle_physical_key("short")
            self.assertEqual(r3["event"], "receipt_enter_preview")
            self.assertTrue(state.receipt_preview_mode)
            self.assertEqual(shots, ["snap"])

            # 渲染含电量徽章与补光灯按钮的全部页面无异常
            state.battery = {"available": True, "percent": 100, "charging": False, "low": False}
            state.fill_light_available = True
            state.key_available = True
            renderer = pineakeeper_render.ModernRenderer()
            for page in ("home", "receipt", "patrol", "web"):
                state.page = page
                im = renderer.render(state)
                self.assertEqual(im.size, (640, 480))
            fl.close()

    def test_web_overview_includes_battery_and_fill_light(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = pineakeeper.ensure_persistent_db(Path(td) / "store.db")
            ov = pineakeeper_web.query_overview(
                db_path,
                voice_state="online",
                device_status={
                    "battery": {"available": True, "percent": 78, "charging": True, "low": False},
                    "fill_light": {"available": True, "mode": "soft"},
                },
            )
            self.assertTrue(ov["ok"])
            self.assertEqual(ov["battery"]["percent"], 78)
            self.assertTrue(ov["battery"]["charging"])
            self.assertEqual(ov["fill_light"]["mode"], "soft")


if __name__ == "__main__":
    unittest.main()
