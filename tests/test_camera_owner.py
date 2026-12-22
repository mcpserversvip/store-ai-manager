"""C03 相机互斥与授权上下文回归：峰值打开数 1、标记所有权核验、成对清理、线程隔离。

只用临时目录、假 maix 模块与假相机对象，不触真实硬件、不出网。
"""
import os
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from src import camera


class OwnerTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self._start(patch.object(camera, "_BUSY", self.folder / "run" / "busy"))
        (self.folder / "run").mkdir()
        self.fake = Mock()
        self._start(patch.dict(sys.modules, {"maix": self.fake}))
        self.state = {"open": 0, "peak": 0, "close": 0}
        self._install_camera()

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _install_camera(self, factory_error=None):
        """假相机：计数瞬时打开与峰值，close 时递减。"""
        state = self.state

        def factory(width, height):
            if factory_error is not None:
                raise factory_error

            def close():
                state["close"] += 1
                state["open"] -= 1

            cam = Mock()
            cam.read.return_value = Mock(width=width, height=height)
            cam.close.side_effect = close
            state["open"] += 1
            state["peak"] = max(state["peak"], state["open"])
            return cam

        self.fake.camera.Camera.side_effect = factory

    def marker_path(self):
        return self.folder / "run" / "busy"

    def test_peak_open_count_one_under_two_thread_contention(self):
        # 验收：两线程并抢 → 峰值打开数 1、串行化、都完成且清理
        results, errors = [], []
        barrier = threading.Barrier(2)

        def worker(hold):
            try:
                barrier.wait(timeout=5)
                with camera.camera_session(1280, 720) as cam:
                    frame = cam.read()
                    if frame is None:
                        raise RuntimeError("空帧")
                    time.sleep(hold)
                    results.append(True)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(0.05,)),
                   threading.Thread(target=worker, args=(0.0,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(self.state["peak"], 1)    # 峰值打开数 1
        self.assertEqual(self.state["close"], 2)   # 每会话各关一次
        self.assertEqual(self.state["open"], 0)
        self.assertFalse(self.marker_path().exists())  # 标记清理

    def test_every_existing_marker_refused_untouched(self):
        # 验收/反例：同应用audio、视频占用、其他进程、空标记、陈旧标记、PID相同——一律忙，不接管不删
        cases = {
            "": "空标记",
            "audio:4242": "原厂/其他格式",   # 同应用 audio 占用
            "video:4242": "原厂/其他格式",   # 视频占用
            "other-app": "原厂/其他格式",
            "4242": "进程 4242 占用",        # 其他进程
            "999999": "进程 999999 占用",    # 陈旧标记（不做存活探测，一律分时）
            str(os.getpid()): "自身 PID 残留",  # PID 相等不足以准入
        }
        for content, reason in cases.items():
            with self.subTest(content=content):
                self.marker_path().write_text(content, encoding="ascii")
                with self.assertRaises(camera.CameraBusy) as ctx:
                    with camera.camera_session(1280, 720):
                        self.fail("占用时不应进入会话")
                self.assertIn(reason, str(ctx.exception))
                self.assertEqual(self.marker_path().read_text(encoding="ascii"), content)
        self.fake.camera.Camera.assert_not_called()  # 相机从未构造

    def test_authorization_context_lifecycle_and_isolation(self):
        # 验收：进程内授权上下文——显式建立、嵌套拒绝、线程隔离、上下文中相机可用
        self.assertIsNone(camera.grant_instance())
        with camera.authorize("zaoshi-launcher"):
            self.assertEqual(camera.grant_instance(), "zaoshi-launcher")
            with camera.camera_session(1280, 720) as cam:
                self.assertIsNotNone(cam.read())
            self.assertEqual(self.state["peak"], 1)
        self.assertIsNone(camera.grant_instance())  # 退出即清理
        with camera.authorize("a"):
            with self.assertRaises(ValueError):  # 嵌套或重复授权拒绝
                with camera.authorize("b"):
                    pass
        for bad in ("", "   ", None, 123, "x" * 65):  # 不接受任何 bypass 参数
            with self.assertRaises(ValueError):
                with camera.authorize(bad):
                    pass
        seen = []
        with camera.authorize("main-instance"):
            t = threading.Thread(target=lambda: seen.append(camera.grant_instance()))
            t.start()
            t.join()
        self.assertEqual(seen, [None])  # 线程隔离：他线程看不到授权

    def test_body_exception_releases_camera_marker_and_lock(self):
        # 验收：异常清理成对——关闭、自有标记清理、锁释放
        with self.assertRaises(RuntimeError):
            with camera.camera_session(1280, 720) as cam:
                cam.read()
                raise RuntimeError("识别失败")
        self.assertEqual(self.state["close"], 1)       # 异常路径也关闭
        self.assertFalse(self.marker_path().exists())  # 自有标记清理
        self.assertEqual(self.state["open"], 0)
        with camera.camera_session(640, 480):  # 锁已释放：后续会话仍可用
            pass
        self.assertEqual(self.state["close"], 2)

    def test_marker_replaced_during_session_is_not_deleted(self):
        # 反例：持有者被替换——退出清理只删自己的标记，新持有者标记原样保留
        with camera.camera_session(1280, 720) as cam:
            cam.read()
            self.marker_path().write_text("7777", encoding="ascii")  # 会话中途被替换
        self.assertEqual(self.marker_path().read_text(encoding="ascii"), "7777")  # 新持有者保留
        with self.assertRaises(camera.CameraBusy):  # 后续请求按新持有者返回忙
            with camera.camera_session(1280, 720):
                pass

    def test_missing_run_directory_proceeds_without_marker(self):
        # run 目录不存在：无标记机制，会话照常（保留原 mark 语义）
        self._start(patch.object(camera, "_BUSY", self.folder / "nope" / "busy"))
        with camera.camera_session(1280, 720) as cam:
            self.assertIsNotNone(cam.read())
        self.assertEqual(self.state["close"], 1)

    def test_camera_construction_failure_cleans_marker_and_lock(self):
        # 打开失败：标记清理、锁释放、异常原样传播
        self._install_camera(factory_error=OSError("设备底层错误"))
        with self.assertRaises(OSError):
            with camera.camera_session(1280, 720):
                self.fail("构造失败不应进入会话")
        self.assertFalse(self.marker_path().exists())
        self.assertEqual(self.state["open"], 0)
        self._install_camera()  # 锁已释放：后续正常会话仍可用
        with camera.camera_session(1280, 720):
            pass
        self.assertEqual(self.state["close"], 1)

    def test_camera_busy_caught_by_attendance_degradation_tuple(self):
        # C03 返工修复回归：CameraBusy 必须与原裸 FileExistsError 一样可被同一 except 元组捕获——
        # attendance.py punch() 的 except (ImportError, OSError, RuntimeError, AttributeError, ValueError)
        # 照旧降级为 presence_unknown，不让异常穿透成 CLI traceback（复核探针发现旧声明不成立）
        self.assertTrue(issubclass(camera.CameraBusy, OSError))
        self.marker_path().write_text("audio:4242", encoding="ascii")  # 同应用 audio 占用
        degraded = False
        try:
            with camera.camera_session(640, 480):
                self.fail("占用时不应进入会话")
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
            degraded = True  # 与 attendance punch() 的降级路径一致
        self.assertTrue(degraded)
        self.assertEqual(self.marker_path().read_text(encoding="ascii"), "audio:4242")
        self.assertEqual(self.state["open"], 0)  # 相机从未构造

    def test_open_warmup_capture_close_pairing(self):
        # 验收：打开、预热、取帧、关闭成对（预热两帧后才轮到会话取帧）
        with camera.camera_session(1280, 720) as cam:
            frame = cam.read()
            self.assertIsNotNone(frame)
        self.assertEqual(cam.read.call_count, 3)  # 预热 ×2 + 取帧 ×1
        self.assertEqual(cam.close.call_count, 1)
        self.assertEqual(self.state["peak"], 1)


if __name__ == "__main__":
    unittest.main()
