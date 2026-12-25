"""板载六轴 IMU（ST LSM6DSOW）防搬动守护与俯拍稳拍交互回归测试。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui, pineakeeper_web
from src import imu_guard


class ImuGuardTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = pineakeeper.ensure_persistent_db(Path(self.td.name) / "stall.db")

    def tearDown(self):
        self.td.cleanup()

    def test_patrol_tamper_filters_desk_bump_and_triggers_sustained_tilt(self):
        g = imu_guard.PatrolTamperGuard(tilt_threshold_deg=15.0, tilt_hold_sec=0.5, cooldown_sec=15.0)
        # 使用松果 CAM 真机实测的静置重力读数（|a|≈2.44，验证量程无关单位向量算法）
        rest = imu_guard.ImuSample(-0.17, 2.20, -1.05, 0.1, 0.2, 0.0, ts=10.0)
        g.arm(rest)

        # 1. 桌边轻碰（瞬间倾斜 22°，0.2s 后恢复原位）→ 绝不误报
        bump = imu_guard.ImuSample(0.85, 2.05, -1.00, 18.0, 5.0, 3.0, ts=10.1)
        self.assertIsNone(g.update(bump))
        back = imu_guard.ImuSample(-0.17, 2.20, -1.05, 0.2, 0.1, 0.0, ts=10.3)
        self.assertIsNone(g.update(back))
        self.assertEqual(g.trigger_count, 0)

        # 2. 设备被掰歪 ~35° 并持续 >= 0.5s → 精准触发 camera_moved 告警
        tilted1 = imu_guard.ImuSample(1.35, 1.75, -1.05, 4.0, 2.0, 1.0, ts=11.0)
        self.assertIsNone(g.update(tilted1))
        tilted2 = imu_guard.ImuSample(1.35, 1.75, -1.05, 2.0, 1.0, 0.5, ts=11.3)
        self.assertIsNone(g.update(tilted2))
        tilted3 = imu_guard.ImuSample(1.35, 1.75, -1.05, 1.0, 0.5, 0.5, ts=11.55)
        evt = g.update(tilted3)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["type"], "camera_moved")
        self.assertGreaterEqual(evt["tilt_deg"], 15.0)

        # 3. 冷却期内（15s）不重复轰炸告警
        tilted4 = imu_guard.ImuSample(1.35, 1.75, -1.05, 1.0, 0.5, 0.5, ts=12.5)
        self.assertIsNone(g.update(tilted4))
        self.assertEqual(g.trigger_count, 1)

        # 3.5 持续静置在新倾斜角度超过 60s（远超冷却期）→ 绝不每 15s 连环误报，静置 2s 后自动以新姿态重新布防
        for t in (14.6, 28.0, 45.0, 70.0):
            still_new = imu_guard.ImuSample(1.35, 1.75, -1.05, 0.4, 0.2, 0.1, ts=t)
            self.assertIsNone(g.update(still_new))
        self.assertEqual(g.trigger_count, 1)

        # 3.6 再次从新静置姿态被掰回原位（相对新基准又偏移 ~35°）→ 正常触发第 2 次告警
        self.assertIsNone(g.update(imu_guard.ImuSample(-0.17, 2.20, -1.05, 2.0, 1.0, 0.5, ts=72.0)))
        evt2 = g.update(imu_guard.ImuSample(-0.17, 2.20, -1.05, 1.0, 0.5, 0.2, ts=72.6))
        self.assertIsNotNone(evt2)
        self.assertEqual(g.trigger_count, 2)

        # 4. 落库后网页端只读巡检日志立即可见
        rec = imu_guard.record_tamper_event(self.db, evt["detail"])
        self.assertTrue(rec["ok"])
        logs = pineakeeper_web.query_readonly_logs(self.db)
        self.assertTrue(any("六轴防搬动" in row["detail"] for row in logs["patrol_checks"]))
        self.assertTrue(any(a["type"] == "camera_moved" for a in logs["alerts"]))

    def test_patrol_tamper_triggers_on_sustained_shaking(self):
        g = imu_guard.PatrolTamperGuard(shake_threshold_dps=45.0, shake_hold_sec=0.45, cooldown_sec=10.0)
        g.arm(imu_guard.ImuSample(0.0, 1.0, 0.0, 0.0, 0.0, 0.0, ts=1.0))
        self.assertIsNone(g.update(imu_guard.ImuSample(0.0, 1.0, 0.0, 60.0, 20.0, 10.0, ts=2.0)))
        evt = g.update(imu_guard.ImuSample(0.0, 1.0, 0.0, 55.0, 15.0, 10.0, ts=2.5))
        self.assertIsNotNone(evt)
        self.assertIn("搬动晃动", evt["detail"])

    def test_capture_gesture_pitch_down_rearm_and_steady_badge(self):
        cg = imu_guard.CaptureGestureGuard(
            pitch_delta_deg=42.0, min_z_dominance=0.72, hold_sec=0.55, rearm_below_deg=25.0, steady_dps=12.0
        )
        # 主页静置标定立姿基准（模拟松果 CAM 放桌面支架）
        r0 = cg.update(imu_guard.ImuSample(-0.17, 2.20, -1.05, 0.2, 0.1, 0.0, ts=1.0), page="home")
        self.assertFalse(r0["auto_open_receipt"])
        self.assertTrue(r0["steady"])

        # 拿起向下俯拍对准桌面单据（相对立姿 > 50° 且 |uz| ≈ 0.99），稳持 0.6s → 自动切入拍单页
        r1 = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 8.0, 3.0, 2.0, ts=2.0), page="home")
        self.assertFalse(r1["auto_open_receipt"])
        r2 = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 5.0, 2.0, 1.0, ts=2.6), page="home")
        self.assertTrue(r2["auto_open_receipt"])

        # 返回主页但仍低头拿着相机（未恢复立姿 <25°）→ 不应反复弹回拍单页
        r3 = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 3.0, 1.0, 1.0, ts=8.0), page="home")
        self.assertFalse(r3["auto_open_receipt"])

        # 放回支架恢复立姿后重新布防，再次俯拍可再次触发
        cg.update(imu_guard.ImuSample(-0.17, 2.20, -1.05, 0.5, 0.2, 0.0, ts=9.0), page="home")
        cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 4.0, 1.0, 1.0, ts=10.0), page="home")
        r4 = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 3.0, 1.0, 1.0, ts=10.6), page="home")
        self.assertTrue(r4["auto_open_receipt"])

        # 拍单页手部剧烈抖动 → steady 变 False，稳住后变 True
        for i in range(6):
            shaky = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 35.0, 25.0, 15.0, ts=11.0 + i * 0.1), page="receipt")
        self.assertFalse(shaky["steady"])
        for i in range(10):
            calm = cg.update(imu_guard.ImuSample(0.0, 0.25, -2.42, 1.0, 0.5, 0.5, ts=12.0 + i * 0.1), page="receipt")
        self.assertTrue(calm["steady"])

    def test_renderer_shows_imu_badges_on_receipt_and_patrol(self):
        st = pineakeeper_ui.PineaKeeperState(self.db)
        st.imu_available = True
        renderer = pineakeeper_render.ModernRenderer()

        st.page = "receipt"
        st.imu_steady = False
        self.assertEqual(renderer.render(st).size, (640, 480))
        st.imu_steady = True
        self.assertEqual(renderer.render(st).size, (640, 480))

        st.page = "patrol"
        st.imu_patrol_status = "物理防搬动告警 · 设备姿态偏移 28.4°"
        self.assertEqual(renderer.render(st).size, (640, 480))


if __name__ == "__main__":
    unittest.main()
