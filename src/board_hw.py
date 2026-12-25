#!/usr/bin/env python3
"""松果 CAM（MaixCAM2 / AX630C）板载外设驱动层：前置补光灯、实体按键、电量计。

全部硬件访问均做优雅降级与可注入依赖设计，开发机/无板端环境下可 100% 离线回归测试：
- FillLightController：前置补光灯（B25 / PWM6，1kHz 无级调光，三档关/柔光/强光 + 闭店告警频闪）；
- BatteryMonitor：CW2015 电池电量计（/sys/class/power_supply/cw2015-battery，低电提醒与充电状态）；
- PhysicalKeyWatcher：机身侧边实体按键（/dev/input/event0 / maix.key.Key，自动接管默认退出键为实体快门）。
"""
from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Callable, Optional


# ── 1. 前置补光灯（B25 / PWM6）──────────────────────────────────────
class _BoardPwm6Backend:
    """MaixCAM2 前置白光补光灯（B25 -> PWM6，与 A30 互斥，1kHz PWM 调光）。"""

    def __init__(self, freq: int = 1000) -> None:
        from maix import pinmap, pwm

        pinmap.set_pin_function("B25", "PWM6")
        self._pwm = pwm.PWM(6, freq=int(freq), duty=0, enable=True)

    def set_duty(self, duty: float) -> None:
        val = max(0.0, min(100.0, float(duty)))
        self._pwm.duty(val)

    def close(self) -> None:
        try:
            self._pwm.duty(0)
        except Exception:
            pass
        try:
            self._pwm.disable()
        except Exception:
            pass


