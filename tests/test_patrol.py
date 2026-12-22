"""离线巡检回归：临时 SQLite、合成判定、模拟相机和通知，禁止出网。"""
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import patrol_once
from src import camera, db
from src.modules import patrol


YES = '{"person_in_zone": true, "evidence": "入口有一人"}'
NO = '{"person_in_zone": false, "evidence": "未检测到人员"}'
UNKNOWN = '{"person_in_zone": null, "evidence": "入口被挡住"}'
NIGHT = datetime(2026, 12, 21, 17, 30)


class PatrolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self._start(patch.object(db, "DB_PATH", self.root / "test.db"))
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self.vision = self._start(patch.object(patrol.minicpm, "ask_vision"))
        self.card = self._start(patch.object(patrol.feishu, "send_card", return_value={"code": 0}))
        self.tts = self._start(patch.object(patrol.minicpm, "tts", return_value="demo.wav"))
        self.player = self._start(patch.object(patrol.subprocess, "run"))

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _run(self, *outputs, now=NIGHT, **kwargs):
        self.vision.side_effect = outputs
        return patrol.check_once(iter(["one.jpg", "two.jpg"]).__next__, now=now, **kwargs)

    def _read(self, sql):
        with closing(db.conn()) as c:
            return c.execute(sql).fetchall()

    def test_shift_boundaries_suppress_before_capture(self):
        capture = Mock(return_value="image.jpg")
        for h, m in ((4, 45), (5, 0), (17, 29)):
            self.assertEqual(patrol.check_once(capture, now=NIGHT.replace(hour=h, minute=m))["status"],
                             "suppressed")
        self.assertEqual(patrol.check_frame("x.jpg", False), [])
        self.assertEqual(patrol.check_frame("x.jpg", True, business_suppress=True), [])
        capture.assert_not_called()
        self.vision.assert_not_called()
        self.assertFalse(db.DB_PATH.exists())
        self.assertEqual(self._run(NO)["status"], "clear")
        # 上海次日 04:44，仍算前一天的闭店班次。
        morning = datetime(2026, 12, 21, 20, 44, tzinfo=timezone.utc)
        self.assertEqual(self._run(NO, now=morning)["night"], "2026-12-21")

    def test_unknown_is_never_clear_or_alert(self):
        invalid = [UNKNOWN, "未检测到人员", "[]", '{"person_in_zone": true}',
                   '{"person_in_zone": 1, "evidence":"x"}',
                   '{"person_in_zone":"false", "evidence":"x"}',
                   '{"person_in_zone":true, "person_in_zone":false, "evidence":"x"}',
                   '{"person_in_zone":true, "evidence":" "}', TimeoutError("do-not-log")]
        for value in invalid:
            row = self._run(value, send=True, speak=True)
            self.assertEqual(row["status"], "unknown")
            self.assertNotIn("do-not-log", str(row))
        for value in [NO, UNKNOWN, OSError("断网")]:
            self.assertEqual(self._run(YES, value, send=True)["status"], "unknown")
        self.assertEqual(len(self._read("SELECT * FROM patrol_checks")), len(invalid) + 3)
        self.assertFalse(self._read("SELECT * FROM alerts"))
        self.card.assert_not_called()
        self.player.assert_not_called()

    def test_must_have_two_frames_and_explicit_opt_in(self):
        self.vision.return_value = YES
        self.assertEqual(patrol.check_frame("a.jpg", True), [])
        self.assertEqual(patrol.check_frame("a.jpg", True, confirm_path="./a.jpg"), [])
        result = patrol.check_frame("a.jpg", True, confirm_path="b.jpg")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["feishu"], "off")
        self.assertEqual(result[0]["voice"], "off")
        self.assertEqual([c.args[1] for c in self.vision.call_args_list[-2:]], [["a.jpg"], ["b.jpg"]])
        self.card.assert_not_called()
        self.tts.assert_not_called()
        self.player.assert_not_called()

    def test_episode_reset_and_separate_audio_throttle(self):
        a = self._run(YES, YES, send=True, speak=True)
        self.assertEqual((a["feishu"], a["voice"]), ("sent", "played"))
        self._run(UNKNOWN)
        self.assertEqual(self._run(YES, YES, send=True)["status"], "ongoing")
        self._run(NO)
        b = self._run(YES, YES, send=True, speak=True)
        self.assertEqual((b["feishu"], b["voice"]), ("sent", "throttled"))
        self.assertEqual(self.card.call_count, 2)
        self.player.assert_called_once()
        self.assertEqual(self._run(YES, YES, now=NIGHT.replace(day=22))["status"], "alert")

    def test_retry_after_network_and_synthesis_failure(self):
        self.card.side_effect = [TimeoutError("do-not-log"), {}, {"code": 0}]
        self.tts.side_effect = OSError()
        initial = self._run(YES, YES, send=True, speak=True)
        self.assertEqual((initial["feishu"], initial["voice"]), ("failed", "synthesis_failed"))
        self.assertNotIn("do-not-log", str(initial))
        alert_id = initial["alert_id"]
        with closing(db.conn()) as c:
            self.assertEqual(c.execute("SELECT notified FROM alerts").fetchone()[0], 0)
        self.player.side_effect = FileNotFoundError("aplay")
        retry = patrol.deliver(alert_id, send=True, speak=True, wav="cached.wav")
        self.assertEqual((retry["feishu"], retry["voice"]), ("failed", "playback_failed"))
        self.player.side_effect = None
        retry = patrol.deliver(alert_id, send=True, speak=True, wav="cached.wav")
        self.assertEqual((retry["feishu"], retry["voice"]), ("sent", "played"))
        patrol.deliver(alert_id, send=True, speak=True)
        self.assertEqual(self.card.call_count, 3)
        self.assertEqual(self.player.call_count, 2)
        self.assertEqual(self.vision.call_count, 2)
        self.assertEqual([r["notified"] for r in self._read("SELECT notified FROM alerts")], [1])

    def test_camera_close_before_request_and_busy_cleanup(self):
        busy = self.root / "busy"
        cam = Mock()
        cam.read.return_value.to_jpeg.return_value.to_bytes.return_value = b"test"
        board = SimpleNamespace(camera=SimpleNamespace(Camera=Mock(return_value=cam)))
        self._start(patch.dict(sys.modules, {"maix": board}))
        self._start(patch.object(camera, "_BUSY", busy))

        def vision(prompt, images, max_tokens):
            cam.close.assert_called_once()
            self.assertFalse(busy.exists())
            self.assertEqual(Path(images[0]).read_bytes(), b"test")
            return NO

        def capture():
            return patrol_once._camera_frame(self.root / "photo.jpg")

        self.vision.side_effect = vision
        self.assertEqual(patrol.check_once(capture, now=NIGHT)["status"], "clear")
        cam.skip_frames.assert_called_once_with(20)
        cam.read.side_effect = RuntimeError()
        self.assertEqual(patrol.check_once(capture, now=NIGHT)["status"], "unknown")
        self.assertEqual(cam.close.call_count, 2)
        self.assertFalse(busy.exists())
        busy.write_text("123")
        self.assertEqual(patrol.check_once(capture, now=NIGHT)["status"], "unknown")
        self.assertEqual(busy.read_text(), "123")
        self.assertEqual(cam.close.call_count, 2)

    def test_cli_keeps_simulated_session_isolated(self):
        self.vision.side_effect = [YES, YES]
        output = io.StringIO()
        real = db.DB_PATH
        with patch.object(patrol_once, "_ROOT", self.root), redirect_stdout(output):
            status = patrol_once.main(["--night", "--image", "1.jpg", "--confirm-image", "2.jpg"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "alert")
        self.assertFalse(real.exists())
        self.assertEqual(real, db.DB_PATH)
        self.assertTrue((self.root / "data/patrol_demo.db").exists())
        self.card.assert_not_called()
        self.player.assert_not_called()

    def test_cli_status_for_missing_confirmation(self):
        self.vision.return_value = YES
        output = io.StringIO()
        with patch.object(patrol_once, "_ROOT", self.root), redirect_stdout(output):
            status = patrol_once.main(["--night", "--image", "one.jpg"])
        self.assertEqual(status, 2)
        self.assertIn("缺少", json.loads(output.getvalue())["detail"])
        self.assertEqual(self.vision.call_count, 1)

    def test_exact_second_shift_boundaries(self):
        # N01 验收：17:29:59 与次日 04:45:00 抑制，相机与模型调用均为 0
        capture = Mock(return_value="image.jpg")
        for moment in (NIGHT.replace(hour=17, minute=29, second=59),
                       datetime(2026, 12, 22, 4, 45, 0)):
            self.assertEqual(patrol.check_once(capture, now=moment)["status"], "suppressed")
        capture.assert_not_called()
        self.vision.assert_not_called()
        self.assertFalse(db.DB_PATH.exists())
        # 17:30:00 整点进入闭店班次
        self.vision.side_effect = [NO]
        r = patrol.check_once(iter(["1.jpg"]).__next__, now=NIGHT.replace(hour=17, minute=30))
        self.assertEqual((r["status"], r["night"]), ("clear", "2026-12-21"))
        # 04:44:59 仍属前一晚班次
        self.vision.side_effect = [NO]
        r = patrol.check_once(iter(["1.jpg"]).__next__, now=datetime(2026, 12, 22, 4, 44, 59))
        self.assertEqual((r["status"], r["night"]), ("clear", "2026-12-21"))

    def test_acceptance_sequence_single_night(self):
        # N01 验收：同库跑 clear、双真、双真、unknown、双真、clear、双真
        # → 状态依次 clear、alert、ongoing、unknown、ongoing、clear、alert，正式告警 2 条
        steps = [[NO], [YES, YES], [YES, YES], [TimeoutError("timeout")],
                 [YES, YES], [NO], [YES, YES]]
        expected = ["clear", "alert", "ongoing", "unknown", "ongoing", "clear", "alert"]
        frames, counts, rows = [], [], []

        def capture():
            frames.append(str(len(frames)))
            return frames[-1]

        for outputs in steps:
            before = len(frames)
            self.vision.side_effect = outputs
            rows.append(patrol.check_once(capture, now=NIGHT))
            counts.append(len(frames) - before)
        self.assertEqual([r["status"] for r in rows], expected)
        self.assertEqual(counts, [1, 2, 2, 1, 2, 1, 2])  # 每步采集与模型调用次数
        self.assertEqual(self.vision.call_count, 11)
        checks = self._read("SELECT * FROM patrol_checks ORDER BY id")
        self.assertEqual(len(checks), 7)
        self.assertEqual({r["night"] for r in checks}, {"2026-12-21"})
        alerts = self._read("SELECT * FROM alerts")
        self.assertEqual(len(alerts), 2)
        self.assertNotEqual(alerts[0]["id"], alerts[1]["id"])
        # 仅第 2、7 步落正式告警；ongoing/unknown/clear 不占告警号
        self.assertEqual([r["alert_id"] for r in checks],
                         [None, alerts[0]["id"], None, None, None, None, alerts[1]["id"]])
        # unknown 可追踪：原因落 detail，且不复位持续事件（第 5 步仍 ongoing）
        self.assertIn("TimeoutError", checks[3]["detail"])
        self.card.assert_not_called()
        self.player.assert_not_called()

    def test_persistent_event_crosses_midnight(self):
        # 23:00 告警后跨午夜：次日 03:00 仍属同一闭店班次 → ongoing，04:00 空场才复位
        self.vision.side_effect = [YES, YES]
        a = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=datetime(2026, 12, 21, 23, 0))
        self.assertEqual((a["status"], a["night"]), ("alert", "2026-12-21"))
        self.vision.side_effect = [YES, YES]
        b = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=datetime(2026, 12, 22, 3, 0))
        self.assertEqual((b["status"], b["night"]), ("ongoing", "2026-12-21"))
        self.vision.side_effect = [NO]
        c = patrol.check_once(iter(["1.jpg"]).__next__, now=datetime(2026, 12, 22, 4, 0))
        self.assertEqual((c["status"], c["night"]), ("clear", "2026-12-21"))
        self.assertEqual(len(self._read("SELECT * FROM alerts")), 1)

    def test_same_file_cannot_act_as_two_frames(self):
        # N01 反例：同一文件作两帧不发告警——去重后只采集一次，结果 unknown
        self.vision.side_effect = [YES]
        self.assertEqual(patrol.check_frame("a.jpg", True, confirm_path="./a.jpg"), [])
        self.assertEqual(self.vision.call_count, 1)
        self.assertFalse(self._read("SELECT * FROM alerts"))

    def test_only_entry_rule_consulted(self):
        # N01 反例：不扩展到烟火检测——只读 person_after_close，其余规则保持关闭
        self.assertEqual(patrol._EVENT, "person_after_close")
        self.assertEqual(patrol._rule()["type"], "person_after_close")
        rules = patrol._config("rules.yaml")["patrol"]["night_rules"]
        for rule in rules:
            if rule["type"] != "person_after_close":
                self.assertFalse(rule["enabled"], rule["type"])


if __name__ == "__main__":
    unittest.main()
