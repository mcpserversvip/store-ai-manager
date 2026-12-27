"""松果 CAM 六轴 IMU（ST LSM6DSOW）本地防搬动守护与俯拍稳拍交互模块。

设计原则：
1. 全部姿态角采用归一化单位重力向量夹角计算，100% 免疫驱动量程缩放差异，且自适应任意桌面支架角度；
2. 闭店物理防撬/防搬动（PatrolTamperGuard）：
   - 进入闭店值守时锁定静置姿态基准；
   - 过滤轻碰桌面的瞬时抖动（<0.45s 自动回落不误报）；
   - 持续倾角偏移 >= 15°（>= 0.5s）或持续剧烈搬动（角速度 >= 45°/s 持续 >= 0.45s）立即触发
     camera_moved 物理告警（落库 alerts + patrol_checks），并联动触发 MiniCPM-V-4.7 视觉复核；
3. 营业俯拍手势与稳拍提示（CaptureGestureGuard）：
   - 主页拿起设备向下俯倾对准桌面单据（相对立姿偏移 >= 42° 且镜头轴主导 |uz| >= 0.72，稳持 >= 0.55s）
     自动无缝切入【拍单/核账】取景页；返回主页后须恢复立姿（< 25°）才重新布防，避免误弹；
   - 拍单页实时输出平滑角速度与稳拍状态（<= 12°/s 为「已端稳·可拍」，否则提示「轻微晃动·请端稳」）；
4. 硬件读取失败或离线单测环境自动优雅降级，绝不影响主循环。
"""
from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

SHANGHAI = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class ImuSample:
    ax: float
    ay: float
    az: float
    gx: float
    gy: float
    gz: float
    ts: float

    @property
    def acc_norm(self) -> float:
        return math.sqrt(self.ax * self.ax + self.ay * self.ay + self.az * self.az)

    @property
    def gyro_dps(self) -> float:
        return math.sqrt(self.gx * self.gx + self.gy * self.gy + self.gz * self.gz)

    def unit_acc(self) -> Optional[tuple[float, float, float]]:
        n = self.acc_norm
        if n <= 1e-6 or math.isnan(n) or math.isinf(n):
            return None
        return (self.ax / n, self.ay / n, self.az / n)


def angle_between_deg(u1: tuple[float, float, float], u2: tuple[float, float, float]) -> float:
    dot = max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1] + u1[2] * u2[2]))
    return math.degrees(math.acos(dot))


