#!/usr/bin/env python3
"""X04：闭店自主值守与优雅退出（前台可停独立进程，复用 patrol.check_once）。

契约（X04 卡）：
- 仅作前台可停的独立进程，绝不修改开机启动或系统时钟。
- 读取 config/store.yaml（闭店窗 [17:30, 04:45)、默认间隔 5 分钟）；支持注入时钟/休眠/停止事件。
- 17:30 起每 5 分钟采样一次（17:29–次日 04:46 无阻塞恰好 135 个抽样点），04:45 交回相机并退出。
- 预筛（prescreen）独立开关，默认关闭；开启且判定无变化时跳过模型调用，预筛异常不阻断主巡检。
- 单实例锁防止重复启动；相机占用（CameraBusy）忙碌延期且不删他人标记；时间跳变/错过周期绝不补发一串请求。
- 模型或取帧异常不中断后续周期；持续事件经 patrol_checks 跨重启去重；退出无残留。
- 明确标注 simulated_clock，绝不将离线模拟时钟算作真实值守。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
import threading
import time as _time
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import yaml

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src import db
from src.camera import CameraBusy, camera_session
from src.modules import patrol


class ShiftAlreadyRunning(RuntimeError):
    """已有值守实例持有锁，拒绝重复启动。"""


def load_shift_config(store_yaml: Optional[Path] = None) -> dict:
    """读取门店时区、闭店起止时刻与巡检间隔。"""
    path = Path(store_yaml) if store_yaml else _ROOT / "config" / "store.yaml"
    with path.open(encoding="utf-8") as handle:
        cfg = yaml.safe_load(handle)
    tz = ZoneInfo(cfg["store"]["timezone"])
    night_start = time.fromisoformat(cfg["attendance"]["clock_out_window"][1])  # 17:30
    night_end = time.fromisoformat(cfg["attendance"]["clock_in_window"][0])     # 04:45
    interval_min = int(cfg["schedule"]["patrol_interval_min"])                  # 5
    if interval_min <= 0:
        raise ValueError("patrol_interval_min 须为正整数")
    return {
        "tz": tz,
        "night_start": night_start,
        "night_end": night_end,
        "interval": timedelta(minutes=interval_min),
    }


def _to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)


def is_night_window(dt: datetime, cfg: dict) -> bool:
    """闭店窗口判定：[night_start, 24:00) U [00:00, night_end)，即 [17:30, 04:45)。"""
    local = _to_local(dt, cfg["tz"])
    t = local.time()
    return t >= cfg["night_start"] or t < cfg["night_end"]


def _next_slot_after(current: datetime, slot: datetime, interval: timedelta) -> tuple:
    """推进到严格晚于 current 或对齐 current 的下一计划点，避免时间跳变补发一串请求。"""
    if current <= slot:
        return slot, 0
    elapsed = current - slot
    missed = int(elapsed // interval)
    next_slot = slot + interval * missed
    if next_slot < current:
        next_slot += interval
    return next_slot, missed


def _shift_end_for(dt: datetime, cfg: dict) -> datetime:
    """计算包含 dt 的当夜值守交还时刻（04:45）；若 dt 在营业时段，取次日 04:45。"""
    local = _to_local(dt, cfg["tz"])
    end_today = datetime.combine(local.date(), cfg["night_end"], cfg["tz"])
    if local < end_today:
        return end_today
    return end_today + timedelta(days=1)


def _first_night_slot(dt: datetime, cfg: dict) -> datetime:
    """计算 >= dt 的首个有效闭店抽样点（例如 17:29 -> 17:30；17:30 -> 17:30）。"""
    local = _to_local(dt, cfg["tz"])
    if is_night_window(local, cfg):
        return local
    start_today = datetime.combine(local.date(), cfg["night_start"], cfg["tz"])
    if local <= start_today:
        return start_today
    return start_today + timedelta(days=1)


@contextmanager
def instance_lock(lock_path: Optional[Path]):
    """单实例进程锁：O_CREAT|O_EXCL 排他创建，只清自己持有的锁，不删他人锁。"""
    if lock_path is None:
        yield
        return
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}:{_time.monotonic_ns()}"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ShiftAlreadyRunning(f"值守锁已存在，拒绝重复启动：{path}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
        yield path
    finally:
        try:
            if path.is_file() and path.read_text(encoding="utf-8").strip() == token:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _default_camera_capture(temp_dir: Path) -> Callable[[], str]:
    counter = [0]

    def _grab() -> str:
        counter[0] += 1
        target = temp_dir / f"shift_{counter[0]}.jpg"
        with camera_session() as cam:
            if hasattr(cam, "skip_frames"):
                cam.skip_frames(20)
            jpeg = cam.read().to_jpeg(90).to_bytes()
        if not jpeg:
            raise RuntimeError("相机未返回图像")
        target.write_bytes(jpeg)
        return str(target)

    return _grab


def _interruptible_sleep(seconds: float, stop_event: threading.Event, slice_sec: float = 0.05) -> None:
    """可被停止信号及时中断的信号安全分段休眠（规避 PEP 475 下 time.sleep 自动重启吞 EINTR）。"""
    deadline = _time.monotonic() + max(0.0, seconds)
    while not stop_event.is_set():
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            break
        _time.sleep(min(remaining, slice_sec))


def run_shift(
    capture_factory: Callable[[datetime], Callable[[], str]],
    *,
    db_path: Path,
    clock: Optional[Callable[[], datetime]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    stop_event: Optional[threading.Event] = None,
    lock_path: Optional[Path] = None,
    store_yaml: Optional[Path] = None,
    prescreen: Optional[Callable[[datetime], bool]] = None,
    prescreen_enabled: bool = False,
    camera_busy_check: Optional[Callable[[], bool]] = None,
    send: bool = False,
    speak: bool = False,
    wav: Optional[str] = None,
    until: Optional[datetime] = None,
    max_ticks: Optional[int] = None,
) -> dict:
    """运行一个前台可停的闭店值守循环，至 04:45 交回相机、收到停止信号或到达 until。

    参数说明：
    - clock / sleep_fn：注入时钟与休眠（离线测试用；默认使用真实系统时钟与 time.sleep）。
    - prescreen_enabled：预筛独立开关，默认 False；仅开启且 prescreen(now) 返回 False 时跳过巡检。
    - camera_busy_check：可选忙碌探针，返回 True 时当轮忙碌延期，不抢占相机。
    - 绝不修改全局 db.DB_PATH 后遗留：finally 中无条件复原。
    """
    cfg = load_shift_config(store_yaml)
    tz = cfg["tz"]
    simulated_clock = clock is not None
    now_fn = clock if clock is not None else (lambda: datetime.now(tz))
    stopper = stop_event if stop_event is not None else threading.Event()
    sleeper = sleep_fn if sleep_fn is not None else (lambda sec: _interruptible_sleep(sec, stopper))
    interval: timedelta = cfg["interval"]

    events = []
    skipped_total = 0
    sampled = 0
    suppressed = 0
    deferred_busy = 0
    prescreen_skipped = 0
    errors = 0
    exit_reason = "completed"
    camera_handed_back = False

    original_db = db.DB_PATH
    with instance_lock(lock_path):
        db.DB_PATH = Path(db_path)
        try:
            start_now = _to_local(now_fn(), tz)
            shift_end = _shift_end_for(start_now, cfg)
            end_limit = _to_local(until, tz) if until is not None else shift_end
            hard_end = min(shift_end, end_limit)

            # 若起跑在营业时段（如 17:29），先记录一次营业抑制，绝不调用相机与模型
            if not is_night_window(start_now, cfg):
                suppressed += 1
                events.append({
                    "ts": start_now.isoformat(),
                    "action": "suppressed_business_hours",
                    "status": "suppressed",
                })
                next_slot = _first_night_slot(start_now, cfg)
            else:
                next_slot = start_now

            ticks = 0
            while not stopper.is_set():
                if max_ticks is not None and ticks >= max_ticks:
                    exit_reason = "max_ticks"
                    break

                current = _to_local(now_fn(), tz)
                if current >= hard_end:
                    if current >= shift_end:
                        camera_handed_back = True
                        exit_reason = "shift_end_handover"
                        events.append({
                            "ts": current.isoformat(),
                            "action": "handover_camera",
                            "status": "handover",
                        })
                    else:
                        exit_reason = "until_reached"
                    break

                if current < next_slot:
                    target = min(next_slot, hard_end)
                    wait_sec = (target - current).total_seconds()
                    if wait_sec > 0:
                        sleeper(wait_sec)
                    if stopper.is_set():
                        exit_reason = "stopped"
                        break
                    current = _to_local(now_fn(), tz)
                    if current >= hard_end:
                        if current >= shift_end:
                            camera_handed_back = True
                            exit_reason = "shift_end_handover"
                            events.append({
                                "ts": current.isoformat(),
                                "action": "handover_camera",
                                "status": "handover",
                            })
                        else:
                            exit_reason = "until_reached"
                        break
                    if current < next_slot:
                        continue  # 时钟回拨时继续等待至计划点，避免提前采样

                # 时间向前跳变或错过多个周期：绝不补发一串请求，只跳到当前点（记 skipped）
                if current - next_slot >= interval:
                    missed = int((current - next_slot) // interval)
                    skipped_total += missed
                    next_slot = next_slot + interval * missed
                    events.append({
                        "ts": current.isoformat(),
                        "action": "missed_cycles_skipped",
                        "missed": missed,
                    })

                if not is_night_window(current, cfg):
                    suppressed += 1
                    events.append({
                        "ts": current.isoformat(),
                        "action": "suppressed_business_hours",
                        "status": "suppressed",
                    })
                    next_slot = _first_night_slot(current, cfg)
                    ticks += 1
                    continue

                # 忙碌延期：外部相机占用时不抢占，延期到下一周期
                if camera_busy_check is not None and camera_busy_check():
                    deferred_busy += 1
                    events.append({
                        "ts": current.isoformat(),
                        "action": "deferred_busy",
                        "status": "busy",
                    })
                    next_slot = next_slot + interval
                    ticks += 1
                    continue

                # 预筛独立开关：默认关闭；仅显式开启且判定无需送检才跳过
                if prescreen_enabled and prescreen is not None:
                    try:
                        should_check = bool(prescreen(current))
                    except Exception as exc:
                        should_check = True  # 预筛异常安全回退至正常巡检
                        events.append({
                            "ts": current.isoformat(),
                            "action": "prescreen_error_fallback",
                            "error": type(exc).__name__,
                        })
                    if not should_check:
                        prescreen_skipped += 1
                        events.append({
                            "ts": current.isoformat(),
                            "action": "prescreen_skip",
                            "status": "skipped",
                        })
                        next_slot = next_slot + interval
                        ticks += 1
                        continue

                # 执行一次巡检（复用 patrol.check_once）；异常不中断后续周期
                try:
                    capture = capture_factory(current)
                    result = patrol.check_once(
                        capture, now=current, send=send, speak=speak, wav=wav,
                    )
                    if result.get("status") == "unknown" and "CameraBusy" in result.get("detail", ""):
                        deferred_busy += 1
                        events.append({
                            "ts": current.isoformat(),
                            "action": "deferred_busy",
                            "status": "busy",
                            "detail": result.get("detail", ""),
                        })
                    else:
                        sampled += 1
                        events.append({
                            "ts": current.isoformat(),
                            "action": "check_once",
                            "status": result.get("status"),
                            "alert_id": result.get("alert_id"),
                            "detail": result.get("detail", ""),
                        })
                except CameraBusy as exc:
                    deferred_busy += 1
                    events.append({
                        "ts": current.isoformat(),
                        "action": "deferred_busy",
                        "status": "busy",
                        "detail": str(exc),
                    })
                except Exception as exc:
                    errors += 1
                    events.append({
                        "ts": current.isoformat(),
                        "action": "error_continued",
                        "status": "error",
                        "error": type(exc).__name__,
                    })

                after = _to_local(now_fn(), tz)
                next_slot, extra_missed = _next_slot_after(after, next_slot + interval, interval)
                if extra_missed > 0:
                    skipped_total += extra_missed
                ticks += 1

            if stopper.is_set() and exit_reason == "completed":
                exit_reason = "stopped"
        finally:
            db.DB_PATH = original_db

    return {
        "simulated_clock": simulated_clock,
        "exit_reason": exit_reason,
        "camera_handed_back": camera_handed_back,
        "sampled_count": sampled,
        "suppressed_count": suppressed,
        "deferred_busy_count": deferred_busy,
        "prescreen_skipped_count": prescreen_skipped,
        "skipped_cycles": skipped_total,
        "error_count": errors,
        "events": events,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="独立巡检数据库路径（不默认覆盖 store.db）")
    parser.add_argument("--lock", type=Path, help="单实例锁文件路径（退出自动清理）")
    parser.add_argument("--prescreen", action="store_true", help="启用预筛开关（默认关闭）")
    parser.add_argument("--send", action="store_true", help="显式启用飞书通知（默认关闭）")
    parser.add_argument("--speak", action="store_true", help="显式启用播报（默认关闭）")
    parser.add_argument("--max-ticks", type=int, default=None, help="最多执行轮次（调试/短测用）")
    args = parser.parse_args(argv)

    stop_event = threading.Event()

    def _handle_stop(signum, _frame):
        stop_event.set()

    prev_int = signal.signal(signal.SIGINT, _handle_stop)
    prev_term = signal.signal(signal.SIGTERM, _handle_stop)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            summary = run_shift(
                lambda _now: _default_camera_capture(temp_dir),
                db_path=args.db,
                stop_event=stop_event,
                lock_path=args.lock,
                prescreen_enabled=args.prescreen,
                send=args.send,
                speak=args.speak,
                max_ticks=args.max_ticks,
            )
    except ShiftAlreadyRunning as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    out = {k: v for k, v in summary.items() if k != "events"}
    out["event_count"] = len(summary["events"])
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
