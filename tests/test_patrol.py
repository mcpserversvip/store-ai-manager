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


if __name__ == "__main__":
    unittest.main()