class PatrolTamperGuard:
    """闭店值守六轴物理防搬动/防撬检测器（带放稳标定、瞬时抖动滤波与触发后静置自复位，防死循环轰炸）。"""

    def __init__(
        self,
        *,
        tilt_threshold_deg: float = 15.0,
        tilt_hold_sec: float = 0.50,
        shake_threshold_dps: float = 45.0,
        shake_hold_sec: float = 0.45,
        cooldown_sec: float = 15.0,
        arm_settle_sec: float = 1.5,
        rebaseline_rest_sec: float = 2.0,
        rest_gyro_dps: float = 12.0,
    ):
        self.tilt_threshold_deg = float(tilt_threshold_deg)
        self.tilt_hold_sec = float(tilt_hold_sec)
        self.shake_threshold_dps = float(shake_threshold_dps)
        self.shake_hold_sec = float(shake_hold_sec)
        self.cooldown_sec = float(cooldown_sec)
        self.arm_settle_sec = float(arm_settle_sec)
        self.rebaseline_rest_sec = float(rebaseline_rest_sec)
        self.rest_gyro_dps = float(rest_gyro_dps)

        self.armed: bool = False
        self.baseline: Optional[tuple[float, float, float]] = None
        self.last_tilt_deg: float = 0.0
        self.last_gyro_dps: float = 0.0
        self._tilt_since: Optional[float] = None
        self._shake_since: Optional[float] = None
        self._settle_since: Optional[float] = None
        self._rest_since: Optional[float] = None
        self._displaced: bool = False
        self._last_trigger_at: float = -1e9
        self.trigger_count: int = 0

    def arm(self, sample: Optional[ImuSample] = None) -> None:
        self.armed = True
        self.baseline = sample.unit_acc() if (sample is not None and sample.gyro_dps <= self.rest_gyro_dps) else None
        self.last_tilt_deg = 0.0
        self.last_gyro_dps = 0.0
        self._tilt_since = None
        self._shake_since = None
        self._settle_since = None
        self._rest_since = None
        self._displaced = False

    def disarm(self) -> None:
        self.armed = False
        self.baseline = None
        self._tilt_since = None
        self._shake_since = None
        self._settle_since = None
        self._rest_since = None
        self._displaced = False

    def update(self, sample: ImuSample) -> Optional[dict]:
        """喂入一帧六轴读数；仅在确认持续搬动/倾倒且未在冷却期时返回触发详情字典。

        防重复轰炸机制：
        - 进入值守未给静态基准时，须连续静置 >= arm_settle_sec 才锁基准（避免手拿点屏时锁歪）；
        - 触发一次倾角偏移告警后进入 displaced 锁存态：若设备静置在新角度不再移动，
          绝不每隔 cooldown_sec 无限连环报警；静置满 rebaseline_rest_sec 后自动以新姿态重新布防，
          仅当再次被搬动/倾斜或持续剧烈晃动时才发新告警。
        """
        if not self.armed:
            return None
        u = sample.unit_acc()
        if u is None:
            return None
        gyro = sample.gyro_dps
        self.last_gyro_dps = round(gyro, 1)

        if self.baseline is None:
            # 须连续静置 arm_settle_sec 才锁定静置基准，避免手拿点屏瞬间锁歪
            if gyro <= self.rest_gyro_dps:
                if self._settle_since is None:
                    self._settle_since = sample.ts
                elif (sample.ts - self._settle_since) >= self.arm_settle_sec:
                    self.baseline = u
                    self._settle_since = None
                    self.last_tilt_deg = 0.0
            else:
                self._settle_since = None
            return None

        tilt = angle_between_deg(u, self.baseline)
        self.last_tilt_deg = round(tilt, 1)

        # 触发偏移告警后：静止在新角度时不重复报倾角告警，待静置满 rebaseline_rest_sec 自动重锁新基准
        if self._displaced:
            if gyro <= self.rest_gyro_dps:
                if self._rest_since is None:
                    self._rest_since = sample.ts
                elif (sample.ts - self._rest_since) >= self.rebaseline_rest_sec:
                    self.baseline = u
                    self.last_tilt_deg = 0.0
                    self._displaced = False
                    self._rest_since = None
                    self._tilt_since = None
                    self._shake_since = None
                    return None
            else:
                self._rest_since = None

        # 持续倾角偏移检测（仅在未处于 displaced 锁存态时触发，过滤瞬时碰桌）
        if not self._displaced and tilt >= self.tilt_threshold_deg:
            if self._tilt_since is None:
                self._tilt_since = sample.ts
        else:
            self._tilt_since = None

        # 持续拿起/剧烈晃动检测
        if gyro >= self.shake_threshold_dps:
            if self._shake_since is None:
                self._shake_since = sample.ts
        else:
            self._shake_since = None

        reason = None
        if self._tilt_since is not None and (sample.ts - self._tilt_since) >= self.tilt_hold_sec:
            reason = f"设备姿态偏移 {tilt:.1f}°（疑似被移动或倾倒）"
        elif self._shake_since is not None and (sample.ts - self._shake_since) >= self.shake_hold_sec:
            reason = f"检测到持续搬动晃动（角速度 {gyro:.0f}°/s）"

        if reason and (sample.ts - self._last_trigger_at) >= self.cooldown_sec:
            self._last_trigger_at = sample.ts
            self.trigger_count += 1
            self._displaced = True
            self._rest_since = None
            self._tilt_since = None
            self._shake_since = None
            return {
                "type": "camera_moved",
                "tilt_deg": round(tilt, 1),
                "gyro_dps": round(gyro, 1),
                "detail": reason,
                "ts": sample.ts,
            }
        return None


