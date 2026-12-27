"""端侧 NPU 人脸识别考勤（src/face_id.py + PineaKeeperState + 渲染层）离线回归测试。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui
from src import face_id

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
    raise AssertionError(f"未找到按钮：{btn_id}")


class FaceIdAttendanceTests(unittest.TestCase):
    def test_evaluate_face_attendance_rules(self):
        # 1. 未录任何人时平滑回退到单人在场辅助模式
        v_fb_ok = face_id.evaluate_face_attendance("S001", faces=[], enrolled_ids=set(), fallback_person_count=1)
        self.assertTrue(v_fb_ok["allowed"])
        self.assertEqual(v_fb_ok["mode"], "presence_only")

        v_fb_no = face_id.evaluate_face_attendance("S001", faces=[], enrolled_ids=set(), fallback_person_count=0)
        self.assertFalse(v_fb_no["allowed"])
        self.assertEqual(v_fb_no["reason"], "absent")

        # 2. 已启用人脸库：未录入陌生人严格拦截
        v_unk = face_id.evaluate_face_attendance(
            "S001",
            faces=[{"box": (100, 80, 120, 140), "staff_id": None, "score": 0.42, "known": False}],
            enrolled_ids={"S001"},
        )
        self.assertFalse(v_unk["allowed"])
        self.assertEqual(v_unk["reason"], "face_unregistered")

        # 3. 识别为另一名员工（防替别人打卡）严格拦截
        v_mis = face_id.evaluate_face_attendance(
            "S001",
            faces=[{"box": (100, 80, 120, 140), "staff_id": "S002", "score": 0.90, "known": True}],
            enrolled_ids={"S001", "S002"},
        )
        self.assertFalse(v_mis["allowed"])
        self.assertEqual(v_mis["reason"], "face_mismatch")

        # 4. 多人同框拦截
        v_multi = face_id.evaluate_face_attendance(
            "S001",
            faces=[
                {"box": (40, 80, 100, 120), "staff_id": "S001", "score": 0.92, "known": True},
                {"box": (220, 80, 100, 120), "staff_id": None, "score": 0.30, "known": False},
            ],
            enrolled_ids={"S001"},
        )
        self.assertFalse(v_multi["allowed"])
        self.assertEqual(v_multi["reason"], "absent")

        # 5. 本人精准匹配放行并返回真实置信度
        v_ok = face_id.evaluate_face_attendance(
            "S001",
            faces=[{"box": (100, 80, 120, 140), "staff_id": "S001", "score": 0.915, "known": True}],
            enrolled_ids={"S001"},
        )
        self.assertTrue(v_ok["allowed"])
        self.assertEqual(v_ok["mode"], "face_id")
        self.assertAlmostEqual(v_ok["confidence"], 0.915)

    def test_state_face_enroll_auto_select_block_and_punch(self):
        with tempfile.TemporaryDirectory() as td:
            db = pineakeeper.ensure_persistent_db(Path(td) / "store.db")
            clk = FakeClock()
            fixed_now = datetime(2026, 12, 25, 5, 10, 0, tzinfo=SHANGHAI)
            roster = [
                {"id": "S001", "name": "员工一"},
                {"id": "S002", "name": "员工二"},
            ]
            st = pineakeeper_ui.PineaKeeperState(
                db, roster=roster, clock=clk, now_fn=lambda: fixed_now, debounce_sec=0.2
            )
            st.face_engine_available = True
            enrolled_events: list[str] = []
            removed_events: list[str] = []
            st.callbacks["face_enroll"] = lambda sid: enrolled_events.append(sid)
            st.callbacks["face_remove"] = lambda sid: (removed_events.append(sid) or {"ok": True, "enrolled_ids": []})

            # 进入打卡页，点顶栏【录入人脸】触发 S001 录入
            gx, gy = _btn_center(st, "go_attendance")
            st.tap(gx, gy)
            clk.advance(0.5)
            fx, fy = _btn_center(st, "att_face_action")
            ev_enr = st.tap(fx, fy)
            self.assertEqual(ev_enr["event"], "face_enroll_requested")
            self.assertEqual(enrolled_events, ["S001"])

            # 假设已完成 S001 与 S002 录入
            st.enrolled_staff_ids = {"S001", "S002"}

            # 反例：陌生人站到镜头前点【确认签到】 -> 严格拦截写入 attendance_attempts，正式表 0 行
            st.update_attendance_faces([
                {"box": (120, 70, 140, 160), "staff_id": None, "score": 0.35, "known": False, "points": [160, 120, 210, 120]}
            ])
            clk.advance(0.5)
            px, py = _btn_center(st, "att_punch_in")
            r_blk = st.tap(px, py)
            self.assertFalse(r_blk["result"]["recorded"])
            self.assertEqual(r_blk["result"]["reason"], "face_unregistered")
            self.assertEqual(st.metrics["clocked_in"], 0)

            # 正例：S002 本人站到镜头前 -> 自动锁定工号 S002 并成功签到（带真实置信度 0.92）
            st.update_attendance_faces([
                {"box": (120, 70, 140, 160), "staff_id": "S002", "score": 0.92, "known": True, "points": [160, 120, 210, 120, 185, 150, 165, 180, 205, 180]}
            ])
            self.assertEqual(st.active_staff()["id"], "S002")
            clk.advance(0.5)
            r_ok = st.tap(px, py)
            self.assertTrue(r_ok["result"]["recorded"])
            self.assertEqual(r_ok["result"]["staff_id"], "S002")
            self.assertAlmostEqual(r_ok["result"]["confidence"], 0.92)
            self.assertEqual(st.metrics["clocked_in"], 1)

            with closing(sqlite3.connect(db)) as c:
                att_rows = c.execute("SELECT staff_id, confidence FROM attendance").fetchall()
                try_rows = c.execute("SELECT staff_id, reason FROM attendance_attempts").fetchall()
            self.assertEqual(len(att_rows), 1)
            self.assertEqual(att_rows[0][0], "S002")
            self.assertAlmostEqual(att_rows[0][1], 0.92)
            self.assertEqual(try_rows, [("S001", "face_unregistered")])

            # 渲染含绿框+5点关键点+相似度标签的考勤页无异常
            renderer = pineakeeper_render.ModernRenderer()
            im = renderer.render(st, camera_rgb=bytes(640 * 480 * 3), camera_size=(640, 480))
            self.assertEqual(im.size, (640, 480))

            # 点顶栏【清除人脸】清除 S002
            clk.advance(0.5)
            ev_rm = st.tap(fx, fy)
            self.assertEqual(ev_rm["event"], "face_removed")
            self.assertEqual(removed_events, ["S002"])

    def test_patrol_disarm_employee_face_verification_and_audit(self):
        with tempfile.TemporaryDirectory() as td:
            db = pineakeeper.ensure_persistent_db(Path(td) / "store.db")
            clk = FakeClock()
            fixed_now = datetime(2026, 12, 26, 7, 5, 0, tzinfo=SHANGHAI)

            # 1. 纯逻辑验证：未录人脸 / 无人 / 多人 / 陌生人一律拒绝，已录员工通过
            self.assertEqual(
                face_id.evaluate_staff_face_verification(faces=[], enrolled_ids=set())["reason"],
                "no_enrolled_faces",
            )
            self.assertEqual(
                face_id.evaluate_staff_face_verification(faces=[], enrolled_ids={"S001"})["reason"],
                "no_face",
            )
            self.assertEqual(
                face_id.evaluate_staff_face_verification(
                    faces=[
                        {"box": (10, 10, 80, 80), "staff_id": "S001", "score": 0.9, "known": True},
                        {"box": (150, 10, 80, 80), "staff_id": None, "score": 0.2, "known": False},
                    ],
                    enrolled_ids={"S001"},
                )["reason"],
                "multiple_faces",
            )
            v_stranger = face_id.evaluate_staff_face_verification(
                faces=[{"box": (10, 10, 80, 80), "staff_id": None, "score": 0.41, "known": False}],
                enrolled_ids={"S001"},
            )
            self.assertFalse(v_stranger["verified"])
            self.assertEqual(v_stranger["reason"], "face_unregistered")

            v_ok = face_id.evaluate_staff_face_verification(
                faces=[{"box": (10, 10, 80, 80), "staff_id": "S001", "score": 0.91, "known": True}],
                enrolled_ids={"S001"},
            )
            self.assertTrue(v_ok["verified"])
            self.assertEqual(v_ok["staff_id"], "S001")

            # 2. 状态机闭店值守退出必须刷员工脸：陌生人被拒留守并写审计，员工刷脸通过解除回主页
            st = pineakeeper_ui.PineaKeeperState(
                db,
                roster=[{"id": "S001", "name": "员工一"}],
                clock=clk,
                now_fn=lambda: fixed_now,
                debounce_sec=0.2,
            )
            st.enrolled_staff_ids = {"S001"}
            st.patrol_pin.setup("835902")
            left_events: list[str] = []
            st.callbacks["on_leave_patrol"] = lambda: left_events.append("left_patrol")

            gx, gy = _btn_center(st, "go_patrol")
            st.tap(gx, gy)
            self.assertEqual(st.page, "patrol")

            # 点【返回】触发刷脸验证，绝不直接退出闭店值守
            clk.advance(0.5)
            hx, hy = _btn_center(st, "go_home")
            ev_req = st.tap(hx, hy)
            self.assertEqual(ev_req["event"], "patrol_verify_required")
            self.assertEqual(st.page, "patrol")
            self.assertTrue(st.patrol_verify_active)
            self.assertEqual(left_events, [])

            # 陌生人刷脸点解除 -> 拒绝并写 disarm_denied 审计，仍留在闭店值守
            st.update_attendance_faces([
                {"box": (120, 70, 140, 160), "staff_id": None, "score": 0.36, "known": False}
            ])
            clk.advance(0.5)
            dx, dy = _btn_center(st, "pat_confirm_disarm")
            ev_den = st.tap(dx, dy)
            self.assertEqual(ev_den["event"], "patrol_disarm_denied")
            self.assertEqual(st.page, "patrol")
            self.assertEqual(left_events, [])

            # 渲染闭店刷脸核验页无异常
            renderer = pineakeeper_render.ModernRenderer()
            im = renderer.render(st, camera_rgb=bytes(640 * 480 * 3), camera_size=(640, 480))
            self.assertEqual(im.size, (640, 480))

            # 已录入员工 S001 刷脸通过 -> 解除值守返回主页并写 disarmed 审计
            st.update_attendance_faces([
                {"box": (120, 70, 140, 160), "staff_id": "S001", "score": 0.93, "known": True, "points": [160, 120, 210, 120]}
            ])
            clk.advance(0.5)
            self.assertEqual(st.tap(dx, dy)["event"], "pin_required")
            self.assertEqual(st.page, "patrol")
            self.assertEqual(left_events, [])
            for key in "835902":
                clk.advance(0.5)
                ev_ok = st.tap(*_btn_center(st, "pin_" + key))
            self.assertEqual(ev_ok["event"], "patrol_disarmed")
            self.assertEqual(st.page, "home")
            self.assertFalse(st.patrol_verify_active)
            self.assertEqual(left_events, ["left_patrol"])

            with closing(sqlite3.connect(db)) as c:
                rows = c.execute("SELECT status, detail FROM patrol_checks ORDER BY id ASC").fetchall()
            self.assertEqual([r[0] for r in rows], ["disarm_denied", "disarmed"])
            self.assertIn("员工一", rows[1][1])

    def test_read_enrolled_ids_from_faces_bin_without_npu(self):
        import struct

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "faces.bin"
            # 按 MaixPy FaceRecognizer.save_faces 二进制格式写入两条 512 维特征（S001、S002）
            blob = (
                b"S001\x00" + struct.pack("<H", 512) + (b"\x00\x00\x80\x3f" * 512)
                + b"S002\x00" + struct.pack("<H", 512) + (b"\x00\x00\x00\x3f" * 512)
            )
            fp.write_bytes(blob)
            self.assertEqual(face_id.read_enrolled_ids_from_file(fp), {"S001", "S002"})
            rec = face_id.BoardFaceRecognizer(fp)
            self.assertEqual(rec.enrolled_ids, {"S001", "S002"})
            self.assertFalse(rec.is_loaded)


if __name__ == "__main__":
    unittest.main()
