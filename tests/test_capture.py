"""C01 独立高清取帧探针回归：假相机五态、全路径释放、导入无副作用、禁联网。

只用临时目录、假 maix 模块与假帧对象，不触真实硬件、不出网。
"""
import io
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import check_capture
from src import camera


def make_frame(width=1280, height=720, jpeg=b"\xff\xd8synthetic", encode_error=None):
    frame = Mock()
    frame.width, frame.height = width, height
    if encode_error is not None:
        frame.to_jpeg.side_effect = encode_error
    else:
        frame.to_jpeg.return_value.to_bytes.return_value = jpeg
    return frame


class CaptureProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self._start(patch.object(camera, "_BUSY", self.folder / "busy"))
        self.fake = Mock()
        self._start(patch.dict(sys.modules, {"maix": self.fake}))
        self.cam = self.fake.camera.Camera.return_value

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check_capture.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_correct_size_reports_measured_values_and_closes(self):
        self.cam.read.return_value = make_frame(1280, 720, jpeg=b"\xff\xd8x" * 10)
        code, out, err = self._run("--size", "1280x720", "--repeat", "2")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(len(payload["frames"]), 2)
        for frame in payload["frames"]:
            self.assertEqual((frame["width"], frame["height"]), (1280, 720))
            self.assertEqual(frame["jpeg_bytes"], 30)  # b"\xff\xd8x" 3 字节 × 10
            self.assertTrue(frame["released"])
            self.assertGreaterEqual(frame["capture_ms"], 0)
            self.assertGreaterEqual(frame["encode_ms"], 0)
        self.assertEqual(self.cam.close.call_count, 2)  # 成功构造后全路径 close
        self.assertFalse((self.folder / "busy").exists())  # 自建标记清理
        self.assertFalse(list(self.folder.glob("capture-*.jpg")))  # 默认不存画面

    def test_wrong_size_reports_measured_not_requested(self):
        # 申请 1080p 不等于得到 1080p：结果引用实测尺寸而非申请值
        self.cam.read.return_value = make_frame(640, 480)
        code, out, err = self._run("--size", "1920x1080")
        self.assertEqual(code, 0, err)
        frame = json.loads(out)["frames"][0]
        self.assertEqual((frame["width"], frame["height"]), (640, 480))
        self.assertEqual(frame["requested"], "1920x1080")

    def test_empty_frame_fails_nonzero_and_closes(self):
        self.cam.read.return_value = None
        code, out, err = self._run("--size", "1280x720")
        self.assertEqual(code, 1)
        self.assertIn("空帧", json.loads(err)["detail"])
        self.cam.close.assert_called_once()  # 失败路径也释放

    def test_read_exception_fails_nonzero_and_closes(self):
        self.cam.read.side_effect = RuntimeError("设备异常")
        code, out, err = self._run("--size", "1280x720")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"], "RuntimeError")
        self.cam.close.assert_called_once()
        self.assertFalse((self.folder / "busy").exists())

    def test_encode_exception_fails_nonzero_and_closes(self):
        self.cam.read.return_value = make_frame(encode_error=OSError("编码器失败"))
        code, out, err = self._run("--size", "1280x720")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"], "OSError")
        self.cam.close.assert_called_once()

    def test_busy_marker_blocks_camera_and_keeps_marker(self):
        # 反例：已有 busy 时不初始化相机、不删他人标记
        (self.folder / "busy").write_text("other-app")
        code, out, err = self._run("--size", "1280x720")
        self.assertEqual(code, 1)
        self.fake.camera.Camera.assert_not_called()
        self.assertEqual((self.folder / "busy").read_text(), "other-app")

    def test_size_and_repeat_validation(self):
        for bad in ("640x480", "1280x720x9", "hd", "1280x72O"):
            with self.assertRaises(SystemExit) as ctx:
                self._run("--size", bad)
            self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            self._run("--size", "1280x720", "--repeat", "0")
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            self._run("--size", "1280x720", "--repeat", "21")
        self.assertEqual(ctx.exception.code, 2)

    def test_out_directory_saves_and_refuses_existing(self):
        self.cam.read.return_value = make_frame(jpeg=b"\xff\xd8abc")
        target = self.folder / "shots"
        code, out, err = self._run("--size", "1280x720", "--out", str(target))
        self.assertEqual(code, 0, err)
        self.assertEqual((target / "capture-1.jpg").read_bytes(), b"\xff\xd8abc")
        self.assertEqual(json.loads(out)["frames"][0]["saved"], "capture-1.jpg")
        # 既有目标拒绝覆盖：原内容分毫不动
        code, out, err = self._run("--size", "1280x720", "--out", str(target))
        self.assertEqual(code, 1)
        self.assertEqual((target / "capture-1.jpg").read_bytes(), b"\xff\xd8abc")

    def test_failed_run_cleans_partial_out(self):
        self.cam.read.side_effect = [make_frame(jpeg=b"\xff\xd8ok"), RuntimeError("boom")]
        target = self.folder / "shots"
        code, out, err = self._run("--size", "1280x720", "--repeat", "2", "--out", str(target))
        self.assertEqual(code, 1)
        self.assertFalse(target.exists())  # 本次产物整体清理，不留半成品

    def test_import_has_no_side_effects(self):
        # 无 maix、无设备、无网络的全新解释器里导入即成功：模块级零副作用
        root = Path(check_capture.__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             f"import sys; sys.path.insert(0, {str(root)!r}); import scripts.check_capture"],
            capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