class CaptureGestureGuard:
    """营业时段「俯拍自动切拍单」与「拍单防抖稳拍提示」状态机。"""

    def __init__(
        self,
        *,
        pitch_delta_deg: float = 42.0,
        min_z_dominance: float = 0.72,
        hold_sec: float = 0.55,
        rearm_below_deg: float = 25.0,
        steady_dps: float = 12.0,
        gesture_max_dps: float = 35.0,
        cooldown_sec: float = 4.0,
    ):
        self.pitch_delta_deg = float(pitch_delta_deg)
        self.min_z_dominance = float(min_z_dominance)
        self.hold_sec = float(hold_sec)
        self.rearm_below_deg = float(rearm_below_deg)
        self.steady_dps = float(steady_dps)
        self.gesture_max_dps = float(gesture_max_dps)
        self.cooldown_sec = float(cooldown_sec)

        self.upright_baseline: Optional[tuple[float, float, float]] = None
        self.gyro_ema: float = 0.0
        self.steady: bool = True
        self.tilt_from_upright: float = 0.0
        self._down_since: Optional[float] = None
        self._ready_to_trigger: bool = True
        self._last_trigger_at: float = -1e9

    def reset_cooldown(self, ts: float) -> None:
        self._last_trigger_at = ts
        self._down_since = None
        self._ready_to_trigger = False

    def update(self, sample: ImuSample, *, page: str) -> dict:
        """返回 {"steady": bool, "gyro_dps": float, "tilt_deg": float, "auto_open_receipt": bool}。"""
        u = sample.unit_acc()
        gyro = sample.gyro_dps
        self.gyro_ema = gyro if self.gyro_ema == 0.0 else (0.35 * gyro + 0.65 * self.gyro_ema)
        self.steady = self.gyro_ema <= self.steady_dps

        if u is None:
            return {
                "steady": self.steady,
                "gyro_dps": round(self.gyro_ema, 1),
                "tilt_deg": round(self.tilt_from_upright, 1),
                "auto_open_receipt": False,
            }

        # 主页首次静止且非平放（|uz| < 0.75）时自动标定支架立姿基准
        if self.upright_baseline is None and page == "home" and gyro <= 12.0 and abs(u[2]) < 0.75:
            self.upright_baseline = u

        auto_open = False
        if self.upright_baseline is not None:
            tilt = angle_between_deg(u, self.upright_baseline)
            self.tilt_from_upright = tilt

            if tilt < self.rearm_below_deg:
                self._ready_to_trigger = True
                self._down_since = None

            if (
                page == "home"
                and self._ready_to_trigger
                and (sample.ts - self._last_trigger_at) >= self.cooldown_sec
                and tilt >= self.pitch_delta_deg
                and abs(u[2]) >= self.min_z_dominance
                and gyro <= self.gesture_max_dps
            ):
                if self._down_since is None:
                    self._down_since = sample.ts
                elif (sample.ts - self._down_since) >= self.hold_sec:
                    auto_open = True
                    self._ready_to_trigger = False
                    self._last_trigger_at = sample.ts
                    self._down_since = None
            else:
                self._down_since = None

        return {
            "steady": self.steady,
            "gyro_dps": round(self.gyro_ema, 1),
            "tilt_deg": round(self.tilt_from_upright, 1),
            "auto_open_receipt": auto_open,
        }


def record_tamper_event(db_path: Path, detail: str, *, now: Optional[datetime] = None) -> dict:
    """将六轴防搬动告警落库到 alerts 与 patrol_checks（网页端只读巡检日志立即可见）。"""
    moment = now or datetime.now(SHANGHAI)
    ts_str = moment.isoformat(timespec="seconds")
    from src.modules.patrol import night_key
    night_str = night_key(moment)
    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS alerts(
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 ts TEXT NOT NULL, type TEXT NOT NULL, level TEXT,
                 detail TEXT, frame_path TEXT, notified INTEGER DEFAULT 0,
                 created_at TEXT DEFAULT (datetime('now','localtime'))
               )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS patrol_checks(
                 id INTEGER PRIMARY KEY,
                 ts TEXT NOT NULL, night TEXT NOT NULL, status TEXT NOT NULL,
                 detail TEXT NOT NULL, alert_id INTEGER UNIQUE REFERENCES alerts(id),
                 feishu TEXT NOT NULL DEFAULT 'off', voice TEXT NOT NULL DEFAULT 'off',
                 played_at TEXT
               )"""
        )
        cur = conn.execute(
            "INSERT INTO alerts(ts, type, level, detail, notified) VALUES (?, 'camera_moved', 'high', ?, 0)",
            (ts_str, detail),
        )
        alert_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO patrol_checks(ts, night, status, detail, alert_id, feishu, voice) VALUES (?, ?, 'alert', ?, ?, 'off', 'off')",
            (ts_str, night_str, f"[六轴防搬动] {detail}", alert_id),
        )
        conn.commit()
    return {"ok": True, "alert_id": alert_id, "ts": ts_str, "detail": detail}


class BoardImuReader:
    """MaixCAM2 / 松果 CAM 板载 ST LSM6DSOW 六轴 IMU 安全读取器（无硬件时静默降级）。"""

    def __init__(self) -> None:
        self._imu = None
        self.available: bool = False
        self.chip_name: str = "none"
        try:
            from maix import ext_dev

            self._imu = ext_dev.imu.IMU(
                "default",
                mode=ext_dev.imu.Mode.DUAL,
                acc_scale=ext_dev.imu.AccScale.ACC_SCALE_4G,
                acc_odr=ext_dev.imu.AccOdr.ACC_ODR_250,
                gyro_scale=ext_dev.imu.GyroScale.GYRO_SCALE_512DPS,
                gyro_odr=ext_dev.imu.GyroOdr.GYRO_ODR_250,
            )
            self.available = True
            self.chip_name = "LSM6DSOW"
        except Exception:
            self._imu = None
            self.available = False

    def read(self, *, ts: Optional[float] = None) -> Optional[ImuSample]:
        if not self.available or self._imu is None:
            return None
        try:
            d = self._imu.read_all(calib_gryo=False, radian=False)
            return ImuSample(
                ax=float(d.acc.x),
                ay=float(d.acc.y),
                az=float(d.acc.z),
                gx=float(d.gyro.x),
                gy=float(d.gyro.y),
                gz=float(d.gyro.z),
                ts=time.monotonic() if ts is None else float(ts),
            )
        except Exception:
            return None
