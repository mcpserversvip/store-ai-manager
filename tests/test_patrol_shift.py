"""X04 闭店自主值守与优雅退出回归：注入时钟跨夜 135 点、04:45 交还、异常不中断、跨重启去重及全部反例。

纯离线、注入时钟与假模型、临时数据库与临时锁文件；不触真机、不改开机启动、不联网。
"""
import json
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts import patrol_shift
from src.camera import CameraBusy
from src.clients import minicpm

TZ = ZoneInfo("Asia/Shanghai")


class FakeClock:
    """可控注入时钟：推进时间不真实等待，支持模拟时间跳变与长任务耗时。"""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)

    def jump(self, delta: timedelta) -> None:
        self.now = self.now + delta


class PatrolShiftTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db_path = self.folder / "patrol_shift.db"
        self.lock_path = self.folder / "shift.lock"
        self._frame_seq = 0

    def _new_frame(self) -> str:
        self._frame_seq += 1
        p = self.folder / f"f{self._frame_seq}.jpg"
        p.write_bytes(b"fake-jpeg")
        return str(p)

    def _clear_resp(self, *_a, **_kw):
        return json.dumps({"person_in_zone": False, "evidence": "空场"})

    def _person_resp(self, *_a, **_kw):
        return json.dumps({"person_in_zone": True, "evidence": "入口有人"})

    def test_acceptance_overnight_1729_to_0446_135_samples_and_handover(self):
        # 验收：模拟 17:29 至次日 04:46；17:30 起每 5 分钟一次，无阻塞 135 个抽样点，04:45 交回相机
        clock = FakeClock(datetime(2026, 12, 23, 17, 29, 0, tzinfo=TZ))
        until = datetime(2026, 12, 24, 4, 46, 0, tzinfo=TZ)
        sample_times = []

        def capture_factory(ts):
            sample_times.append(ts)
            return self._new_frame

        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp) as vision:
            summary = patrol_shift.run_shift(
                capture_factory,
                db_path=self.db_path,
                clock=clock,
                sleep_fn=clock.sleep,
                lock_path=self.lock_path,
                until=until,
            )

        self.assertTrue(summary["simulated_clock"])  # 绝不将离线时钟算作真实值守
        self.assertEqual(summary["sampled_count"], 135)
        self.assertEqual(len(sample_times), 135)
        self.assertEqual(sample_times[0], datetime(2026, 12, 23, 17, 30, 0, tzinfo=TZ))
        self.assertEqual(sample_times[-1], datetime(2026, 12, 24, 4, 40, 0, tzinfo=TZ))
        self.assertEqual(summary["suppressed_count"], 1)  # 17:29 营业抑制
        self.assertTrue(summary["camera_handed_back"])
        self.assertEqual(summary["exit_reason"], "shift_end_handover")
        self.assertEqual(vision.call_count, 135)
        self.assertFalse(self.lock_path.exists())  # 退出无锁残留

    def test_model_exception_does_not_abort_subsequent_cycles(self):
        # 验收：模型异常不中断后续，继续完成余下抽样点
        clock = FakeClock(datetime(2026, 12, 23, 17, 30, 0, tzinfo=TZ))
        calls = [0]

        def flaky_vision(*_a, **_kw):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("模拟网络超时")
            return self._clear_resp()

        with patch.object(minicpm, "ask_vision", side_effect=flaky_vision):
            summary = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=clock,
                sleep_fn=clock.sleep,
                lock_path=self.lock_path,
                max_ticks=4,
            )

        self.assertEqual(summary["sampled_count"], 4)
        statuses = [e["status"] for e in summary["events"] if e["action"] == "check_once"]
        self.assertEqual(statuses, ["clear", "unknown", "clear", "clear"])
        self.assertFalse(self.lock_path.exists())

    def test_ongoing_event_deduplicated_across_restart(self):
        # 验收：持续事件跨重启去重（进程 1 触发 alert 后退出，进程 2 同库重启仅记 ongoing，alerts 仍 1 条）
        clock1 = FakeClock(datetime(2026, 12, 23, 20, 0, 0, tzinfo=TZ))
        with patch.object(minicpm, "ask_vision", side_effect=self._person_resp):
            s1 = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=clock1,
                sleep_fn=clock1.sleep,
                lock_path=self.lock_path,
                max_ticks=1,
            )
        self.assertEqual(s1["events"][0]["status"], "alert")
        self.assertFalse(self.lock_path.exists())

        # 模拟重启：新值守实例接管同库继续 20:05 采样
        clock2 = FakeClock(datetime(2026, 12, 23, 20, 5, 0, tzinfo=TZ))
        with patch.object(minicpm, "ask_vision", side_effect=self._person_resp):
            s2 = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=clock2,
                sleep_fn=clock2.sleep,
                lock_path=self.lock_path,
                max_ticks=1,
            )
        self.assertEqual(s2["events"][0]["status"], "ongoing")

        conn = sqlite3.connect(self.db_path)
        self.addCleanup(conn.close)
        alerts = conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        checks = [r[0] for r in conn.execute("SELECT status FROM patrol_checks ORDER BY id").fetchall()]
        self.assertEqual(alerts, 1)
        self.assertEqual(checks, ["alert", "ongoing"])

    def test_business_hours_zero_camera_and_model_calls(self):
        # 反例：营业时段全程抑制，相机与模型调用均为 0
        clock = FakeClock(datetime(2026, 12, 23, 10, 0, 0, tzinfo=TZ))
        until = datetime(2026, 12, 23, 16, 0, 0, tzinfo=TZ)
        captured = [0]

        def cap_factory(_ts):
            captured[0] += 1
            return self._new_frame

        with patch.object(minicpm, "ask_vision", side_effect=AssertionError("营业时段禁止调用模型")):
            summary = patrol_shift.run_shift(
                cap_factory,
                db_path=self.db_path,
                clock=clock,
                sleep_fn=clock.sleep,
                lock_path=self.lock_path,
                until=until,
            )
        self.assertEqual(captured[0], 0)
        self.assertEqual(summary["sampled_count"], 0)
        self.assertEqual(summary["suppressed_count"], 1)
        self.assertEqual(summary["exit_reason"], "until_reached")

    def test_camera_busy_defers_and_duplicate_launch_rejected(self):
        # 反例：相机占用忙碌延期且不崩溃；程序重复启动被单实例锁拒绝且不破坏原锁
        clock = FakeClock(datetime(2026, 12, 23, 19, 0, 0, tzinfo=TZ))
        busy_flags = iter([True, False, False])

        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp) as vision:
            summary = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=clock,
                sleep_fn=clock.sleep,
                lock_path=self.lock_path,
                camera_busy_check=lambda: next(busy_flags, False),
                max_ticks=3,
            )
        self.assertEqual(summary["deferred_busy_count"], 1)
        self.assertEqual(summary["sampled_count"], 2)
        self.assertEqual(vision.call_count, 2)

        # 另一情况：capture 本身抛 CameraBusy 也算忙碌延期
        clock_b = FakeClock(datetime(2026, 12, 23, 19, 30, 0, tzinfo=TZ))

        def busy_cap(_ts):
            def _raise():
                raise CameraBusy("外设占用")
            return _raise

        summary_b = patrol_shift.run_shift(
            busy_cap, db_path=self.db_path, clock=clock_b, sleep_fn=clock_b.sleep,
            lock_path=self.lock_path, max_ticks=1,
        )
        self.assertEqual(summary_b["deferred_busy_count"], 1)
        self.assertEqual(summary_b["sampled_count"], 0)

        # 程序重复启动拒绝：已有锁时启动第二个实例抛 ShiftAlreadyRunning 且保留原锁
        with patrol_shift.instance_lock(self.lock_path):
            original_token = self.lock_path.read_text(encoding="utf-8")
            with self.assertRaises(patrol_shift.ShiftAlreadyRunning):
                patrol_shift.run_shift(
                    lambda _ts: self._new_frame,
                    db_path=self.db_path,
                    clock=clock,
                    sleep_fn=clock.sleep,
                    lock_path=self.lock_path,
                    max_ticks=1,
                )
            self.assertEqual(self.lock_path.read_text(encoding="utf-8"), original_token)
        self.assertFalse(self.lock_path.exists())

    def test_clock_jump_does_not_burst_and_graceful_stop_and_prescreen(self):
        # 反例：时间跳变不补发一串请求；预筛独立开关生效；优雅退出无残留
        clock = FakeClock(datetime(2026, 12, 23, 21, 0, 0, tzinfo=TZ))
        jumped = [False]

        def jump_sleep(seconds: float):
            clock.sleep(seconds)
            if not jumped[0]:
                jumped[0] = True
                clock.jump(timedelta(minutes=30))  # 突然跳变 30 分钟（错过 6 个周期）

        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp) as vision:
            summary = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=clock,
                sleep_fn=jump_sleep,
                lock_path=self.lock_path,
                max_ticks=3,
            )
        # 3 轮只发 3 次巡检，绝不因 30 分钟跳变补发 6 次
        self.assertEqual(vision.call_count, 3)
        self.assertEqual(summary["sampled_count"], 3)
        self.assertGreaterEqual(summary["skipped_cycles"], 6)

        # 预筛开关：默认关闭时 prescreen 不生效；开启时返回 False 跳过模型调用
        clock_p = FakeClock(datetime(2026, 12, 23, 22, 0, 0, tzinfo=TZ))
        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp) as vision:
            s_off = patrol_shift.run_shift(
                lambda _ts: self._new_frame, db_path=self.db_path, clock=clock_p,
                sleep_fn=clock_p.sleep, lock_path=self.lock_path,
                prescreen=lambda _t: False, prescreen_enabled=False, max_ticks=1,
            )
            self.assertEqual(s_off["sampled_count"], 1)
            self.assertEqual(s_off["prescreen_skipped_count"], 0)
            s_on = patrol_shift.run_shift(
                lambda _ts: self._new_frame, db_path=self.db_path, clock=clock_p,
                sleep_fn=clock_p.sleep, lock_path=self.lock_path,
                prescreen=lambda _t: False, prescreen_enabled=True, max_ticks=2,
            )
            self.assertEqual(s_on["prescreen_skipped_count"], 2)
            self.assertEqual(vision.call_count, 1)  # 仅首次关闭预筛时调用

        # 优雅退出：stop_event 触发立即停止，无锁残留
        stopper = threading.Event()
        clock_s = FakeClock(datetime(2026, 12, 23, 23, 0, 0, tzinfo=TZ))

        def stop_during_sleep(_sec):
            stopper.set()

        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp):
            s_stop = patrol_shift.run_shift(
                lambda _ts: self._new_frame, db_path=self.db_path, clock=clock_s,
                sleep_fn=stop_during_sleep, stop_event=stopper, lock_path=self.lock_path,
            )
        self.assertEqual(s_stop["exit_reason"], "stopped")
        self.assertEqual(s_stop["sampled_count"], 1)
        self.assertFalse(self.lock_path.exists())

    def test_default_sleeper_unblocks_promptly_on_stop_event(self):
        # 返工回归：默认 sleep_fn=None（真实等待）在长休眠期间收到 stop_event 须立即优雅退出且无锁残留
        stopper = threading.Event()
        result = {}
        daytime = datetime(2026, 12, 23, 10, 0, 0, tzinfo=TZ)

        def _worker():
            result["out"] = patrol_shift.run_shift(
                lambda _ts: self._new_frame,
                db_path=self.db_path,
                clock=lambda: daytime,
                sleep_fn=None,
                stop_event=stopper,
                lock_path=self.lock_path,
            )

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while not self.lock_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.lock_path.exists())
        t0 = time.monotonic()
        stopper.set()
        t.join(timeout=1.5)
        elapsed = time.monotonic() - t0
        self.assertFalse(t.is_alive(), "默认休眠未响应 stop_event 及时退出")
        self.assertLess(elapsed, 0.8)
        self.assertEqual(result["out"]["exit_reason"], "stopped")
        self.assertFalse(self.lock_path.exists())

    def test_real_subprocess_sigint_and_sigterm_exit_promptly_without_lock_residue(self):
        # 返工回归：独立前台子进程在休眠期间收到 SIGINT / SIGTERM 须迅速退出并自动清除单实例锁
        script = Path(__file__).resolve().parents[1] / "scripts" / "patrol_shift.py"
        for sig in (signal.SIGINT, signal.SIGTERM):
            lock = self.folder / f"sub_{sig.name}.lock"
            proc = subprocess.Popen(
                [sys.executable, "-B", str(script), "--db", str(self.db_path), "--lock", str(lock)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 3.0
                while not lock.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if proc.poll() is not None:
                    self.fail(f"子进程提前退出: {proc.stderr.read()}")
                self.assertTrue(lock.exists(), "单实例锁未创建")
                t0 = time.monotonic()
                proc.send_signal(sig)
                out, err = proc.communicate(timeout=2.0)
                elapsed = time.monotonic() - t0
                self.assertEqual(proc.returncode, 0, f"{sig.name} 退出码异常: {err}")
                self.assertLess(elapsed, 1.5, f"{sig.name} 退出过慢: {elapsed:.2f}s")
                self.assertFalse(lock.exists(), f"{sig.name} 退出后锁文件残留")
                payload = json.loads(out)
                self.assertEqual(payload["exit_reason"], "stopped")
                self.assertFalse(payload["simulated_clock"])
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

    def test_backward_clock_jump_does_not_sample_early(self):
        # 返工回归：休眠期间时钟回拨（current < next_slot）须继续等待，不提前采样
        clock = FakeClock(datetime(2026, 12, 23, 18, 0, 0, tzinfo=TZ))
        sample_times = []
        rewound = [False]

        def rewind_sleep(seconds: float):
            if not rewound[0]:
                rewound[0] = True
                clock.jump(timedelta(minutes=-3))  # 模拟时钟回拨 3 分钟
            else:
                clock.sleep(seconds)

        def cap_factory(ts):
            sample_times.append(ts)
            return self._new_frame

        with patch.object(minicpm, "ask_vision", side_effect=self._clear_resp):
            patrol_shift.run_shift(
                cap_factory, db_path=self.db_path, clock=clock, sleep_fn=rewind_sleep,
                lock_path=self.lock_path, max_ticks=2,
            )
        self.assertEqual(sample_times, [
            datetime(2026, 12, 23, 18, 0, 0, tzinfo=TZ),
            datetime(2026, 12, 23, 18, 5, 0, tzinfo=TZ),
        ])


if __name__ == "__main__":
    unittest.main()
