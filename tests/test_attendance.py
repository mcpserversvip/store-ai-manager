"""主动签到/签退的离线回归。只使用临时库、合成工号和模拟硬件。"""
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import clients, db
from src.modules import attendance as att

ROSTER = [{"id": "S001", "name": "甲"}, {"id": "S002", "name": "乙"}]


def at(clock):
    return datetime.fromisoformat("2026-12-22T" + clock)


class AttendanceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "attendance.db"
        redirect = patch.object(db, "DB_PATH", self.path)
        redirect.start()
        self.addCleanup(redirect.stop)

    def punch(self, clock="05:00", **kwargs):
        options = dict(staff_id="S001", present=True, confirmed=True,
                       now=at(clock), roster=ROSTER)
        return att.punch(**{**options, **kwargs})

    def missing(self, clock="06:30", direction="in"):
        return att.missing_punches(direction, now=at(clock), roster=ROSTER)

    def test_windows_grace_and_duplicate(self):
        for clock in ("04:44:59", "06:30", "16:59:59", "17:30"):
            self.assertEqual(self.punch(clock)["reason"], "outside_window")
        self.assertEqual(self.punch("17:00", direction="in")["reason"], "outside_window")
        self.assertEqual(self.punch("04:45")["status"], "normal")
        second = self.punch("05:16")
        self.assertTrue(second["duplicate"])
        self.assertFalse(second["recorded"])
        self.assertEqual(second["clock_time"], "04:45:00")
        self.assertEqual(second["status"], "normal")
        self.assertEqual(self.punch("17:00")["direction"], "out")
        self.assertEqual(self.missing("17:30", "out")["missing"], ["S002"])
        with closing(db.conn()) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM attendance").fetchone()[0], 2)

    def test_exact_deadline_and_china_timezone(self):
        self.assertEqual(self.punch("05:15:00")["status"], "normal")
        # UTC 时刻换算为门店次日 05:15:01
        now = datetime.fromisoformat("2026-12-21T21:15:01+00:00")
        result = self.punch(staff_id="S002", now=now)
        self.assertEqual(result["date"], "2026-12-22")
        self.assertEqual(result["status"], "late")

    def test_custom_store_opening_and_grace(self):
        cfg = self.folder / "store.yaml"
        cfg.write_text(att._STORE.read_text(encoding="utf-8")
                       .replace('open: "05:00"', 'open: "05:20"')
                       .replace("grace_minutes: 15", "grace_minutes: 10"), encoding="utf-8")
        with patch.object(att, "_STORE", cfg):
            self.assertEqual(self.punch("05:30")["status"], "normal")
            self.assertEqual(self.punch("05:30:01", staff_id="S002")["status"], "late")

    def test_unknown_unconfirmed_presence_and_confidence(self):
        for overrides, reason in [
            ({"staff_id": None}, "unknown_staff"),
            ({"staff_id": "other"}, "unknown_staff"),
            ({"present": False}, "absent"), ({"present": None}, "presence_unknown"),
            ({"confirmed": False}, "unconfirmed"), ({"confirmed": "false"}, "unconfirmed"),
            ({"confidence": 0.74}, "low_confidence"),
            ({"confidence": True}, "low_confidence"),
            ({"confidence": float("nan")}, "low_confidence")
        ]:
            result = self.punch(**overrides)
            self.assertEqual(result["reason"], reason)
            self.assertFalse(result["recorded"])
            self.assertIn("attempt_id", result)
        with closing(db.conn()) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM attendance").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM attendance_attempts").fetchone()[0], 9)

    def test_pending_is_not_missing_and_later_confirmation_wins(self):
        self.punch(confirmed=False)
        report = self.missing("06:29:59")
        self.assertFalse(report["due"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["not_due"], ["S002"])
        self.assertEqual(self.missing()["pending"], ["S001"])
        self.assertEqual(self.missing()["missing"], ["S002"])
        self.assertEqual(self.punch("05:16")["status"], "late")
        self.assertEqual(self.missing()["pending"], [])
        self.assertEqual(self.missing("17:30", "out")["missing"], ["S001", "S002"])

    def test_concurrent_clicks_record_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.punch(), range(8)))
        self.assertEqual(sum(r["recorded"] for r in results), 1)
        self.assertEqual(len({r["id"] for r in results}), 1)

    def test_legacy_no_implicit_upload_or_capture(self):
        with patch.object(att, "_cloud_candidate") as remote, patch.object(att, "yolo_precheck") as cam:
            self.assertFalse(att.clock_in("frame.jpg", ROSTER, 15, .75, at("05:00"))["recorded"])
            local = att.clock_in("frame.jpg", ROSTER, now=at("05:00"), staff_id="S001",
                                 present=True, confirmed=True)
            self.assertTrue(local["recorded"])
            self.assertIsNone(local["frame_path"])
            self.punch("12:00", use_camera=True)
            remote.assert_not_called()
            cam.assert_not_called()

    def test_legacy_candidate_only_for_references_that_exist(self):
        image = self.folder / "synthetic.jpg"
        image.touch()
        roster = [dict(ROSTER[0], reference_photos=["missing.jpg"]),
                  dict(ROSTER[1], reference_photos=[str(image)])]
        fake = Mock()
        fake.extract_json.return_value = {"match": "S002", "confidence": 0.4}
        with patch.object(clients, "minicpm", fake, create=True):
            result = att.clock_in(str(image), roster, now=at("05:00"), present=True,
                                  confirmed=True, allow_cloud=True)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["staff_id"], "S002")
        prompt, paths = fake.ask_vision.call_args.args
        self.assertNotIn("S001", prompt)
        self.assertIn("S002", prompt)
        self.assertEqual(paths, [str(image), str(image)])

    def test_camera_mock_requires_two_consistent_frames_and_releases(self):
        import src.camera
        fake = Mock()
        person = SimpleNamespace(class_id=0)
        detector = fake.nn.YOLO11.return_value
        detector.labels = ["person"]
        detector.detect.side_effect = [[person], [], [person], [person], OSError("read error")]
        with patch.dict(sys.modules, maix=fake), patch.object(src.camera, "_BUSY", self.folder / "busy"):
            self.assertEqual(self.punch(use_camera=True)["reason"], "presence_unknown")
            self.assertTrue(self.punch(use_camera=True)["recorded"])
            self.assertEqual(self.punch(use_camera=True)["reason"], "presence_unknown")
        self.assertEqual(fake.camera.Camera.return_value.close.call_count, 3)
        self.assertFalse((self.folder / "busy").exists())

    def test_cli_demo_is_isolated(self):
        cmd = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "scripts/attendance.py")]
        punch = cmd + ["punch", "S001", "--confirm", "--present", "--at", "2026-12-22T05:16:00"]
        result = subprocess.run(punch, capture_output=True)
        self.assertEqual(result.returncode, 2)
        demo = ["--db", str(self.path)]
        row = json.loads(subprocess.check_output(punch + demo))
        self.assertTrue(row["simulated_time"])
        self.assertEqual(row["status"], "late")
        query = cmd + ["missing", "--direction", "in", "--at", "2026-12-22T06:30:00"]
        self.assertEqual(json.loads(subprocess.check_output(query + demo))["recorded"], ["S001"])


if __name__ == "__main__":
    unittest.main()
