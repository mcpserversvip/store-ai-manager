#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）核心状态机、布局几何与声光触控反馈层。

完全脱离 MaixPy 硬件依赖，可在开发机与板端无屏环境下完整回归测试。
核心契约（见 docs/执行计划/接口与真值.md §7）：
- 640x480 小屏触控优化：大按钮热区、按下即刻高亮、180ms 触点涟漪圆环、顶部状态回执；
- 本地短促触控音效（tap/confirm/shutter/error）：语音空闲时异步播放 plughw:0,1，
  O5 语音在线占用单子设备声卡时自动跳过播放、绝不强抢声卡或阻塞界面；
- 严格复用已验业务模块（attendance / receipt_flow / patrol / store_tools / reservations），
  语音工具永不越权直写正式记录，一切正式写库必须由本机屏上显式点按触发；
- 预留 --enable-stock 开关，未开启时隐藏货位/留货未验入口，后续备齐箱子/袋装一键点亮。
"""
from __future__ import annotations

import math
import os
import queue
import sqlite3
import struct
import subprocess
import threading
import time
import wave
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import yaml

ROOT = Path(__file__).resolve().parents[1]
SHANGHAI = timezone(timedelta(hours=8))

SCREEN_W = 640
SCREEN_H = 480

# 颜色主题（深海蓝商业控制台 + 高对比状态色，适配 2.8 寸小屏强光可读）
C_BG = (14, 20, 30)
C_HEADER = (22, 34, 52)
C_CARD = (26, 39, 58)
C_CARD_BORDER = (58, 82, 114)
C_WHITE = (248, 251, 255)
C_MUTED = (165, 184, 208)
C_BLUE = (36, 116, 214)
C_BLUE_HI = (78, 158, 255)
C_GREEN = (26, 152, 92)
C_GREEN_HI = (68, 208, 138)
C_AMBER = (206, 134, 24)
C_AMBER_HI = (248, 178, 56)
C_RED = (194, 56, 62)
C_RED_HI = (242, 98, 102)
C_PURPLE = (112, 74, 188)
C_PURPLE_HI = (154, 112, 232)
C_SLATE = (64, 78, 98)
C_SLATE_HI = (104, 122, 148)
C_CYAN = (46, 198, 236)


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    def contains(self, px: int, py: int) -> bool:
        if type(px) is bool or type(py) is bool:
            return False
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


@dataclass
class Button:
    id: str
    label: str
    rect: Rect
    color: tuple[int, int, int]
    hi_color: tuple[int, int, int]
    sublabel: str = ""
    enabled: bool = True
    tone: str = "tap"
    hit_rect: Optional[Rect] = None


@dataclass
class VisualRipple:
    x: int
    y: int
    created_at: float
    color: tuple[int, int, int]
    duration: float = 0.22
    hit: bool = True

    def progress(self, now: float) -> Optional[float]:
        dt = now - self.created_at
        if dt < 0 or dt >= self.duration:
            return None
        return dt / self.duration


def _write_tone_wav(path: Path, segments: list[tuple[float, float, float]], sr: int = 48000) -> None:
    """用纯标准库合成短促触控提示音（48kHz 16-bit 立体声，匹配 Axera Audio plughw:0,1）。"""
    frames = bytearray()
    for freq, dur, amp in segments:
        count = max(1, int(sr * dur))
        for i in range(count):
            # 平滑包络消除爆音（淡入淡出）
            env = math.sin(math.pi * i / count)
            if freq <= 0:
                sample = 0
            elif freq < 0:
                # 轻快门质感（伪随机衰减脉冲）
                noise = math.sin(i * 12.9898) * 43758.5453
                noise = (noise - math.floor(noise)) * 2.0 - 1.0
                sample = int(amp * 32767 * (1.0 - i / count) ** 2 * noise)
            else:
                sample = int(amp * 32767 * env * math.sin(2.0 * math.pi * freq * i / sr))
            sample = max(-32767, min(32767, sample))
            frames += struct.pack("<hh", sample, sample)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames)


class TactileAudio:
    """非阻塞本地触控音效播放器。

    - 支持四种提示音：tap（清脆点选）、confirm（双音上扬成功）、shutter（轻快门）、error（低沉双顿拦截）。
    - 当 is_voice_active() 为 True（O5 语音占用单子设备 plughw:0,1）时立即跳过，绝不争抢声卡。
    - 播放异常或 Device busy 时静默降级，绝不中断 UI 主循环。
    """

    TONE_SPECS = {
        "tap": [(1180.0, 0.032, 0.28)],
        "confirm": [(880.0, 0.042, 0.30), (0.0, 0.012, 0.0), (1320.0, 0.062, 0.32)],
        "shutter": [(-1.0, 0.038, 0.34), (620.0, 0.022, 0.22)],
        "error": [(340.0, 0.055, 0.34), (0.0, 0.018, 0.0), (240.0, 0.075, 0.36)],
    }

    def __init__(
        self,
        cache_dir: Path,
        *,
        is_voice_active: Optional[Callable[[], bool]] = None,
        device: str = "plughw:0,1",
        player: Optional[Callable[[Path], int]] = None,
        enabled: bool = True,
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._is_voice_active = is_voice_active or (lambda: False)
        self.device = device
        self._player = player
        self.enabled = enabled
        self.files: dict[str, Path] = {}
        self.history: list[dict] = []
        self._queue: queue.Queue[Optional[str]] = queue.Queue(maxsize=4)
        self._stopped = False

        for name, spec in self.TONE_SPECS.items():
            wav = self.cache_dir / f"tone_{name}.wav"
            if not wav.is_file():
                _write_tone_wav(wav, spec)
            self.files[name] = wav

        self._worker = threading.Thread(target=self._run, name="pineakeeper-audio", daemon=True)
        self._worker.start()

    def _default_play(self, wav_path: Path) -> int:
        try:
            res = subprocess.run(
                ["aplay", "-q", "-D", self.device, str(wav_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=False,
            )
            return int(res.returncode)
        except (OSError, subprocess.SubprocessError):
            return -1

    def _run(self) -> None:
        while not self._stopped:
            try:
                tone = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if tone is None:
                break
            wav = self.files.get(tone)
            if wav is None:
                continue
            if self._is_voice_active():
                self.history.append({"tone": tone, "status": "skipped_voice_active"})
                continue
            fn = self._player or self._default_play
            rc = fn(wav)
            self.history.append({"tone": tone, "status": "played" if rc == 0 else f"busy_or_err:{rc}"})

    def play(self, tone: str = "tap") -> str:
        """请求播放一次触控音效，永不阻塞 UI 线程。"""
        if not self.enabled:
            self.history.append({"tone": tone, "status": "muted"})
            return "muted"
        if tone not in self.files:
            tone = "tap"
        if self._is_voice_active():
            self.history.append({"tone": tone, "status": "skipped_voice_active"})
            return "skipped_voice_active"
        # 队列满时丢弃最旧未播音，确保始终响应最新一次点击
        while self._queue.full():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._queue.put_nowait(tone)
            return "queued"
        except queue.Full:
            return "dropped"

    def close(self) -> None:
        self._stopped = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=1.0)


def load_staff_roster(store_yaml: Optional[Path] = None) -> list[dict]:
    path = store_yaml or (ROOT / "config" / "store.yaml")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    return list(cfg.get("staff", []))


def read_dashboard_metrics(db_path: Path, biz_date: Optional[str] = None) -> dict:
    """只读读取主页实时看板指标（已确认销售额、待核笔数、在岗人数、最近巡检与待核草稿）。"""
    day = biz_date or datetime.now(SHANGHAI).date().isoformat()
    out = {
        "date": day,
        "confirmed_sales_yuan": 0.0,
        "confirmed_count": 0,
        "pending_receipts": 0,
        "clocked_in": 0,
        "clocked_out": 0,
        "last_patrol": "暂无记录",
        "patrol_alerts": 0,
        "pending_orders": 0,
        "stock_available": None,
    }
    p = Path(db_path)
    if not p.is_file():
        return out
    try:
        uri = p.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as c:
            c.row_factory = sqlite3.Row
            tables = {
                r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            from src import store_tools
            if "stall_stock_ledger" in tables or "ledger" in tables:
                sales = store_tools.sales_metrics(c, day)
                out["confirmed_count"] = sales["cnt"]
                out["confirmed_sales_yuan"] = sales["cents"] / 100
                legacy, drafts = store_tools.pending_counts(c, day)
                out["pending_stall_drafts"] = drafts
                out["pending_receipts"] = legacy + drafts
            if "attendance" in tables:
                out["clocked_in"] = int(
                    c.execute(
                        "SELECT COUNT(DISTINCT staff_id) FROM attendance "
                        "WHERE date=? AND direction='in' AND status IN ('normal','late')",
                        (day,),
                    ).fetchone()[0]
                )
                out["clocked_out"] = int(
                    c.execute(
                        "SELECT COUNT(DISTINCT staff_id) FROM attendance "
                        "WHERE date=? AND direction='out' AND status IN ('normal','early_leave')",
                        (day,),
                    ).fetchone()[0]
                )
            if "patrol_checks" in tables:
                row = c.execute(
                    "SELECT ts, status, detail FROM patrol_checks ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if row:
                    st_map = {
                        "clear": "空场正常",
                        "alert": "防搬动告警" if "六轴防搬动" in row["detail"] else "入口有人告警",
                        "ongoing": "持续在场",
                        "unknown": "无法确认",
                        "suppressed": "营业静默",
                        "disarmed": "值守解除",
                        "disarm_denied": "刷脸拦截",
                    }
                    ts_short = str(row["ts"])[11:16] if len(str(row["ts"])) >= 16 else str(row["ts"])
                    out["last_patrol"] = f"{ts_short} {st_map.get(row['status'], row['status'])}"
            if "alerts" in tables:
                out["patrol_alerts"] = int(
                    c.execute("SELECT COUNT(*) FROM alerts WHERE ts LIKE ?", (f"{day}%",)).fetchone()[0]
                )
            if "reservations" in tables:
                out["pending_orders"] = int(
                    c.execute("SELECT COUNT(*) FROM reservations WHERE state='draft'").fetchone()[0]
                )
            if "stall_stock_ledger" in tables:
                srows = c.execute(
                    """SELECT variety_name, grade, base_unit, MAX(bag_color) AS bag_color,
                              ROUND(SUM(delta_base_qty), 3) AS balance
                       FROM stall_stock_ledger
                       GROUP BY variety_name, grade, base_unit
                       ORDER BY ABS(SUM(delta_base_qty)) DESC"""
                ).fetchall()
                stock_list = [dict(r) for r in srows]
                out["stock_items"] = stock_list
                out["shortage_count"] = sum(1 for it in stock_list if float(it["balance"] or 0) < 0)
            else:
                out["stock_items"] = []
                out["shortage_count"] = 0
    except sqlite3.Error:
        out.setdefault("pending_stall_drafts", 0)
        out.setdefault("stock_items", [])
        out.setdefault("shortage_count", 0)
    return out


def record_system_event(
    db_path: Path,
    *,
    page: str,
    reason: str,
    detail: str,
    spoken: bool = True,
    moment: Optional[datetime] = None,
) -> dict:
    """持久化记录设备自动返回主页/省电保护事件至 SQLite system_events 表与私有日志文件。"""
    dt = moment or datetime.now(SHANGHAI)
    ts = dt.replace(microsecond=0).isoformat()
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    event_id = 0
    try:
        with closing(sqlite3.connect(p, timeout=5)) as c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS system_events(
                     id INTEGER PRIMARY KEY AUTOINCREMENT,
                     ts TEXT NOT NULL,
                     page TEXT NOT NULL,
                     reason TEXT NOT NULL,
                     detail TEXT NOT NULL,
                     spoken INTEGER NOT NULL DEFAULT 1
                   )"""
            )
            cur = c.execute(
                "INSERT INTO system_events(ts, page, reason, detail, spoken) VALUES (?, ?, ?, ?, ?)",
                (ts, str(page), str(reason), str(detail), 1 if spoken else 0),
            )
            c.commit()
            event_id = int(cur.lastrowid or 0)
    except sqlite3.Error:
        pass
    try:
        log_file = p.parent / "system_events.log"
        if log_file.is_file() and log_file.stat().st_size > 131072:
            tail = log_file.read_bytes()[-32768:]
            nl = tail.find(b"\n")
            if nl >= 0:
                tail = tail[nl + 1 :]
            log_file.write_bytes(tail)
        with log_file.open("a", encoding="utf-8") as fp:
            fp.write(f"{ts} [{page}] {reason}: {detail} (spoken={int(bool(spoken))})\n")
        try:
            os.chmod(log_file, 0o600)
        except OSError:
            pass
    except OSError:
        pass
    return {
        "id": event_id,
        "ts": ts,
        "page": str(page),
        "reason": str(reason),
        "detail": str(detail),
        "spoken": bool(spoken),
    }