class FillLightController:
    """前置补光灯状态与安全控制器：支持 关/柔光/强光 三档与非阻塞告警频闪。"""

    MODE_ORDER = ("off", "soft", "bright")
    MODE_DUTY = {
        "off": 0.0,
        "soft": 28.0,    # 柔光档：凌晨拍纸单提亮且不易反光过曝
        "bright": 85.0,  # 强光档：暗处远拍与高亮警示
    }
    MODE_LABEL = {
        "off": "补光:关",
        "soft": "补光:柔",
        "bright": "补光:亮",
    }

    def __init__(
        self,
        *,
        backend=None,
        auto_probe: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._lock = threading.Lock()
        self._sleep = sleep_fn
        self._backend = backend
        self.available: bool = backend is not None
        if self._backend is None and auto_probe:
            try:
                self._backend = _BoardPwm6Backend()
                self.available = True
            except Exception:
                self._backend = None
                self.available = False

        self.mode: str = "off"
        self._active: bool = False
        self._current_duty: float = 0.0
        self._strobe_stop = threading.Event()
        self._strobe_thread: Optional[threading.Thread] = None

    @property
    def current_duty(self) -> float:
        with self._lock:
            return self._current_duty

    @property
    def label(self) -> str:
        return self.MODE_LABEL.get(self.mode, "补光:关")

    def _apply_duty_locked(self, duty: float) -> None:
        clamped = max(0.0, min(100.0, float(duty)))
        if self._backend is not None:
            try:
                self._backend.set_duty(clamped)
            except Exception:
                pass
        self._current_duty = clamped

    def set_mode(self, mode: str) -> str:
        if mode not in self.MODE_DUTY:
            raise ValueError(f"不支持的补光档位：{mode}")
        with self._lock:
            self.mode = mode
            if self._active and not self._is_strobing_locked():
                self._apply_duty_locked(self.MODE_DUTY[self.mode])
            return self.mode

    def cycle_mode(self) -> str:
        with self._lock:
            idx = self.MODE_ORDER.index(self.mode)
            self.mode = self.MODE_ORDER[(idx + 1) % len(self.MODE_ORDER)]
            if self._active and not self._is_strobing_locked():
                self._apply_duty_locked(self.MODE_DUTY[self.mode])
            return self.mode

    def set_active(self, active: bool) -> None:
        """进入拍单取景时开启所选档位，离开取景或拍照锁存后立即熄灭省电防眩光。"""
        with self._lock:
            want = bool(active)
            if want == self._active and not self._is_strobing_locked():
                return
            self._active = want
            if not self._is_strobing_locked():
                self._apply_duty_locked(self.MODE_DUTY[self.mode] if self._active else 0.0)

    def set_capture_light(self, on: bool, *, duty: float = 55.0) -> None:
        """告警高清抓拍瞬间临时补光（非频闪时生效，拍完自动恢复原档位，避免暗光抓拍全黑）。"""
        if not self.available:
            return
        with self._lock:
            if self._is_strobing_locked():
                return
            if on:
                self._apply_duty_locked(duty)
            else:
                target = self.MODE_DUTY[self.mode] if self._active else 0.0
                self._apply_duty_locked(target)

    def _is_strobing_locked(self) -> bool:
        return self._strobe_thread is not None and self._strobe_thread.is_alive()

    def trigger_alert_strobe(
        self,
        *,
        pulses: int = 6,
        on_sec: float = 0.14,
        off_sec: float = 0.12,
        duty: float = 95.0,
    ) -> bool:
        """闭店闯入或防搬动告警时异步高频频闪警示，结束后自动恢复原状态。"""
        if not self.available:
            return False
        self.stop_strobe()
        self._strobe_stop.clear()

        def _worker() -> None:
            try:
                for _ in range(max(1, int(pulses))):
                    if self._strobe_stop.is_set():
                        break
                    with self._lock:
                        self._apply_duty_locked(duty)
                    if self._strobe_stop.wait(on_sec):
                        break
                    with self._lock:
                        self._apply_duty_locked(0.0)
                    if self._strobe_stop.wait(off_sec):
                        break
            finally:
                with self._lock:
                    target = self.MODE_DUTY[self.mode] if self._active else 0.0
                    self._apply_duty_locked(target)

        t = threading.Thread(target=_worker, name="pineakeeper-strobe", daemon=True)
        with self._lock:
            self._strobe_thread = t
        t.start()
        return True

    def stop_strobe(self) -> None:
        self._strobe_stop.set()
        with self._lock:
            t = self._strobe_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        with self._lock:
            self._strobe_thread = None
            target = self.MODE_DUTY[self.mode] if self._active else 0.0
            self._apply_duty_locked(target)

    def status(self) -> dict:
        with self._lock:
            return {
                "available": self.available,
                "mode": self.mode,
                "label": self.MODE_LABEL.get(self.mode, "补光:关"),
                "active": self._active,
                "duty": round(self._current_duty, 1),
            }

    def close(self) -> None:
        self.stop_strobe()
        with self._lock:
            self._active = False
            self._apply_duty_locked(0.0)
            if self._backend is not None:
                try:
                    self._backend.close()
                except Exception:
                    pass
                self._backend = None


# ── 2. 电池电量计（CW2015 sysfs）────────────────────────────────────
DEFAULT_BATTERY_SYSFS = Path("/sys/class/power_supply/cw2015-battery")


class BatteryMonitor:
    """读取松果 CAM 板载 CW2015 电池电量计，带 10 秒缓存与低电告警判定。"""

    def __init__(
        self,
        sysfs_dir: Path = DEFAULT_BATTERY_SYSFS,
        *,
        min_interval_sec: float = 10.0,
        low_threshold: int = 20,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sysfs_dir = Path(sysfs_dir)
        self.min_interval_sec = float(min_interval_sec)
        self.low_threshold = int(low_threshold)
        self._clock = clock
        self._last_read_at: float = -1e9
        self._cached: dict = {
            "available": False,
            "percent": None,
            "charging": False,
            "status": "unknown",
            "voltage_v": None,
            "low": False,
        }

    def _read_text(self, name: str) -> Optional[str]:
        p = self.sysfs_dir / name
        if not p.is_file():
            return None
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            return None

    def read(self, *, force: bool = False) -> dict:
        now = self._clock()
        if not force and (now - self._last_read_at) < self.min_interval_sec:
            return dict(self._cached)
        self._last_read_at = now

        cap_raw = self._read_text("capacity")
        if cap_raw is None:
            self._cached = {
                "available": False,
                "percent": None,
                "charging": False,
                "status": "unknown",
                "voltage_v": None,
                "low": False,
            }
            return dict(self._cached)

        try:
            pct = max(0, min(100, int(cap_raw)))
        except ValueError:
            pct = None

        st_raw = self._read_text("status") or "Unknown"
        charging = st_raw.lower() in ("charging", "full")

        volt_raw = self._read_text("voltage_now")
        voltage_v = None
        if volt_raw is not None:
            try:
                v_num = float(volt_raw)
                voltage_v = round(v_num / 1_000_000.0 if v_num > 1000.0 else v_num, 2)
            except ValueError:
                voltage_v = None

        low = pct is not None and pct <= self.low_threshold and not charging
        self._cached = {
            "available": pct is not None,
            "percent": pct,
            "charging": charging,
            "status": st_raw,
            "voltage_v": voltage_v,
            "low": low,
        }
        return dict(self._cached)


# ── 3. 机身物理功能按键（/dev/input/event0 / maix.key.Key）──────────
class PhysicalKeyWatcher:
    """接管机身侧边物理按键（自动移除 MaixPy 默认退出监听），转为非阻塞快门/快捷事件队列。"""

    def __init__(
        self,
        *,
        auto_probe: bool = True,
        debounce_sec: float = 0.35,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.debounce_sec = float(debounce_sec)
        self._clock = clock
        self._queue: queue.Queue[str] = queue.Queue(maxsize=8)
        self._last_at: float = -10.0
        self._key_obj = None
        self._pressed_state: int = 1
        self._long_state: int = 2
        self.available: bool = False

        if auto_probe:
            try:
                from maix import key as maix_key

                self._pressed_state = int(maix_key.State.KEY_PRESSED)
                self._long_state = int(maix_key.State.KEY_LONG_PRESSED)
                # 无回调轮询模式：自动移除 MaixPy 默认退出监听，避免回调线程与 close() 竞争 epoll
                self._key_obj = maix_key.Key()
                self.available = bool(self._key_obj.is_opened())
            except Exception:
                self._key_obj = None
                self.available = False

    def push_event(self, kind: str = "short") -> bool:
        """写入带防抖的物理按键事件（也可供离线单测直接注入）。"""
        now = self._clock()
        if (now - self._last_at) < self.debounce_sec:
            return False
        self._last_at = now
        while self._queue.full():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._queue.put_nowait(kind)
            return True
        except queue.Full:
            return False

    def poll(self) -> Optional[str]:
        if self._key_obj is not None:
            try:
                code, state = self._key_obj.read()
                if int(code) != 0:
                    st = int(state)
                    if st == self._pressed_state:
                        self.push_event("short")
                    elif st == self._long_state:
                        self.push_event("long")
            except Exception:
                pass
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def close(self) -> None:
        if self._key_obj is not None:
            try:
                self._key_obj.close()
            except Exception:
                pass
            self._key_obj = None
            self.available = False