def _db_file_signature(db_path: Path) -> tuple[int, int, int, int]:
    """轻量读取主库与 WAL 文件元数据（~0.03ms），用于无写入时跳过每秒聚合 SQLite 查询。"""
    p = Path(db_path)
    try:
        st = p.stat()
        m1, s1 = int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return (0, 0, 0, 0)
    wal = p.with_name(p.name + "-wal")
    try:
        wst = wal.stat()
        m2, s2 = int(wst.st_mtime_ns), int(wst.st_size)
    except OSError:
        m2, s2 = 0, 0
    return (m1, s1, m2, s2)


class PineaKeeperState:
    """松果掌柜统一触屏状态机（与显示/相机驱动解耦，便于单测和实机一致运行）。"""

    PAGES = ("home", "attendance", "receipt", "patrol", "stock", "catalog", "web", "location")

    def __init__(
        self,
        db_path: Path,
        *,
        enable_stock: bool = False,
        roster: Optional[list[dict]] = None,
        audio: Optional[TactileAudio] = None,
        clock: Optional[Callable[[], float]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        debounce_sec: float = 0.25,
    ):
        from src import store_data

        self.db_path = Path(db_path)
        self.demo_mode = store_data.is_demo(self.db_path)
        self.enable_stock = bool(enable_stock)
        if roster is not None:
            self.roster = list(roster)
        else:
            try:
                from src import staff_store

                self.roster = staff_store.list_staff(self.db_path)
            except Exception:
                self.roster = load_staff_roster()
        self.audio = audio
        self._clock = clock or time.monotonic
        from src.patrol_pin import PatrolPin
        self.patrol_pin = PatrolPin(self.db_path, self._clock)
        self.pin_stage = ""
        self.pin_input = ""
        self._pin_first = ""
        self._pin_identity = None
        self.pin_deadline = 0.0
        self.pin_notice = ""
        self._now_fn = now_fn or (lambda: datetime.now(SHANGHAI))
        self.debounce_sec = float(debounce_sec)

        self.page: str = "home"
        self.running: bool = True

        # 语音状态与实时动态回执
        self.voice_state: str = "starting"  # starting | online | standby | paused | error | off
        self.wake_primary_phrase: str = "你好松果"
        # 局域网网页工作台状态（默认关闭，由本机屏幕显式开关）
        self.web_status: dict = {
            "running": False,
            "host_ip": "",
            "port": 8088,
            "url": "",
            "qr_url": "",
            "pin": "",
            "active_sessions": 0,
            "pin_state": "off",
            "pin_used": False,
            "pin_remaining_sec": 0,
            "pin_ttl_sec": 180,
        }
        # 门店位置与当日天气缓存（纯本地读取 <1ms，主页展示 + 早/中/晚自动更新）
        from src import weather_store

        self.weather: dict = weather_store.get_latest_weather(
            self.db_path, biz_date=self._now_fn().date().isoformat()
        )
        self.weather_busy: bool = False
        self.location_page_offset: int = 0
        # 六轴 IMU（ST LSM6DSOW）状态：拍单稳拍提示 + 闭店物理防搬动守护
        self.imu_available: bool = False
        self.imu_steady: bool = True
        self.imu_gyro_dps: float = 0.0
        self.imu_tilt_deg: float = 0.0
        self.imu_patrol_status: str = "六轴防搬动待命"
        # 前置补光灯（B25/PWM6）、实体快门按键（gpio_keys）、CW2015 电池电量状态
        self.fill_light_available: bool = False
        self.fill_light_mode: str = "off"  # off | soft | bright
        self.key_available: bool = False
        self.battery: dict = {
            "available": False,
            "percent": None,
            "charging": False,
            "status": "unknown",
            "voltage_v": None,
            "low": False,
        }
        self.voice_ticker: str = "松果掌柜已就绪，点击下方入口或直接开口问账"
        self.voice_ticker_updated_at: float = -100.0
        self.voice_ticker_time_str: str = ""
        self.voice_last_tool_detail: str = ""
        self.voice_modal_open: bool = False
        self.voice_highlight_until: float = 0.0

        # 视觉触控反馈（按压高亮保持 + 触点涟漪 + 顶部 Toast）
        self.pressed_btn_id: Optional[str] = None
        self.pressed_until: float = 0.0
        self.ripples: list[VisualRipple] = []
        self.toast_text: str = ""
        self.toast_color: tuple[int, int, int] = C_BLUE
        self.toast_until: float = 0.0
        self._last_tap_at: float = -10.0
        self._last_tap_id: Optional[str] = None
        self._was_touch_down: bool = False

        # 实时业务子状态
        self._metrics_sig: Optional[tuple] = None
        self._metrics_rev: int = 0
        self.metrics: dict = read_dashboard_metrics(self.db_path)
        self._metrics_sig = (self.now_dt().date().isoformat(), _db_file_signature(self.db_path))
        self.staff_index: int = 0
        self.attendance_sim_mode: str = "real"  # real | sim_in | sim_out
        self.attendance_person_count: int = 0
        self.face_engine_available: bool = False
        self.has_enrolled_face_file: bool = False
        self.enrolled_staff_ids: set[str] = set()
        self.attendance_faces: list[dict] = []
        self.attendance_matched_staff_id: Optional[str] = None
        self.attendance_matched_score: float = 0.0
        self.attendance_face_updated_at: float = 0.0
        self.attendance_voice_session: bool = False
        self.attendance_voice_direction: str = "in"
        self.attendance_last_punched_id: Optional[str] = None
        self.attendance_voice_auto_return_at: float = 0.0
        self.attendance_idle_modal_open: bool = False
        self.attendance_idle_deadline: float = 0.0
        self.attendance_last_msg: str = "请正对镜头（支持端侧人脸识别）后点击确认"

        self.receipt_busy: bool = False
        self.receipt_preview_mode: bool = False
        self.receipt_frozen_rgb: Optional[bytes] = None
        self.receipt_frozen_size: Optional[tuple[int, int]] = None
        self.receipt_stage_text: str = ""
        self.receipt_idle_modal_open: bool = False
        self.receipt_idle_deadline: float = 0.0
        self.receipt_pending_list: list[dict] = []
        self.receipt_idx: int = 0
        self.stall_drafts_list: list[dict] = []
        self.stall_draft_idx: int = 0
        self.receipt_lines_scroll: int = 0
        self._receipt_scroll_draft_id: Optional[int] = None
        self._drag_scroll_active: bool = False
        self._drag_start_y: int = 0
        self._drag_start_scroll: int = 0
        self._drag_moved: bool = False
        self.receipt_last_msg: str = "支持语音口述，或将手写/打印单放入绿框拍照"

        self.patrol_auto_running: bool = False
        self.patrol_sim_night: bool = False
        self.patrol_verify_active: bool = False
        self.patrol_verify_until: float = 0.0
        self.patrol_verify_msg: str = "请由已录入员工正对镜头验证人脸"
        self.patrol_verify_streak: int = 0
        self.patrol_verify_last_sid: Optional[str] = None
        self.offline_tts_ready: bool = False
        self.boss_voice_cloned: bool = False
        self.boss_voice_busy: bool = False
        self.alarm_voice_label: str = "告警语音未就绪"
        self.patrol_last_msg: str = "闭店值守待命（进入后已释放语音）"

        self.stock_page_offset: int = 0
        self.stock_last_msg: str = "门店板栗多品种实时库存（1B取货 / 2A欠库提醒）"
        self.catalog_page_offset: int = 0

        # 外部动作回调（由 board/pineakeeper.py 挂载实际硬件/业务执行函数）
        self.callbacks: dict[str, Callable] = {}
        self._lock = threading.RLock()
        self._metrics_epoch: int = 0
        self._metrics_published_epoch: int = 0

    def now_dt(self) -> datetime:
        return self._now_fn()

    def refresh_metrics(self, *, force: bool = True) -> dict:
        with self._lock:
            day = self.now_dt().date().isoformat()
            db_path = self.db_path
            sig = (day, _db_file_signature(db_path))
            if not force and self._metrics_sig == sig:
                return dict(self.metrics)
            self._metrics_epoch += 1
            req_epoch = self._metrics_epoch
        new_m = read_dashboard_metrics(db_path, biz_date=day)
        with self._lock:
            if req_epoch >= self._metrics_published_epoch:
                self._metrics_published_epoch = req_epoch
                if new_m != self.metrics:
                    self._metrics_rev += 1
                self.metrics = new_m
                if req_epoch == self._metrics_epoch:
                    self._metrics_sig = sig
            return dict(self.metrics)

    def refresh_weather_cache(self) -> dict:
        """从本地配置与 SQLite 极速同步门店位置与最新天气快照（不触发网络请求）。"""
        from src import weather_store

        day = self.now_dt().date().isoformat()
        wx = weather_store.get_latest_weather(self.db_path, biz_date=day)
        with self._lock:
            self.weather = wx
            return dict(self.weather)

    def prune_expired_ripples(self, now: Optional[float] = None) -> bool:
        """清理已结束的水波纹并返回是否仍有活跃水波纹，防止静止页永远停在高帧率。"""
        t = self._clock() if now is None else now
        with self._lock:
            if not self.ripples:
                return False
            self.ripples = [r for r in self.ripples if r.progress(t) is not None]
            return bool(self.ripples)

    def visual_state_key(self, now: Optional[float] = None) -> tuple:
        """返回静态页渲染脏检查签名；未变化时主循环可直接跳过重绘与推屏。"""
        t = self._clock() if now is None else now
        with self._lock:
            bat = self.battery or {}
            ws = self.web_status or {}
            wx = self.weather or {}
            return (
                self.page,
                self.now_dt().strftime("%Y-%m-%d %H:%M"),
                self._metrics_rev,
                self.voice_state,
                self.voice_ticker,
                self.voice_ticker_updated_at,
                self.voice_modal_open,
                self.voice_last_tool_detail,
                t < self.voice_highlight_until,
                self.toast_text if t < self.toast_until else "",
                self.pressed_btn_id if t < self.pressed_until else None,
                bat.get("available"),
                bat.get("percent"),
                bat.get("charging"),
                bool(ws.get("running")),
                ws.get("pin"),
                ws.get("active_sessions"),
                ws.get("pin_state") if self.page == "web" else "",
                ws.get("pin_remaining_sec") if self.page == "web" else 0,
                bool(wx.get("configured")),
                wx.get("location"),
                wx.get("summary"),
                wx.get("slot"),
                wx.get("fetched_at"),
                tuple(wx.get("today_slots") or ()),
                self.weather_busy,
                self.location_page_offset,
                self.stock_page_offset,
                self.catalog_page_offset,
                self.patrol_auto_running,
                self.pin_stage, len(self.pin_input), self.pin_notice,
                self.patrol_sim_night,
                self.patrol_verify_active,
                self.patrol_last_msg,
                self.imu_patrol_status,
                self.boss_voice_cloned,
                self.boss_voice_busy,
                self.alarm_voice_label,
                self.receipt_busy,
                self.receipt_preview_mode,
                self.receipt_stage_text,
                self.receipt_last_msg,
                self.receipt_idle_modal_open,
                int(math.ceil(max(0.0, self.receipt_idle_deadline - t))) if self.receipt_idle_modal_open else 0,
                self.fill_light_mode,
                len(self.stall_drafts_list),
                self.stall_draft_idx,
                self.receipt_lines_scroll,
                (
                    (self.stall_drafts_list[self.stall_draft_idx % len(self.stall_drafts_list)].get("draft_id"),
                     self.stall_drafts_list[self.stall_draft_idx % len(self.stall_drafts_list)].get("version"))
                    if self.stall_drafts_list
                    else None
                ),
                len(self.receipt_pending_list),
                self.receipt_idx,
                self.staff_index,
                self.attendance_sim_mode,
                self.attendance_last_msg,
                self.attendance_idle_modal_open,
                int(math.ceil(max(0.0, self.attendance_idle_deadline - t))) if self.attendance_idle_modal_open else 0,
                len(self.enrolled_staff_ids),
            )

    def set_toast(self, text: str, color: tuple[int, int, int] = C_BLUE, duration: float = 3.2) -> None:
        with self._lock:
            self.toast_text = text
            self.toast_color = color
            self.toast_until = self._clock() + duration

    def _set_voice_ticker_locked(self, text: str, *, now: Optional[float] = None, highlight_sec: float = 8.0) -> None:
        t = self._clock() if now is None else now
        clean = " ".join(str(text or "").split()).strip()
        if not clean:
            return
        self.voice_ticker = clean
        self.voice_ticker_updated_at = t
        self.voice_ticker_time_str = self.now_dt().strftime("%H:%M:%S")
        # 预留充足高亮时长以覆盖长句单次滚动
        est_scroll_sec = max(highlight_sec, min(22.0, 2.5 + len(clean) * 0.28))
        self.voice_highlight_until = t + est_scroll_sec

    def on_voice_event(self, route: str, summary: str, *, auto_page: Optional[str] = None) -> None:
        """本地 HTTP 工具被 O5 调用时实时推送到屏幕主看板。"""
        with self._lock:
            now = self._clock()
            clean = " ".join(str(summary or "").split()).strip()
            self.voice_last_tool_detail = clean
            self._set_voice_ticker_locked(f"语音：{clean}", now=now, highlight_sec=8.0)
            self.set_toast(f"语音联动：{clean}", C_GREEN, duration=3.5)
            self._reload_pending_receipts()
            self.refresh_metrics()
            if auto_page in self.PAGES and self.page != "patrol" and not self.pin_stage:
                self.page = auto_page
                self.voice_modal_open = False
                self.receipt_idle_modal_open = False
                self.attendance_idle_modal_open = False

    def on_voice_speech(self, text: str) -> None:
        """收到 O5 实时口播回合文本时同步更新主页语音字幕并触发单次滚动。"""
        clean = " ".join(str(text or "").split()).strip()
        if not clean:
            return
        with self._lock:
            self._set_voice_ticker_locked(f"播报：{clean}", highlight_sec=9.0)

    def reload_roster(self) -> list[dict]:
        """从持久化 SQLite 实时同步最新员工花名册（供网页增删改与 O5 语音增改后热生效）。"""
        try:
            from src import staff_store

            latest = staff_store.list_staff(self.db_path)
        except Exception:
            return list(self.roster)
        with self._lock:
            self.roster = latest
            if self.roster:
                self.staff_index = self.staff_index % len(self.roster)
            else:
                self.staff_index = 0
            self._metrics_rev += 1
            return list(self.roster)

    def active_staff(self) -> dict:
        if not self.roster:
            return {"id": "S001", "name": "暂无员工"}
        return self.roster[self.staff_index % len(self.roster)]

    def staff_name_by_id(self, staff_id: Optional[str]) -> str:
        if not staff_id:
            return ""
        for p in self.roster:
            if p.get("id") == staff_id:
                return str(p.get("name") or staff_id)
        return str(staff_id)

    def has_any_enrolled_faces(self) -> bool:
        return bool(self.enrolled_staff_ids) or bool(self.has_enrolled_face_file)

    def start_patrol_face_verify(
        self,
        *,
        duration: float = 20.0,
        msg: str = "关闭闭店值守需验证员工人脸，请单人正对镜头",
        trigger_cb: bool = True,
    ) -> None:
        with self._lock:
            self.patrol_verify_active = True
            self.patrol_verify_until = self._clock() + float(duration)
            self.patrol_verify_msg = msg
            self.patrol_verify_streak = 0
            self.patrol_verify_last_sid = None
            self.attendance_faces = []
            self.attendance_person_count = 0
            self.attendance_matched_staff_id = None
            self.attendance_matched_score = 0.0
            cb = self.callbacks.get("on_start_patrol_verify") if trigger_cb else None
        if cb:
            cb()

    def cancel_patrol_face_verify(self, *, toast: Optional[str] = None) -> None:
        with self._lock:
            was_active = self.patrol_verify_active
            self.patrol_verify_active = False
            self.patrol_verify_until = 0.0
            self.patrol_verify_streak = 0
            self.patrol_verify_last_sid = None
            self.attendance_faces = []
            self.attendance_person_count = 0
            self.attendance_matched_staff_id = None
            self.attendance_matched_score = 0.0
            cb = self.callbacks.get("on_stop_patrol_verify") if was_active else None
        if cb:
            cb()
        if toast:
            self.set_toast(toast, C_AMBER, duration=2.6)

    def _clear_pin(self):
        self.pin_stage = self.pin_input = self._pin_first = self.pin_notice = ""
        self._pin_identity = None
        self.pin_deadline = 0.0

    def expire_pin(self):
        with self._lock:
            if self.pin_stage and self._clock() >= self.pin_deadline:
                self._clear_pin()
                self.set_toast("口令输入已超时，请重新验证", C_AMBER)
                return True
            return False

    def _press_pin(self, key):
        if self.expire_pin() or key == "取消":
            self._clear_pin()
            return {"event": "pin_cancelled"}
        if key == "删除":
            self.pin_input = self.pin_input[:-1]
            return {"event": "pin_input"}
        self.pin_input += key
        if len(self.pin_input) < 6:
            return {"event": "pin_input"}
        pin, self.pin_input = self.pin_input, ""
        if self.pin_stage == "setup":
            self._pin_first = pin
            self.pin_stage = "repeat"
            self.pin_notice = ""
            return {"event": "pin_repeat"}
        if self.pin_stage == "repeat":
            if self._pin_first != pin:
                self._pin_first = ""
                self.pin_stage = "setup"
                self.pin_notice = "两次输入不一致，请重新设置"
                return {"event": "pin_mismatch"}
            self._clear_pin()
            try:
                self.patrol_pin.setup(pin)
            except (OSError, ValueError, AttributeError):
                self.set_toast("口令保存失败，未开启值守", C_RED)
                return {"event": "pin_error"}
            self.set_toast("口令已保存，请再次点闭店值守", C_GREEN)
            return {"event": "pin_created"}
        if self.pin_stage != "verify" or self.page != "patrol" or not self._pin_identity:
            self._clear_pin()
            return {"event": "pin_cancelled"}
        if not self.patrol_pin.check(pin):
            locked = self._clock() < self.patrol_pin.locked_until
            self.pin_notice = "暂时锁定，请稍后重新验证" if locked else "口令不正确，值守继续"
            return {"event": "pin_denied"}
        sid, confidence, via = self._pin_identity
        self._clear_pin()
        return self._finish_disarm(staff_id=sid, confidence=confidence, via=via)

    def disarm_patrol_verified(self, *, staff_id: str, confidence=None, via="voice"):
        """A face match alone never releases the guard."""
        with self._lock:
            if self.page != "patrol" or not self.patrol_pin.configured:
                return {"ok": False, "reason": "pin_unavailable", "detail": "值守口令不可用"}
            if not self.pin_stage:
                self.cancel_patrol_face_verify()
                self.pin_stage = "verify"
                self.pin_deadline = self._clock() + 30
                self._pin_identity = (staff_id, confidence, via)
            return {"event": "pin_required", "ok": False, "verified": False,
                    "reason": "pin_required", "detail": "请在设备输入值守口令，值守仍在运行"}

    def _finish_disarm(
        self,
        *,
        staff_id: str,
        confidence: Optional[float] = None,
        via: str = "voice",
    ) -> dict:
        """员工人脸核验通过后，正式解除闭店值守、写入审计日志并返回主页。"""
        from src import face_id

        sname = self.staff_name_by_id(staff_id)
        audit = face_id.record_patrol_disarm_audit(
            self.db_path,
            verified=True,
            staff_id=staff_id,
            staff_name=sname,
            confidence=confidence,
            moment=self.now_dt(),
            via=via,
        )
        with self._lock:
            self.patrol_verify_active = False
            self.patrol_verify_until = 0.0
            self.patrol_verify_streak = 0
            self.patrol_verify_last_sid = None
            self.patrol_auto_running = False
            self.attendance_faces = []
            self.attendance_person_count = 0
            self.attendance_matched_staff_id = None
            self.attendance_matched_score = 0.0
            self.page = "home"
            cb = self.callbacks.get("on_leave_patrol")
        if cb:
            cb()
        self.refresh_metrics()
        pct = f" {int(round(confidence * 100))}%" if confidence is not None else ""
        msg = f"值守口令验证通过（{sname}{pct}），已关闭闭店值守"
        self.patrol_last_msg = msg
        self.set_toast(msg, C_GREEN, duration=3.6)
        return {
            "event": "patrol_disarmed",
            "ok": True,
            "verified": True,
            "staff_id": staff_id,
            "staff_name": sname,
            "confidence": confidence,
            "audit": audit,
            "message": msg,
        }

    def try_patrol_disarm(self, *, via: str = "touch", record_denial: bool = True) -> dict:
        """按当前实时人脸帧尝试核验并关闭闭店值守。"""
        from src import face_id

        with self._lock:
            faces = list(self.attendance_faces)
            enrolled = set(self.enrolled_staff_ids)
        verdict = face_id.evaluate_staff_face_verification(faces=faces, enrolled_ids=enrolled)
        if verdict["verified"]:
            return self.disarm_patrol_verified(
                staff_id=str(verdict["staff_id"]),
                confidence=verdict.get("confidence"),
                via=via,
            )
        if record_denial and verdict["reason"] == "face_unregistered":
            face_id.record_patrol_disarm_audit(
                self.db_path,
                verified=False,
                staff_id=None,
                reason=str(verdict["detail"]),
                confidence=verdict.get("confidence"),
                moment=self.now_dt(),
                via=via,
            )
            self.refresh_metrics()
        self.patrol_verify_msg = str(verdict["detail"])
        tcol = C_RED if verdict["reason"] in ("face_unregistered", "multiple_faces") else C_AMBER
        self.set_toast(str(verdict["detail"]), tcol, duration=3.2)
        return {
            "event": "patrol_disarm_denied",
            "ok": False,
            "verified": False,
            "reason": verdict["reason"],
            "detail": verdict["detail"],
            "verdict": verdict,
        }

    def update_attendance_faces(self, faces: list[dict]) -> None:
        """更新端侧 NPU 人脸检测与身份匹配结果；单人识别成功时自动锁定对应员工工号。"""
        with self._lock:
            self.attendance_faces = list(faces)
            self.attendance_person_count = len(faces)
            self.attendance_face_updated_at = self._clock()
            if len(faces) == 1 and faces[0].get("known") and faces[0].get("staff_id"):
                matched_id = str(faces[0]["staff_id"])
                self.attendance_matched_staff_id = matched_id
                self.attendance_matched_score = float(faces[0].get("score") or 0.0)
                for idx, person in enumerate(self.roster):
                    if person.get("id") == matched_id:
                        self.staff_index = idx
                        break
            else:
                self.attendance_matched_staff_id = None
                self.attendance_matched_score = 0.0

    def attendance_effective_time(self) -> tuple[datetime, bool]:
        """返回考勤生效时刻与是否为模拟时段（绝不静默伪造真实时间）。"""
        now = self.now_dt()
        if self.attendance_sim_mode == "sim_in":
            return now.replace(hour=5, minute=15, second=0, microsecond=0), True
        if self.attendance_sim_mode == "sim_out":
            return now.replace(hour=17, minute=0, second=0, microsecond=0), True
        return now, False

    def has_staff_punched_today(self, staff_id: str, direction: str = "in") -> bool:
        """检查指定员工在当前生效营业日是否已完成该方向打卡（避免重复询问已签到员工）。"""
        sid = str(staff_id or "").strip()
        if not sid:
            return False
        moment, simulated = self.attendance_effective_time()
        day = moment.date().isoformat()
        try:
            from src import store_data
            path = store_data.demo_for(self.db_path) if simulated and not self.demo_mode else self.db_path
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as c:
                row = c.execute(
                    "SELECT 1 FROM attendance WHERE date=? AND staff_id=? AND direction=? LIMIT 1",
                    (day, sid, direction),
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False

    def reset_attendance_voice_session(self) -> None:
        with self._lock:
            self.attendance_voice_session = False
            self.attendance_last_punched_id = None
            self.attendance_voice_auto_return_at = 0.0

    def open_receipt_idle_modal(self, *, countdown_sec: float = 10.0) -> None:
        with self._lock:
            self.receipt_idle_modal_open = True
            self.receipt_idle_deadline = self._clock() + max(1.0, float(countdown_sec))

    def dismiss_receipt_idle_modal(self) -> None:
        with self._lock:
            self.receipt_idle_modal_open = False
            self.receipt_idle_deadline = 0.0

    def open_attendance_idle_modal(self, *, countdown_sec: float = 10.0) -> None:
        with self._lock:
            self.attendance_idle_modal_open = True
            self.attendance_idle_deadline = self._clock() + max(1.0, float(countdown_sec))

    def dismiss_attendance_idle_modal(self) -> None:
        with self._lock:
            self.attendance_idle_modal_open = False
            self.attendance_idle_deadline = 0.0

    def current_buttons(self) -> list[Button]:
        """按当前页面生成 640x480 大热区按钮清单。"""
        if self.pin_stage:
            keys = list("123456789") + ["取消", "0", "删除"]
            return [Button("pin_" + k, k, Rect(48 + (i % 3) * 184, 142 + (i // 3) * 81, 172, 70),
                           C_SLATE, C_SLATE_HI) for i, k in enumerate(keys)]
        # 顶栏公共按钮（高 54px）
        voice_lbl = {
            "online": "语音:开",
            "starting": "语音:连",
            "standby": "待唤醒",
            "paused": "语音:关",
            "off": "语音:关",
            "error": "语音:重连",
        }.get(self.voice_state, "语音:关")
        voice_col = (
            C_GREEN
            if self.voice_state == "online"
            else (C_AMBER if self.voice_state == "starting" else (C_BLUE if self.voice_state == "standby" else C_SLATE))
        )
        voice_hi = (
            C_GREEN_HI
            if self.voice_state == "online"
            else (C_AMBER_HI if self.voice_state == "starting" else (C_BLUE_HI if self.voice_state == "standby" else C_SLATE_HI))
        )

        # 顶栏公共按钮（视觉 y=10..56 高 46px；触控热区贴顶扩展至 y=0..68，无缝隙且贴右边缘，彻底消除顶边盲区）
        btns: list[Button] = [
            Button(
                "toggle_voice",
                voice_lbl,
                Rect(374, 10, 134, 46),
                voice_col,
                voice_hi,
                tone="tap",
                hit_rect=Rect(370, 0, 142, 68),
            ),
        ]
        if self.page == "home":
            # 主页完整语音弹窗打开时，独占全部触控热区，防止误触底层按钮
            if self.voice_modal_open:
                return [
                    Button("close_voice_modal_x", "关闭", Rect(546, 84, 38, 38), C_SLATE, C_SLATE_HI, tone="tap"),
                    Button("close_voice_modal", "关闭弹窗", Rect(200, 348, 240, 48), C_BLUE, C_BLUE_HI, tone="tap"),
                ]
            web_on = bool(self.web_status.get("running"))
            web_users = int(self.web_status.get("active_sessions", 0))
            btns.append(
                Button(
                    "go_web",
                    f"网页:{web_users}人" if web_on else "网页:关",
                    Rect(254, 10, 112, 46),
                    C_BLUE if web_on else C_SLATE,
                    C_BLUE_HI if web_on else C_SLATE_HI,
                    tone="tap",
                    hit_rect=Rect(248, 0, 122, 68),
                )
            )
            btns.append(
                Button(
                    "exit_app",
                    "退出",
                    Rect(516, 10, 108, 46),
                    C_RED,
                    C_RED_HI,
                    tone="tap",
                    hit_rect=Rect(512, 0, 128, 68),
                )
            )
            # 首页门店天气条 (16, 172, 608, 40)：未设位置点任意处直接跳转位置设置；已设位置左侧切位置、右侧/主体手动刷新
            if self.weather.get("configured"):
                btns.append(Button("go_location", "换位置", Rect(16, 172, 134, 40), C_CARD, C_BLUE_HI, tone="tap"))
                btns.append(Button("weather_refresh", "刷新天气", Rect(150, 172, 474, 40), C_CARD, C_BLUE_HI, tone="tap"))
            else:
                btns.append(Button("weather_refresh", "设置门店位置", Rect(16, 172, 608, 40), C_CARD, C_AMBER_HI, tone="tap"))
            # 实时语音字幕条点击热区（点击弹窗查看完整语音文字）
            btns.append(Button("open_voice_modal", "", Rect(16, 220, 608, 44), C_CARD, C_GREEN_HI, tone="tap"))
            # 底部 2x2 大按钮网格（每块 298x90px，2.8寸小屏极易点击）
            btns.extend([
                Button("go_attendance", "实时打卡", Rect(16, 274, 298, 90), C_BLUE, C_BLUE_HI, "端侧NPU人脸识别签到", tone="tap"),
                Button("go_receipt", "拍单/核账", Rect(326, 274, 298, 90), C_GREEN, C_GREEN_HI, "手写打印双拍·语音录单", tone="tap"),
                Button("go_stock", "门店库存", Rect(16, 374, 298, 90), C_AMBER, C_AMBER_HI, "板栗品种·大中小标·袋色", tone="tap"),
                Button("go_patrol", "闭店值守", Rect(326, 374, 298, 90), C_PURPLE, C_PURPLE_HI, "双帧巡检防误报", tone="tap"),
            ])
            return btns

        # 子页右上角统一返回主页按钮（贴顶贴右零盲区热区）
        btns.append(
            Button(
                "go_home",
                "返回",
                Rect(516, 10, 108, 46),
                C_SLATE,
                C_SLATE_HI,
                tone="tap",
                hit_rect=Rect(512, 0, 128, 68),
            )
        )

        if self.page == "attendance":
            # 实时打卡闲置返主页倒计时弹窗打开时独占触控热区，防止误触底层按钮
            if self.attendance_idle_modal_open:
                return [
                    Button("att_idle_stay", "继续打卡", Rect(98, 316, 206, 54), C_GREEN, C_GREEN_HI, tone="tap"),
                    Button("att_idle_home", "立即返回", Rect(336, 316, 206, 54), C_SLATE, C_SLATE_HI, tone="tap"),
                ]
            sim_lbl = {"real": "真实时刻", "sim_in": "模拟05:15", "sim_out": "模拟17:00"}[self.attendance_sim_mode]
            sim_col = C_SLATE if self.attendance_sim_mode == "real" else C_AMBER
            sim_hi = C_SLATE_HI if self.attendance_sim_mode == "real" else C_AMBER_HI
            staff = self.active_staff()
            is_enrolled = staff["id"] in self.enrolled_staff_ids
            btns.append(
                Button(
                    "att_face_action",
                    "清除人脸" if is_enrolled else "录入人脸",
                    Rect(268, 10, 98, 46),
                    C_RED if is_enrolled else C_BLUE,
                    C_RED_HI if is_enrolled else C_BLUE_HI,
                    tone="tap" if is_enrolled else "shutter",
                    hit_rect=Rect(260, 0, 110, 68),
                )
            )
            btns.extend([
                Button("att_next_staff", f"{staff['id']} {staff['name']}", Rect(428, 72, 198, 72), C_CARD, C_BLUE_HI,
                       "已录人脸 · 点此切换" if is_enrolled else "未录人脸 · 点此切换", tone="tap"),
                Button("att_toggle_sim", sim_lbl, Rect(428, 156, 198, 66), sim_col, sim_hi, "点击切换时段", tone="tap"),
                Button("att_punch_in", "确认签到", Rect(428, 236, 198, 104), C_GREEN, C_GREEN_HI, "本人到岗", tone="confirm"),
                Button("att_punch_out", "确认签退", Rect(428, 352, 198, 104), C_BLUE, C_BLUE_HI, "本人下班", tone="confirm"),
            ])
        elif self.page == "receipt":
            # 拍单闲置返主页倒计时弹窗打开时独占触控热区，防止误触底层拍照按钮
            if self.receipt_idle_modal_open:
                return [
                    Button("rcp_idle_stay", "继续拍单", Rect(98, 316, 206, 54), C_GREEN, C_GREEN_HI, tone="tap"),
                    Button("rcp_idle_home", "立即返回", Rect(336, 316, 206, 54), C_SLATE, C_SLATE_HI, tone="tap"),
                ]
            light_lbl = {"off": "补光:关", "soft": "补光:柔", "bright": "补光:亮"}.get(self.fill_light_mode, "补光:关")
            light_col = C_SLATE if self.fill_light_mode == "off" else C_AMBER
            light_hi = C_SLATE_HI if self.fill_light_mode == "off" else C_AMBER_HI
            btns.append(
                Button(
                    "rcp_light",
                    light_lbl,
                    Rect(268, 10, 98, 46),
                    light_col,
                    light_hi,
                    tone="tap",
                    hit_rect=Rect(260, 0, 110, 68),
                )
            )
            total_pending = len(self.stall_drafts_list) + len(self.receipt_pending_list)
            has_pending = total_pending > 0
            showing_card = has_pending and not self.receipt_preview_mode and not self.receipt_busy
            cur_draft = self.current_stall_draft() if showing_card else None
            dup_nos = (cur_draft.get("duplicate_line_nos") or []) if cur_draft else []
            has_dup = bool(dup_nos)
            can_dedup = has_dup and len(dup_nos) < len((cur_draft.get("lines") or []))
            cap_lbl = "识别中..." if self.receipt_busy else ("重新拍单" if showing_card else "拍照识别")
            cap_sub = "识别进行中" if self.receipt_busy else ("回到取景框再拍" if showing_card else "对准单据直接拍")
            next_lbl = f"看草稿({total_pending})" if (has_pending and self.receipt_preview_mode) else f"换单({total_pending})"
            confirm_lbl = "仍要入账" if has_dup else "整单确认"
            confirm_sub = f"含{len(dup_nos)}条重复·确认入账" if has_dup else "入账并联动库存"
            confirm_col = (C_AMBER if has_dup else C_GREEN) if showing_card else C_SLATE
            confirm_hi = (C_AMBER_HI if has_dup else C_GREEN_HI) if showing_card else C_SLATE_HI
            fourth_btn = (
                Button(
                    "rcp_dedup",
                    "删重复项",
                    Rect(428, 360, 198, 96),
                    C_AMBER,
                    C_AMBER_HI,
                    f"剔除{len(dup_nos)}条重复留新账",
                    enabled=True,
                    tone="confirm",
                )
                if can_dedup
                else Button(
                    "rcp_next",
                    next_lbl,
                    Rect(428, 360, 198, 96),
                    C_AMBER if (total_pending > 1 or (has_pending and self.receipt_preview_mode)) else C_SLATE,
                    C_AMBER_HI,
                    "回到待核草稿" if (has_pending and self.receipt_preview_mode) else "刷新/切换待核",
                    enabled=not self.receipt_busy,
                    tone="tap",
                )
            )
            btns.extend([
                Button("rcp_capture", cap_lbl, Rect(428, 72, 198, 84),
                       C_BLUE if not self.receipt_busy else C_SLATE, C_BLUE_HI, cap_sub,
                       enabled=not self.receipt_busy, tone="tap" if showing_card else "shutter"),
                Button("rcp_confirm", confirm_lbl, Rect(428, 168, 198, 86),
                       confirm_col, confirm_hi, confirm_sub,
                       enabled=showing_card, tone="confirm"),
                Button("rcp_cancel", "取消草稿", Rect(428, 266, 198, 82),
                       C_RED if showing_card else C_SLATE, C_RED_HI, "拦截/撤销本单",
                       enabled=showing_card, tone="tap"),
                fourth_btn,
            ])
        elif self.page == "patrol":
            if self.patrol_verify_active:
                matched = bool(self.attendance_matched_staff_id)
                btns.extend([
                    Button(
                        "pat_confirm_disarm",
                        "验证后输口令",
                        Rect(428, 118, 198, 134),
                        C_GREEN if matched else C_AMBER,
                        C_GREEN_HI if matched else C_AMBER_HI,
                        "员工本人正对镜头" if not matched else f"已识别 {self.staff_name_by_id(self.attendance_matched_staff_id)}",
                        tone="confirm",
                    ),
                    Button(
                        "pat_cancel_verify",
                        "取消验证",
                        Rect(428, 274, 198, 108),
                        C_SLATE,
                        C_SLATE_HI,
                        "继续保持闭店值守",
                        tone="tap",
                    ),
                ])
            else:
                clone_lbl = "克隆中..." if self.boss_voice_busy else ("已录店长声" if self.boss_voice_cloned else "录店长声")
                btns.append(
                    Button(
                        "pat_clone_voice",
                        clone_lbl,
                        Rect(268, 10, 98, 46),
                        C_GREEN if self.boss_voice_cloned else C_BLUE,
                        C_GREEN_HI if self.boss_voice_cloned else C_BLUE_HI,
                        enabled=not self.boss_voice_busy,
                        tone="tap",
                        hit_rect=Rect(260, 0, 110, 68),
                    )
                )
                sim_lbl = "模拟闭店:开" if self.patrol_sim_night else "真实时段"
                auto_lbl = "停止定时值守" if self.patrol_auto_running else "开启定时值守"
                btns.extend([
                    Button("pat_once", "立即巡检一次", Rect(24, 336, 190, 118), C_BLUE, C_BLUE_HI, "单次双帧复核", tone="shutter"),
                    Button("pat_toggle_auto", auto_lbl, Rect(226, 336, 190, 118),
                           C_RED if self.patrol_auto_running else C_PURPLE,
                           C_RED_HI if self.patrol_auto_running else C_PURPLE_HI,
                           "每1分钟抽样", tone="tap"),
                    Button("pat_toggle_sim", sim_lbl, Rect(428, 336, 190, 118),
                           C_AMBER if self.patrol_sim_night else C_SLATE,
                           C_AMBER_HI if self.patrol_sim_night else C_SLATE_HI,
                           "仅演示库可模拟", enabled=self.demo_mode, tone="tap"),
                ])
        elif self.page == "stock":
            short_n = int(self.metrics.get("shortage_count", 0))
            # 底部 4 个大按钮：hit_rect 贴底延伸至 y=480 且横向无缝隙，彻底消除点到底部边框点不上的盲区
            if self.enable_stock:
                btns.append(
                    Button(
                        "stk_restock_shortage",
                        f"补欠库({short_n})" if short_n > 0 else "无欠库",
                        Rect(268, 10, 98, 46),
                        C_GREEN if short_n > 0 else C_SLATE,
                        C_GREEN_HI if short_n > 0 else C_SLATE_HI,
                        enabled=short_n > 0,
                        tone="confirm",
                        hit_rect=Rect(260, 0, 110, 68),
                    )
                )
                btns.extend([
                    Button("stk_count", "实拍盘点", Rect(20, 356, 142, 106), C_BLUE, C_BLUE_HI, "视觉核箱数", tone="shutter", hit_rect=Rect(0, 350, 168, 130)),
                    Button("go_catalog", "品种预设", Rect(174, 356, 142, 106), C_PURPLE, C_PURPLE_HI, "词典与袋规", tone="tap", hit_rect=Rect(168, 350, 154, 130)),
                    Button("stk_next", "翻页", Rect(328, 356, 142, 106), C_SLATE, C_SLATE_HI, "查看更多品种", tone="tap", hit_rect=Rect(322, 350, 154, 130)),
                    Button("stk_refresh", "刷新库存", Rect(482, 356, 142, 106), C_AMBER, C_AMBER_HI, "重读最新结存", tone="tap", hit_rect=Rect(476, 350, 164, 130)),
                ])
            else:
                btns.extend([
                    Button(
                        "stk_restock_shortage",
                        "一键补欠库" if short_n > 0 else "暂无欠库",
                        Rect(20, 356, 142, 106),
                        C_GREEN if short_n > 0 else C_SLATE,
                        C_GREEN_HI if short_n > 0 else C_SLATE_HI,
                        f"补平 {short_n} 项欠库" if short_n > 0 else "当前现货充足",
                        enabled=short_n > 0,
                        tone="confirm",
                        hit_rect=Rect(0, 350, 168, 130),
                    ),
                    Button("go_catalog", "品种预设", Rect(174, 356, 142, 106), C_PURPLE, C_PURPLE_HI, "词典与袋规", tone="tap", hit_rect=Rect(168, 350, 154, 130)),
                    Button("stk_next", "翻页查看", Rect(328, 356, 142, 106), C_SLATE, C_SLATE_HI, "切换列表", tone="tap", hit_rect=Rect(322, 350, 154, 130)),
                    Button("stk_refresh", "刷新库存", Rect(482, 356, 142, 106), C_AMBER, C_AMBER_HI, "重读结存", tone="tap", hit_rect=Rect(476, 350, 164, 130)),
                ])
        elif self.page == "catalog":
            btns.extend([
                Button("go_stock", "返回库存", Rect(24, 366, 290, 96), C_AMBER, C_AMBER_HI, "回实时库存看板", tone="tap", hit_rect=Rect(0, 360, 320, 120)),
                Button("cat_next", "下一页品种", Rect(328, 366, 290, 96), C_BLUE, C_BLUE_HI, "浏览全部预置品种", tone="tap", hit_rect=Rect(320, 360, 320, 120)),
            ])
        elif self.page == "web":
            web_on = bool(self.web_status.get("running"))
            web_users = int(self.web_status.get("active_sessions", 0))
            btns.extend([
                Button(
                    "web_toggle",
                    "关闭网页服务" if web_on else "开启网页服务",
                    Rect(428, 82, 198, 118),
                    C_RED if web_on else C_GREEN,
                    C_RED_HI if web_on else C_GREEN_HI,
                    f"在线 {web_users} 人 · 立即停止" if web_on else "生成二维码与口令",
                    tone="confirm",
                ),
                Button(
                    "web_rotate",
                    "换新口令",
                    Rect(428, 214, 198, 110),
                    C_AMBER if web_on else C_SLATE,
                    C_AMBER_HI if web_on else C_SLATE_HI,
                    "刷新码并踢旧设备",
                    enabled=web_on,
                    tone="tap",
                ),
                Button(
                    "web_refresh",
                    "刷新状态",
                    Rect(428, 338, 198, 110),
                    C_BLUE,
                    C_BLUE_HI,
                    f"当前在线 {web_users} 人",
                    tone="tap",
                ),
            ])
        elif self.page == "location":
            from src import weather_store

            presets = weather_store.PRESET_LOCATIONS
            total = len(presets)
            off = (self.location_page_offset % max(1, total))
            page_cities = [presets[(off + i) % total] for i in range(min(8, total))]
            cur_loc = str(self.weather.get("location") or "")
            for idx, city in enumerate(page_cities):
                row = idx // 4
                col = idx % 4
                cx = 16 + col * 154
                cy = 208 + row * 82
                is_cur = (city["name"] == cur_loc)
                btns.append(
                    Button(
                        f"loc_pick_{idx}",
                        city["name"],
                        Rect(cx, cy, 144, 72),
                        C_GREEN if is_cur else C_CARD,
                        C_GREEN_HI if is_cur else C_BLUE_HI,
                        "当前门店" if is_cur else city["display_name"],
                        tone="confirm" if is_cur else "tap",
                    )
                )
            btns.extend([
                Button("loc_next_page", "换一批城市", Rect(16, 378, 194, 82), C_SLATE, C_SLATE_HI, "切换常用城市", tone="tap"),
                Button(
                    "loc_refresh_now",
                    "刷新中..." if self.weather_busy else "立即刷新天气",
                    Rect(222, 378, 196, 82),
                    C_BLUE if not self.weather_busy else C_SLATE,
                    C_BLUE_HI,
                    "更新当前时段天气",
                    enabled=not self.weather_busy,
                    tone="tap",
                ),
                Button("loc_open_web", "网页自定义", Rect(430, 378, 194, 82), C_AMBER, C_AMBER_HI, "任意国内区县", tone="tap"),
            ])
        return btns

    def hit_test(self, x: int, y: int) -> Optional[Button]:
        for btn in self.current_buttons():
            zone = btn.hit_rect if btn.hit_rect is not None else btn.rect
            if zone.contains(x, y):
                return btn
        return None

    def _emit_feedback(self, x: int, y: int, *, btn: Optional[Button], ok: bool, tone: Optional[str] = None) -> None:
        now = self._clock()
        if btn is not None:
            self.pressed_btn_id = btn.id
            self.pressed_until = now + 0.18
            ripple_color = (C_GREEN_HI if tone == "confirm" else C_CYAN) if ok else C_RED_HI
            self.ripples.append(VisualRipple(x, y, now, ripple_color, hit=True))
            chosen_tone = tone or (btn.tone if ok else "error")
        else:
            # 点到空白区域也给灰色涟漪，让用户确认屏幕已感应到触摸
            self.ripples.append(VisualRipple(x, y, now, C_MUTED, duration=0.16, hit=False))
            chosen_tone = None
        # 清理过期涟漪
        self.ripples = [r for r in self.ripples if r.progress(now) is not None][-6:]
        if self.audio is not None and chosen_tone is not None:
            self.audio.play(chosen_tone)

    def _receipt_max_scroll(self) -> int:
        draft = self.current_stall_draft()
        if draft is None or self.receipt_busy or self.receipt_preview_mode or self.receipt_idle_modal_open:
            return 0
        return max(0, len(draft.get("lines") or []) - 4)

    def scroll_receipt_lines(self, delta: int) -> int:
        """按行偏移滚动拍单核对卡（>4 条时有效），返回最新滚动起始行索引。"""
        with self._lock:
            max_s = self._receipt_max_scroll()
            self.receipt_lines_scroll = max(0, min(max_s, self.receipt_lines_scroll + int(delta)))
            return self.receipt_lines_scroll

    def scroll_receipt_lines_to(self, line_no: int) -> int:
        """滚动核对卡使指定编号（1-based）明细处于可见窗口内。"""
        with self._lock:
            max_s = self._receipt_max_scroll()
            if max_s <= 0:
                self.receipt_lines_scroll = 0
                return 0
            idx = max(0, int(line_no) - 1)
            if idx < self.receipt_lines_scroll:
                self.receipt_lines_scroll = idx
            elif idx >= self.receipt_lines_scroll + 4:
                self.receipt_lines_scroll = idx - 3
            self.receipt_lines_scroll = max(0, min(max_s, self.receipt_lines_scroll))
            return self.receipt_lines_scroll

    def handle_touch_event(self, x: int, y: int, pressed: bool) -> dict:
        """边沿检测触屏事件：支持拍单核对卡（>4条）手指上下拖动滚动与滚动条轻点翻页，其余走按钮防抖点击。"""
        with self._lock:
            now = self._clock()
            if not pressed:
                was_drag = self._drag_scroll_active
                moved = self._drag_moved
                start_y = self._drag_start_y
                self._drag_scroll_active = False
                self._drag_moved = False
                self._was_touch_down = False
                if was_drag and not moved:
                    # 轻点多行核对卡上半区向上滚 1 条、下半区向下滚 1 条（兼容习惯点按的用户）
                    max_s = self._receipt_max_scroll()
                    if max_s > 0:
                        step = -1 if start_y < 210 else 1
                        old = self.receipt_lines_scroll
                        self.receipt_lines_scroll = max(0, min(max_s, old + step))
                        if self.receipt_lines_scroll != old:
                            if self.audio is not None:
                                self.audio.play("tap")
                            return {"event": "receipt_scroll", "scroll": self.receipt_lines_scroll, "via": "tap"}
                return {"event": "idle"}

            # 拍单核对卡（>4 条明细）手指拖动滚动热区：Rect(16, 118, 400, 186)
            if self._drag_scroll_active:
                max_s = self._receipt_max_scroll()
                dy = self._drag_start_y - y
                if abs(dy) >= 12:
                    self._drag_moved = True
                if max_s > 0:
                    target = max(0, min(max_s, self._drag_start_scroll + int(round(dy / 34.0))))
                    if target != self.receipt_lines_scroll:
                        self.receipt_lines_scroll = target
                        return {"event": "receipt_scroll", "scroll": self.receipt_lines_scroll, "via": "drag"}
                return {"event": "hold"}

            if self._was_touch_down:
                # 手指持续按住：维持按钮高亮不重复触发动作
                hit = self.hit_test(x, y)
                if hit is not None:
                    self.pressed_btn_id = hit.id
                    self.pressed_until = max(self.pressed_until, now + 0.12)
                return {"event": "hold"}

            self._was_touch_down = True
            if (
                self.page == "receipt"
                and self._receipt_max_scroll() > 0
                and Rect(16, 118, 400, 186).contains(x, y)
            ):
                self._drag_scroll_active = True
                self._drag_start_y = y
                self._drag_start_scroll = self.receipt_lines_scroll
                self._drag_moved = False
                return {"event": "receipt_scroll_start", "scroll": self.receipt_lines_scroll}
            return self.tap(x, y)

    def tap(self, x: int, y: int) -> dict:
        """处理一次完整触控点击（可直接供单测调用）。"""
        with self._lock:
            now = self._clock()
            if not (0 <= x < SCREEN_W and 0 <= y < SCREEN_H):
                return {"event": "out_of_bounds", "x": x, "y": y}

            btn = self.hit_test(x, y)
            if btn is None:
                # 语音完整内容弹窗打开时，点击弹窗外部暗色遮罩区域可直接关闭弹窗
                if self.page == "home" and self.voice_modal_open and not Rect(44, 72, 552, 340).contains(x, y):
                    self.voice_modal_open = False
                    self._emit_feedback(x, y, btn=None, ok=True)
                    if self.audio is not None:
                        self.audio.play("tap")
                    return {"event": "voice_modal_closed", "via": "backdrop"}
                self._emit_feedback(x, y, btn=None, ok=False)
                return {"event": "miss", "x": x, "y": y}

            if not btn.enabled:
                self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
                self.set_toast(f"「{btn.label}」当前不可用", C_AMBER, duration=1.8)
                return {"event": "disabled", "button": btn.id}

            if btn.id == self._last_tap_id and (now - self._last_tap_at) < self.debounce_sec:
                return {"event": "debounced", "button": btn.id}
            self._last_tap_at = now
            self._last_tap_id = btn.id

            return self._dispatch_button(btn, x, y)

    def handle_physical_key(self, kind: str = "short") -> dict:
        """处理机身物理按键事件：拍单页作物理快门，主页一键进拍单，打卡/值守页快捷触发。"""
        with self._lock:
            now = self._clock()
            if (now - self._last_tap_at) < self.debounce_sec:
                return {"event": "key_debounced", "kind": kind}
            self._last_tap_at = now
            self._last_tap_id = f"phys_key_{kind}"

            if self.pin_stage:
                return {"event": "pin_required"}
            if kind == "long":
                # 长按实体键：快速切换前置补光灯档位
                cb = self.callbacks.get("cycle_fill_light")
                if cb:
                    self.fill_light_mode = str(cb())
                else:
                    order = ("off", "soft", "bright")
                    cur = self.fill_light_mode if self.fill_light_mode in order else "off"
                    self.fill_light_mode = order[(order.index(cur) + 1) % len(order)]
                if self.audio is not None:
                    self.audio.play("tap")
                lbl = {"off": "已关闭", "soft": "柔光档", "bright": "强光档"}.get(self.fill_light_mode, self.fill_light_mode)
                self.set_toast(f"实体键长按：前置补光灯{lbl}", C_AMBER if self.fill_light_mode != "off" else C_SLATE, duration=2.2)
                return {"event": "key_fill_light", "mode": self.fill_light_mode}

            # 短按：依当前页面执行最顺手的物理快捷动作
            if self.page == "receipt":
                if self.receipt_idle_modal_open:
                    self.dismiss_receipt_idle_modal()
                    cb = self.callbacks.get("on_receipt_idle_stay")
                    if cb:
                        cb()
                    if self.audio is not None:
                        self.audio.play("tap")
                    self.set_toast("已取消倒计时，继续拍单取景", C_BLUE, duration=2.0)
                    return {"event": "receipt_idle_stay", "via": "physical_key"}
                if self.receipt_busy:
                    self.set_toast("单据正在识别中，请稍候...", C_AMBER, duration=1.8)
                    return {"event": "key_busy"}
                for b in self.current_buttons():
                    if b.id == "rcp_capture":
                        cx, cy = b.rect.x + b.rect.w // 2, b.rect.y + b.rect.h // 2
                        res = self._dispatch_button(b, cx, cy)
                        res["via"] = "physical_key"
                        return res
                return {"event": "key_noop"}

            if self.page == "home":
                self.page = "receipt"
                self.receipt_preview_mode = True
                self._reload_pending_receipts()
                if self.audio is not None:
                    self.audio.play("tap")
                self.set_toast("实体键：已打开拍单取景，再按一次直接拍照", C_BLUE, duration=2.4)
                return {"event": "key_open_receipt", "page": "receipt"}

            if self.page == "attendance":
                if self.attendance_idle_modal_open:
                    self.dismiss_attendance_idle_modal()
                    cb = self.callbacks.get("on_attendance_idle_stay")
                    if cb:
                        cb()
                    if self.audio is not None:
                        self.audio.play("tap")
                    self.set_toast("已取消倒计时，继续实时打卡", C_BLUE, duration=2.0)
                    return {"event": "attendance_idle_stay", "via": "physical_key"}
                for b in self.current_buttons():
                    if b.id == "att_punch_in":
                        cx, cy = b.rect.x + b.rect.w // 2, b.rect.y + b.rect.h // 2
                        res = self._dispatch_button(b, cx, cy)
                        res["via"] = "physical_key"
                        return res

            if self.page == "patrol":
                for b in self.current_buttons():
                    if b.id == "pat_once":
                        cx, cy = b.rect.x + b.rect.w // 2, b.rect.y + b.rect.h // 2
                        res = self._dispatch_button(b, cx, cy)
                        res["via"] = "physical_key"
                        return res

            # 其余页面短按返回主页
            for b in self.current_buttons():
                if b.id == "go_home":
                    cx, cy = b.rect.x + b.rect.w // 2, b.rect.y + b.rect.h // 2
                    res = self._dispatch_button(b, cx, cy)
                    res["via"] = "physical_key"
                    return res
            return {"event": "key_noop"}

    def _dispatch_button(self, btn: Button, x: int, y: int) -> dict:
        bid = btn.id
        if self.pin_stage:
            return self._press_pin(bid[4:]) if bid.startswith("pin_") else {"event": "pin_required"}
        if bid == "go_patrol" and not self.patrol_pin.configured:
            self.pin_stage = "setup"
            self.pin_deadline = self._clock() + 90
            return {"event": "pin_setup"}
        if bid == "open_voice_modal":
            self.voice_modal_open = True
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "voice_modal_opened"}

        if bid in ("close_voice_modal", "close_voice_modal_x"):
            self.voice_modal_open = False
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "voice_modal_closed", "via": bid}

        if bid == "rcp_idle_stay":
            self.dismiss_receipt_idle_modal()
            cb = self.callbacks.get("on_receipt_idle_stay")
            if cb:
                cb()
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.set_toast("已取消倒计时，继续拍单取景", C_BLUE, duration=2.0)
            return {"event": "receipt_idle_stay"}

        if bid == "rcp_idle_home":
            self.dismiss_receipt_idle_modal()
            self.page = "home"
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.refresh_metrics()
            cb = self.callbacks.get("on_leave_receipt")
            if cb:
                cb()
            self.set_toast("已返回松果掌柜主页", C_BLUE, duration=1.8)
            return {"event": "nav", "page": "home", "via": "rcp_idle_home"}

        if bid == "att_idle_stay":
            self.dismiss_attendance_idle_modal()
            cb = self.callbacks.get("on_attendance_idle_stay")
            if cb:
                cb()
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.set_toast("已取消倒计时，继续实时打卡", C_BLUE, duration=2.0)
            return {"event": "attendance_idle_stay"}

        if bid == "att_idle_home":
            self.dismiss_attendance_idle_modal()
            self.page = "home"
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.refresh_metrics()
            self.attendance_faces = []
            self.attendance_matched_staff_id = None
            self.attendance_matched_score = 0.0
            cb = self.callbacks.get("on_leave_attendance")
            if cb:
                cb()
            self.set_toast("已返回松果掌柜主页", C_BLUE, duration=1.8)
            return {"event": "nav", "page": "home", "via": "att_idle_home"}

        # 1. 页面导航与公共开关
        if bid == "exit_app":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.running = False
            self.set_toast("正在安全退出并返回桌面...", C_AMBER, duration=2.0)
            return {"event": "exit"}

        if bid == "go_home":
            prev = self.page
            # 闭店值守已录入员工人脸时，退出值守必须经过端侧人脸验证防误关/防入侵者强退
            if prev == "patrol" and not self.has_any_enrolled_faces():
                return self.disarm_patrol_verified(staff_id="店长口令", via="touch")
            if prev == "patrol":
                if not self.patrol_verify_active:
                    self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                    self.start_patrol_face_verify()
                    self.set_toast("关闭闭店值守需验证员工人脸，请正对镜头", C_AMBER, duration=3.0)
                    return {"event": "patrol_verify_required", "page": "patrol"}
                res = self.try_patrol_disarm(via="touch", record_denial=True)
                self._emit_feedback(x, y, btn=btn, ok=bool(res.get("ok")), tone="confirm" if res.get("ok") else "error")
                return res
            self.page = "home"
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.refresh_metrics()
            if prev == "receipt":
                cb = self.callbacks.get("on_leave_receipt")
                if cb:
                    cb()
            elif prev == "attendance":
                self.attendance_faces = []
                self.attendance_matched_staff_id = None
                self.attendance_matched_score = 0.0
                cb = self.callbacks.get("on_leave_attendance")
                if cb:
                    cb()
            self.set_toast("已返回松果掌柜主页", C_BLUE, duration=1.5)
            return {"event": "nav", "page": "home"}

        if bid == "weather_refresh":
            if not self.weather.get("configured"):
                self.page = "location"
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                self.set_toast("尚未设置门店位置，请先选择或语音/网页设置位置", C_AMBER, duration=3.0)
                return {"event": "nav", "page": "location", "reason": "location_unset"}
            if self.weather_busy:
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                self.set_toast("正在刷新门店天气，请稍候…", C_BLUE, duration=1.8)
                return {"event": "weather_busy"}
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("weather_refresh")
            if cb:
                self.weather_busy = True
                self.set_toast(f"正在刷新「{self.weather.get('location')}」天气…", C_BLUE, duration=2.2)
                cb()
                return {"event": "weather_refresh_requested", "location": self.weather.get("location")}
            self.refresh_weather_cache()
            self.set_toast("已刷新本地天气缓存", C_BLUE, duration=2.0)
            return {"event": "weather_refreshed", "location": self.weather.get("location")}

        if bid == "go_location":
            self.page = "location"
            self.refresh_weather_cache()
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "nav", "page": "location"}

        if bid == "loc_open_web":
            self.page = "web"
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("web_status")
            if cb:
                self.web_status = dict(cb())
            self.set_toast("开启网页后可在「设备设置」输入任意区县", C_BLUE, duration=2.6)
            return {"event": "nav", "page": "web"}

        if bid == "loc_next_page":
            from src import weather_store

            self.location_page_offset = (self.location_page_offset + 8) % max(1, len(weather_store.PRESET_LOCATIONS))
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "loc_page", "offset": self.location_page_offset}

        if bid == "loc_refresh_now":
            if not self.weather.get("configured"):
                self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
                self.set_toast("请先点选上方城市设置门店位置", C_AMBER, duration=2.4)
                return {"event": "weather_need_location"}
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("weather_refresh")
            if cb:
                self.weather_busy = True
                self.set_toast(f"正在拉取「{self.weather.get('location')}」最新天气…", C_BLUE, duration=2.4)
                cb()
                return {"event": "weather_refresh_requested", "location": self.weather.get("location")}
            self.refresh_weather_cache()
            self.set_toast("已同步本地天气", C_BLUE, duration=2.0)
            return {"event": "weather_refreshed", "location": self.weather.get("location")}

        if bid.startswith("loc_pick_"):
            from src import weather_store

            try:
                idx = int(bid.removeprefix("loc_pick_"))
            except ValueError:
                return {"event": "noop"}
            presets = weather_store.PRESET_LOCATIONS
            city = presets[(self.location_page_offset + idx) % len(presets)]
            self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
            cb = self.callbacks.get("set_store_location")
            if cb:
                self.weather_busy = True
                self.weather = {
                    **self.weather,
                    "configured": True,
                    "location": city["name"],
                    "display_name": city["display_name"],
                }
                self.set_toast(f"门店位置已设为「{city['display_name']}」，正在获取天气…", C_GREEN, duration=2.8)
                cb(city["name"])
                return {"event": "location_selected", "location": city["name"]}
            weather_store.save_store_location(
                self.db_path,
                city["name"],
                latitude=city["latitude"],
                longitude=city["longitude"],
                display_name=city["display_name"],
                now_fn=self._now_fn,
            )
            self.refresh_weather_cache()
            self.set_toast(f"门店位置已设为「{city['display_name']}」", C_GREEN, duration=2.6)
            return {"event": "location_selected", "location": city["name"]}

        if bid in ("go_attendance", "go_receipt", "go_patrol", "go_stock", "go_catalog", "go_web"):
            target = bid.removeprefix("go_")
            self.page = target
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            if target == "attendance":
                self.attendance_idle_modal_open = False
                cb = self.callbacks.get("on_enter_attendance")
                if cb:
                    cb()
            elif target == "receipt":
                renew = self.callbacks.get("renew_capture")
                if renew:
                    renew()
                self._reload_pending_receipts()
                self.receipt_preview_mode = False
                self.receipt_idle_modal_open = False
            elif target == "stock":
                self.refresh_metrics()
            elif target == "web":
                cb = self.callbacks.get("web_status")
                if cb:
                    self.web_status = dict(cb())
            elif target == "patrol":
                cb = self.callbacks.get("on_enter_patrol")
                if cb:
                    cb()
                self.set_toast("已切入闭店值守（语音已暂停释放）", C_PURPLE, duration=2.5)
            return {"event": "nav", "page": target}

        if bid == "web_toggle":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
            cb = self.callbacks.get("web_toggle")
            if cb:
                try:
                    self.web_status = dict(cb())
                except Exception as exc:
                    self.set_toast(f"网页服务切换失败：{str(exc)[:20]}", C_RED, duration=3.0)
                    return {"event": "web_error", "error": str(exc)}
            else:
                was = bool(self.web_status.get("running"))
                self.web_status["running"] = not was
            running = bool(self.web_status.get("running"))
            msg = f"网页服务已开启 · 口令 {self.web_status.get('pin', '')}" if running else "网页服务已关闭（端口已释放）"
            self.set_toast(msg, C_GREEN if running else C_SLATE, duration=3.0)
            return {"event": "web_toggle", "running": running}

        if bid == "web_rotate":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("web_rotate")
            if cb:
                self.web_status = dict(cb())
            self.set_toast(f"口令已更新：{self.web_status.get('pin', '')}（旧会话已注销）", C_AMBER, duration=3.0)
            return {"event": "web_rotate", "pin": self.web_status.get("pin", "")}

        if bid == "web_refresh":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("web_status")
            if cb:
                self.web_status = dict(cb())
            self.set_toast("已刷新网页服务连接状态", C_BLUE, duration=1.6)
            return {"event": "web_refresh", "status": dict(self.web_status)}

        if bid == "toggle_voice":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("toggle_voice")
            if cb:
                new_state = str(cb())
                if not (new_state == "starting" and self.voice_state == "online"):
                    self.voice_state = new_state
            else:
                self.voice_state = "paused" if self.voice_state == "online" else "online"
            if self.voice_state in ("online", "starting"):
                tip = "O5 实时语音已开启（可连续对话）"
                tcol = C_GREEN
            elif self.voice_state == "standby":
                tip = f"已切回省流待唤醒（喊「{self.wake_primary_phrase}」即醒）"
                tcol = C_BLUE
            else:
                tip = "O5 语音已暂停（本地触控音已启用）"
                tcol = C_SLATE
            self.set_toast(tip, tcol, duration=2.6)
            return {"event": "toggle_voice", "voice_state": self.voice_state}

        # 2. 实时考勤动作
        if bid == "att_face_action":
            staff = self.active_staff()
            sid = staff["id"]
            if sid in self.enrolled_staff_ids:
                cb = self.callbacks.get("face_remove")
                if cb:
                    res = cb(sid)
                    if isinstance(res, dict) and "enrolled_ids" in res:
                        self.enrolled_staff_ids = set(res["enrolled_ids"])
                    else:
                        self.enrolled_staff_ids.discard(sid)
                else:
                    self.enrolled_staff_ids.discard(sid)
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                msg = f"已清除 {sid} {staff['name']} 本地人脸特征"
                self.attendance_last_msg = msg
                self.set_toast(msg, C_AMBER, duration=2.6)
                return {"event": "face_removed", "staff_id": sid}
            cb = self.callbacks.get("face_enroll")
            if cb:
                self._emit_feedback(x, y, btn=btn, ok=True, tone="shutter")
                cb(sid)
                self.attendance_last_msg = f"正在录入 {sid} {staff['name']} 人脸，请正视镜头..."
                self.set_toast(f"正在录入 {sid} 人脸（纯本地 NPU 存储）...", C_BLUE, duration=2.2)
                return {"event": "face_enroll_requested", "staff_id": sid}
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast("当前环境未连接板端 NPU 人脸引擎", C_AMBER, duration=2.2)
            return {"event": "face_enroll_unavailable"}

        if bid == "att_next_staff":
            if self.roster:
                self.staff_index = (self.staff_index + 1) % len(self.roster)
            staff = self.active_staff()
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.set_toast(f"已选工号：{staff['id']} {staff['name']}", C_BLUE, duration=1.8)
            return {"event": "staff_selected", "staff_id": staff["id"]}

        if bid == "att_toggle_sim":
            order = ("real", "sim_in", "sim_out")
            self.attendance_last_punched_id = None
            self.attendance_sim_mode = order[(order.index(self.attendance_sim_mode) + 1) % len(order)]
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            lbl = {"real": "已切回真实时刻", "sim_in": "已切至模拟签到窗 05:15", "sim_out": "已切至模拟签退窗 17:00"}[self.attendance_sim_mode]
            self.set_toast(lbl, C_AMBER if self.attendance_sim_mode != "real" else C_BLUE, duration=2.0)
            return {"event": "att_sim_mode", "mode": self.attendance_sim_mode}

        if bid in ("att_punch_in", "att_punch_out"):
            direction = "in" if bid == "att_punch_in" else "out"
            return self._do_attendance_punch(btn, x, y, direction)

        # 3. 拍单与核账动作
        if bid == "rcp_light":
            cb = self.callbacks.get("cycle_fill_light")
            if cb:
                self.fill_light_mode = str(cb())
            else:
                order = ("off", "soft", "bright")
                cur = self.fill_light_mode if self.fill_light_mode in order else "off"
                self.fill_light_mode = order[(order.index(cur) + 1) % len(order)]
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            tip = {
                "off": "前置补光灯已关闭",
                "soft": "前置补光灯：柔光档（防纸面反光）",
                "bright": "前置补光灯：强光档（暗光早市模式）",
            }.get(self.fill_light_mode, "已切换补光灯")
            self.set_toast(tip, C_AMBER if self.fill_light_mode != "off" else C_SLATE, duration=2.2)
            return {"event": "fill_light", "mode": self.fill_light_mode}

        if bid == "rcp_capture":
            has_pending = bool(self.stall_drafts_list or self.receipt_pending_list)
            # 若当前正停留在核对卡片上，点“拍照识别/重新拍单”必须先切回摄像头实时取景，绝不盲拍！
            if has_pending and not self.receipt_preview_mode:
                self.receipt_preview_mode = True
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                self.receipt_last_msg = "已重新打开取景框，对准单据后再点【拍照识别】"
                self.set_toast("已重新打开取景框，请对准单据后点击拍照", C_BLUE, duration=2.4)
                return {"event": "receipt_enter_preview"}
            self._emit_feedback(x, y, btn=btn, ok=True, tone="shutter")
            cb = self.callbacks.get("capture_receipt")
            if cb:
                cb()
                return {"event": "receipt_capture_started"}
            self.set_toast("当前无相机采集器", C_AMBER, duration=2.0)
            return {"event": "receipt_capture_noop"}

        if bid == "rcp_confirm":
            self.receipt_preview_mode = False
            return self._do_receipt_confirm(btn, x, y)

        if bid == "rcp_cancel":
            self.receipt_preview_mode = False
            return self._do_receipt_cancel(btn, x, y)

        if bid == "rcp_dedup":
            self.receipt_preview_mode = False
            return self._do_receipt_dedup(btn, x, y)

        if bid == "rcp_next":
            self._reload_pending_receipts()
            if self.receipt_preview_mode and (self.stall_drafts_list or self.receipt_pending_list):
                self.receipt_preview_mode = False
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                self.set_toast("已返回待核草稿卡片", C_BLUE, duration=1.6)
                return {"event": "receipt_show_draft", "count": len(self.stall_drafts_list) + len(self.receipt_pending_list)}
            if len(self.stall_drafts_list) > 1:
                self.stall_draft_idx = (self.stall_draft_idx + 1) % len(self.stall_drafts_list)
            elif len(self.receipt_pending_list) > 1:
                self.receipt_idx = (self.receipt_idx + 1) % len(self.receipt_pending_list)
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "receipt_next", "count": len(self.stall_drafts_list) + len(self.receipt_pending_list)}

        # 4. 闭店值守动作
        if bid == "pat_confirm_disarm":
            res = self.try_patrol_disarm(via="touch", record_denial=True)
            self._emit_feedback(x, y, btn=btn, ok=bool(res.get("ok")), tone="confirm" if res.get("ok") else "error")
            return res

        if bid == "pat_cancel_verify":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.cancel_patrol_face_verify(toast="已取消验证，继续保持闭店值守")
            return {"event": "patrol_verify_cancelled"}

        if bid == "pat_clone_voice":
            cb = self.callbacks.get("pat_clone_voice")
            if cb:
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                cb()
                return {"event": "pat_clone_voice_started"}
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast("当前环境未挂载声纹克隆服务", C_AMBER, duration=2.2)
            return {"event": "pat_clone_voice_noop"}

        if bid == "pat_toggle_sim":
            if not self.demo_mode:
                self.set_toast("请在独立演示库中模拟巡检", C_AMBER, duration=2.5)
                return {"event": "simulation_denied"}
            self.patrol_sim_night = not self.patrol_sim_night
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self.set_toast("模拟闭店已开启（不改系统时钟）" if self.patrol_sim_night else "已恢复真实闭店时段", C_AMBER, duration=2.0)
            return {"event": "patrol_sim", "sim_night": self.patrol_sim_night}

        if bid == "pat_once":
            self._emit_feedback(x, y, btn=btn, ok=True, tone="shutter")
            cb = self.callbacks.get("patrol_once")
            if cb:
                res = cb(sim_night=self.patrol_sim_night)
                self.refresh_metrics()
                return {"event": "patrol_once", "result": res}
            self.set_toast("单次巡检回调未挂载", C_AMBER, duration=2.0)
            return {"event": "patrol_once_noop"}

        if bid == "pat_toggle_auto":
            if self.patrol_auto_running and not self.has_any_enrolled_faces():
                return self.disarm_patrol_verified(staff_id="店长口令", via="touch")
            if self.patrol_auto_running:
                self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
                self.start_patrol_face_verify(msg="关闭定时闭店值守需验证员工人脸，请正对镜头")
                self.set_toast("停止闭店值守需员工人脸验证，请正对镜头", C_AMBER, duration=3.0)
                return {"event": "patrol_verify_required", "page": "patrol"}
            self.patrol_auto_running = not self.patrol_auto_running
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            cb = self.callbacks.get("patrol_toggle_auto")
            if cb:
                cb(self.patrol_auto_running, sim_night=self.patrol_sim_night)
            self.set_toast("定时闭店值守已开启" if self.patrol_auto_running else "定时闭店值守已停止", C_PURPLE, duration=2.0)
            return {"event": "patrol_auto", "running": self.patrol_auto_running}

        # 5. 门店库存与品种预设页动作
        if bid == "stk_restock_shortage":
            from src import chestnut_ops

            res = chestnut_ops.draft_shortage_restock(
                self.db_path, source="touch", now_fn=self._now_fn
            )
            if not res.get("has_shortage"):
                self._emit_feedback(x, y, btn=btn, ok=False, tone="tap")
                self.refresh_metrics()
                self.set_toast("当前所有品种现货充足，无需补欠库", C_GREEN, duration=2.4)
                return {"event": "stk_restock_empty", "result": res}
            self.page = "receipt"
            self.receipt_preview_mode = False
            self.receipt_idle_modal_open = False
            self._reload_pending_receipts()
            self.refresh_metrics()
            self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
            cnt = int(res.get("shortage_count", 0))
            msg = f"已生成 {cnt} 项欠库 1B 补录草稿，点【整单确认】一次补平"
            self.receipt_last_msg = msg
            self.set_toast(msg, C_GREEN, duration=3.6)
            return {"event": "stk_restock_drafted", "page": "receipt", "draft": res["draft"], "shortage_count": cnt}

        if bid == "stk_next":
            items = self.metrics.get("stock_items", [])
            if len(items) > 4:
                self.stock_page_offset = (self.stock_page_offset + 4) % len(items)
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "stk_next", "offset": self.stock_page_offset}

        if bid == "cat_next":
            from src import chestnut_ops
            total = len(chestnut_ops.load_catalog().get("varieties", []))
            if total > 4:
                self.catalog_page_offset = (self.catalog_page_offset + 4) % total
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            return {"event": "cat_next", "offset": self.catalog_page_offset}

        if bid in ("stk_count", "stk_confirm_order", "stk_refresh"):
            self._emit_feedback(x, y, btn=btn, ok=True, tone=btn.tone)
            cb = self.callbacks.get(bid)
            if cb:
                res = cb()
                self.refresh_metrics()
                return {"event": bid, "result": res}
            self.refresh_metrics()
            self.set_toast("门店板栗库存已刷新", C_AMBER, duration=1.8)
            return {"event": bid}

        return {"event": "unknown", "button": bid}

    def execute_attendance_punch(
        self,
        direction: str = "in",
        *,
        via: str = "touch",
        sim_mode: Optional[str] = None,
    ) -> dict:
        """统一执行人脸考勤核验与签到/签退落库（触屏与 O5 语音共用，绝不绕过人脸核验）。"""
        from src import face_id, receipt_flow
        from src.modules import attendance

        if sim_mode in ("real", "sim_in", "sim_out"):
            self.attendance_sim_mode = sim_mode
        staff = self.active_staff()
        moment, is_sim = self.attendance_effective_time()
        from src import store_data
        punch_db = store_data.demo_for(self.db_path) if is_sim and not self.demo_mode else self.db_path
        with self._lock:
            faces = list(self.attendance_faces)
            enrolled = set(self.enrolled_staff_ids)
            p_cnt = int(self.attendance_person_count)
        verdict = face_id.evaluate_face_attendance(
            staff["id"],
            faces=faces,
            enrolled_ids=enrolled,
            fallback_person_count=p_cnt,
        )
        action_zh = "签到" if direction == "in" else "签退"
        if verdict["mode"] == "face_id" and not verdict["allowed"] and verdict["reason"] in ("face_unregistered", "face_mismatch"):
            res = face_id.record_face_rejection(
                punch_db,
                staff_id=staff["id"],
                direction=direction,
                reason=str(verdict["reason"]),
                moment=moment,
                confidence=verdict.get("confidence"),
            )
            msg = f"{action_zh}拦截：{verdict['detail']}"
            self.attendance_last_msg = msg
            self.set_toast(msg, C_RED, duration=3.5)
            self.refresh_metrics()
            return {
                "event": "attendance_punch",
                "result": res,
                "verdict": verdict,
                "staff": staff,
                "is_sim": is_sim,
                "moment": moment,
                "ok": False,
                "message": msg,
            }

        present = bool(verdict["allowed"])
        face_conf = verdict.get("confidence")
        cb = self.callbacks.get("attendance_punch")
        if cb and not is_sim:
            res = cb(staff["id"], direction=direction, present=present, moment=moment, is_sim=is_sim)
        else:
            with receipt_flow.use_db(punch_db):
                res = attendance.punch(
                    staff["id"],
                    present=present,
                    confirmed=True,
                    direction=direction,
                    now=moment,
                    roster=self.roster,
                    confidence=face_conf,
                )
        sim_tag = "[模拟]" if is_sim else ""
        ok = False
        if res.get("recorded"):
            ok = True
            face_tag = f" 人脸{int(round(face_conf * 100))}%" if face_conf is not None else ""
            msg = f"{sim_tag}{staff['name']}{action_zh}成功（{res['status']} {res['clock_time'][:5]}{face_tag}）"
            self.attendance_last_msg = msg
            self.set_toast(msg, C_GREEN, duration=3.5)
        elif res.get("duplicate"):
            msg = f"{staff['name']}今日已{action_zh}，不重复写入"
            self.attendance_last_msg = msg
            self.set_toast(msg, C_AMBER, duration=3.0)
        else:
            reason_zh = {
                "outside_window": "非打卡时段",
                "absent": "未检测到单人在场",
                "unknown_staff": "未知工号",
                "unconfirmed": "缺少本人确认",
                "low_confidence": "人脸相似度偏低",
                "face_unregistered": "未录入人脸",
                "face_mismatch": "人脸与工号不符",
            }.get(res.get("reason"), str(res.get("reason")))
            msg = f"{action_zh}拦截：{reason_zh}"
            self.attendance_last_msg = msg
            self.set_toast(msg, C_RED, duration=3.2)
        self.refresh_metrics()
        return {
            "event": "attendance_punch",
            "result": res,
            "verdict": verdict,
            "staff": staff,
            "is_sim": is_sim,
            "moment": moment,
            "ok": ok,
            "message": msg,
        }

    def _do_attendance_punch(self, btn: Button, x: int, y: int, direction: str) -> dict:
        out = self.execute_attendance_punch(direction=direction, via="touch")
        ok = bool(out.get("ok"))
        self._emit_feedback(x, y, btn=btn, ok=ok, tone="confirm" if ok else "error")
        return {"event": "attendance_punch", "result": out["result"]}

    def _reload_pending_receipts(self) -> list[dict]:
        from src import chestnut_ops, receipt_flow

        try:
            self.stall_drafts_list = chestnut_ops.list_pending_drafts(self.db_path, now_fn=self._now_fn)
        except Exception:
            self.stall_drafts_list = []
        if self.stall_draft_idx >= len(self.stall_drafts_list):
            self.stall_draft_idx = 0
        cur_d = self.current_stall_draft()
        cur_id = cur_d.get("draft_id") if cur_d else None
        if cur_id != self._receipt_scroll_draft_id:
            self._receipt_scroll_draft_id = cur_id
            self.receipt_lines_scroll = 0
        elif cur_d is not None:
            max_s = max(0, len(cur_d.get("lines") or []) - 4)
            self.receipt_lines_scroll = max(0, min(max_s, self.receipt_lines_scroll))

        try:
            rows = receipt_flow.pending(self.now_dt().date().isoformat(), db_path=self.db_path)
        except Exception:
            rows = []
        self.receipt_pending_list = list(rows)
        if self.receipt_idx >= len(self.receipt_pending_list):
            self.receipt_idx = 0
        return self.receipt_pending_list

    def current_stall_draft(self) -> Optional[dict]:
        if not self.stall_drafts_list:
            return None
        return self.stall_drafts_list[self.stall_draft_idx % len(self.stall_drafts_list)]

    def current_pending_receipt(self) -> Optional[dict]:
        if not self.receipt_pending_list:
            return None
        return self.receipt_pending_list[self.receipt_idx % len(self.receipt_pending_list)]

    def return_home_if_receipt_empty(self) -> bool:
        """核对页草稿全部确认/取消清空后自动返回主页，避免误弹拍照取景框。"""
        with self._lock:
            if (
                self.page == "receipt"
                and not self.receipt_preview_mode
                and self.current_stall_draft() is None
                and self.current_pending_receipt() is None
            ):
                self.page = "home"
                cb = self.callbacks.get("on_leave_receipt")
                if cb:
                    try:
                        cb()
                    except Exception:
                        pass
                return True
            return False

    def _do_receipt_confirm(self, btn: Button, x: int, y: int) -> dict:
        from src import chestnut_ops, receipt_flow

        # 优先处理统一的板栗两阶段草稿（语音/手写单/打印单整单确认）
        draft = self.current_stall_draft()
        if draft is not None:
            try:
                res = chestnut_ops.confirm_draft(
                    self.db_path,
                    draft["draft_id"],
                    version=draft["version"],
                    confirmed_by="touch",
                    allow_duplicates=bool(draft.get("has_duplicates")),
                    include_stock_summary=False,
                    now_fn=self._now_fn,
                )
            except chestnut_ops.StallOpError as exc:
                self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
                self._reload_pending_receipts()
                msg = f"整单确认被拒：{exc}"
                self.receipt_last_msg = msg
                self.set_toast(msg, C_RED, duration=3.8)
                return {"event": "receipt_confirm_rejected", "error": str(exc), "draft_id": draft["draft_id"]}
            self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
            self._reload_pending_receipts()
            self.refresh_metrics()
            shortages = res.get("shortages") or []
            if shortages:
                cb_sh = self.callbacks.get("on_sale_shortages")
                if cb_sh:
                    try:
                        cb_sh(shortages, draft.get("summary", ""))
                    except Exception:
                        pass
                s0 = shortages[0]
                msg = f"已入账！提醒：{s0['variety_name']}账面缺{s0['need_pickup']:g}{s0['base_unit']}待补取货"
                self.set_toast(msg, C_AMBER, duration=4.2)
            else:
                msg = f"整单已入账 #{draft['draft_id']} · 今日销售 ¥{self.metrics['confirmed_sales_yuan']:.2f}"
                self.set_toast(msg, C_GREEN, duration=3.5)
            self.receipt_last_msg = msg
            self.return_home_if_receipt_empty()
            return {
                "event": "stall_draft_confirmed",
                "draft_id": draft["draft_id"],
                "shortages": shortages,
                "sales": self.metrics["confirmed_sales_yuan"],
            }

        row = self.current_pending_receipt()
        if row is None:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast("当前无待核草稿", C_AMBER, duration=2.0)
            return {"event": "receipt_confirm_empty"}
        try:
            receipt_flow.confirm(row["id"], db_path=self.db_path)
        except ValueError as exc:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            msg = f"确认被拒：{exc}"
            self.receipt_last_msg = msg
            self.set_toast(msg, C_RED, duration=3.8)
            return {"event": "receipt_confirm_rejected", "error": str(exc), "id": row["id"]}
        self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
        self._reload_pending_receipts()
        self.refresh_metrics()
        msg = f"已入账 {row.get('doc_no') or '#'+str(row['id'])} · 今日销售 ¥{self.metrics['confirmed_sales_yuan']:.2f}"
        self.receipt_last_msg = msg
        self.set_toast(msg, C_GREEN, duration=3.5)
        self.return_home_if_receipt_empty()
        return {"event": "receipt_confirmed", "id": row["id"], "sales": self.metrics["confirmed_sales_yuan"]}

    def _do_receipt_dedup(self, btn: Button, x: int, y: int) -> dict:
        from src import chestnut_ops

        draft = self.current_stall_draft()
        if draft is None:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast("当前无待核草稿", C_AMBER, duration=2.0)
            return {"event": "receipt_dedup_empty"}
        try:
            updated = chestnut_ops.edit_draft_line(
                self.db_path,
                draft["draft_id"],
                expected_version=draft["version"],
                action="remove_duplicates",
                now_fn=self._now_fn,
            )
        except chestnut_ops.StallOpError as exc:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast(str(exc), C_AMBER, duration=3.2)
            return {"event": "receipt_dedup_rejected", "error": str(exc)}
        self._emit_feedback(x, y, btn=btn, ok=True, tone="confirm")
        self.receipt_lines_scroll = 0
        self._reload_pending_receipts()
        self.refresh_metrics()
        removed = int(updated.get("removed_dup_count") or 0)
        left_n = len(updated.get("lines") or [])
        msg = f"已一键剔除 {removed} 条今日重复项，保留 {left_n} 条新账可确认入账"
        self.receipt_last_msg = msg
        self.set_toast(msg, C_GREEN, duration=3.5)
        return {"event": "receipt_deduped", "draft_id": draft["draft_id"], "removed": removed, "remaining": left_n}

    def _do_receipt_cancel(self, btn: Button, x: int, y: int) -> dict:
        from src import chestnut_ops, receipt_flow

        draft = self.current_stall_draft()
        if draft is not None:
            try:
                chestnut_ops.cancel_draft(self.db_path, draft["draft_id"])
            except chestnut_ops.StallOpError as exc:
                self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
                self.set_toast(f"取消失败：{exc}", C_RED, duration=2.8)
                return {"event": "receipt_cancel_rejected", "error": str(exc)}
            self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
            self._reload_pending_receipts()
            self.refresh_metrics()
            msg = f"已撤销草稿 #{draft['draft_id']}（未影响账本与库存）"
            self.receipt_last_msg = msg
            self.set_toast(msg, C_AMBER, duration=3.0)
            self.return_home_if_receipt_empty()
            return {"event": "stall_draft_cancelled", "draft_id": draft["draft_id"]}

        row = self.current_pending_receipt()
        if row is None:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            return {"event": "receipt_cancel_empty"}
        try:
            receipt_flow.cancel(row["id"], db_path=self.db_path)
        except ValueError as exc:
            self._emit_feedback(x, y, btn=btn, ok=False, tone="error")
            self.set_toast(f"取消失败：{exc}", C_RED, duration=2.8)
            return {"event": "receipt_cancel_rejected", "error": str(exc)}
        self._emit_feedback(x, y, btn=btn, ok=True, tone="tap")
        self._reload_pending_receipts()
        self.refresh_metrics()
        msg = f"已取消草稿 {row.get('doc_no') or '#'+str(row['id'])}（未计入销售）"
        self.receipt_last_msg = msg
        self.set_toast(msg, C_AMBER, duration=3.0)
        self.return_home_if_receipt_empty()
        return {"event": "receipt_cancelled", "id": row["id"]}
