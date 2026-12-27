"""主动辅助考勤。正式记录只接受在册、在场且本人确认的打卡。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from src.db import conn

_STORE = Path(__file__).resolve().parents[2] / "config" / "store.yaml"
_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS attendance_attempts(
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    clock_time TEXT NOT NULL,
    staff_id TEXT,
    direction TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending','abnormal')),
    reason TEXT NOT NULL,
    confidence REAL
)
"""
_FINAL = "('normal','late','early_leave')"


def _settings(now: datetime | None, roster: list[dict] | None):
    cfg = yaml.safe_load(_STORE.read_text(encoding="utf-8"))
    zone = ZoneInfo(cfg["store"]["timezone"])
    if now is None:
        now = datetime.now(zone)
    elif now.tzinfo is not None:
        now = now.astimezone(zone)
    # 无时区的演示时刻按店铺当地时间处理。按秒记录和比较。
    local = now.replace(tzinfo=None, microsecond=0)
    staff = cfg["staff"] if roster is None else roster
    names = {person["id"]: person["name"] for person in staff}
    if len(names) != len(staff) or any(not isinstance(k, str) or not k.strip() for k in names):
        raise ValueError("花名册工号为空或重复")
    return cfg, local, names


def _window(cfg, direction):
    if direction not in ("in", "out"):
        raise ValueError("direction 必须是 in 或 out")
    start, end = map(time.fromisoformat, cfg["attendance"][f"clock_{direction}_window"])
    if start >= end:
        raise ValueError("本版考勤窗须在同一天内，结束时间应晚于开始")
    return start, end


def window_text():
    cfg = yaml.safe_load(_STORE.read_text(encoding="utf-8"))
    parts = []
    for direction, label in (("in", "签到"), ("out", "签退")):
        start, end = _window(cfg, direction)
        parts.append(f"{label}为{start:%H:%M}至{end:%H:%M}")
    return "，".join(parts)


def _active_direction(cfg, now):
    for direction in ("in", "out"):
        start, end = _window(cfg, direction)
        if start <= now.time() < end:
            return direction
    return None


def punch(staff_id: str | None, *, present: bool | None, confirmed: bool,
          direction: str | None = None, now: datetime | None = None,
          roster: list[dict] | None = None, confidence: float | None = None,
          grace_minutes: int | None = None, threshold: float | None = None,
          use_camera: bool = False) -> dict:
    """在本地选择工号后签到或签退。手选工号不生成虚构置信度。

    present 为现场核对结果。use_camera=True 时由板端 YOLO 代为检查。
    confirmed 由当前操作的用户明确给出，无法确认的尝试只留待核记录。
    """
    cfg, moment, names = _settings(now, roster)
    policy = cfg["attendance"]
    grace = policy["grace_minutes"] if grace_minutes is None else grace_minutes
    threshold = policy["confidence_threshold"] if threshold is None else threshold
    if type(grace) is not int or grace < 0 or not 0 <= threshold <= 1:
        raise ValueError("考勤宽限分钟数或置信度阈值不合法")
    if direction not in (None, "in", "out"):
        raise ValueError("direction 必须是 in 或 out")
    active = _active_direction(cfg, moment)
    direction = direction or active
    known = isinstance(staff_id, str) and staff_id in names
    if use_camera and known and active is not None and direction == active:
        try:
            present = yolo_precheck()
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
            present = None

    invalid_score = confidence is not None and (
        type(confidence) not in (int, float) or not 0 <= confidence <= 1
    )
    if invalid_score:
        confidence = None

    status = "normal"
    reason = None
    if not active or direction != active:
        status, reason = "abnormal", "outside_window"
    elif not known:
        status, reason = "abnormal", "unknown_staff"
    elif present is not True:
        status, reason = "abnormal", "absent" if present is False else "presence_unknown"
    elif invalid_score or (confidence is not None and confidence < threshold):
        status, reason = "pending", "low_confidence"
    elif confirmed is not True:
        status, reason = "pending", "unconfirmed"
    elif direction == "in":
        opening = time.fromisoformat(cfg["store"]["business_hours"]["open"])
        if moment > datetime.combine(moment.date(), opening) + timedelta(minutes=grace):
            status = "late"

    result = dict(date=moment.date().isoformat(), clock_time=moment.time().isoformat(),
                  staff_id=staff_id if known else None, staff_name=names[staff_id] if known else None,
                  direction=direction, status=status, confidence=confidence, frame_path=None,
                  reason=reason, recorded=False, duplicate=False)
    with closing(conn()) as c, c:
        # 在查重前取得写锁。旧库即使有历史重复记录也无需重建或删除。
        c.execute("BEGIN IMMEDIATE")
        if reason:
            c.execute(_ATTEMPTS)
            cursor = c.execute(
                "INSERT INTO attendance_attempts(date,clock_time,staff_id,direction,status,reason,confidence) "
                "VALUES(:date,:clock_time,:staff_id,:direction,:status,:reason,:confidence)", result)
            result["attempt_id"] = cursor.lastrowid
            return result
        first = c.execute(
            "SELECT id,clock_time,status,confidence FROM attendance "
            "WHERE date=:date AND staff_id=:staff_id AND direction=:direction "
            f"AND status IN {_FINAL} ORDER BY clock_time,id LIMIT 1", result).fetchone()
        if first is not None:
            result.update(dict(first), duplicate=True, reason="already_recorded")
            return result
        cursor = c.execute(
            "INSERT INTO attendance(date,staff_id,staff_name,direction,clock_time,status,confidence) "
            "VALUES(:date,:staff_id,:staff_name,:direction,:clock_time,:status,:confidence)", result)
        result.update(id=cursor.lastrowid, recorded=True)
        return result


def missing_punches(direction: str = "in", *, now: datetime | None = None,
                    roster: list[dict] | None = None) -> dict:
    """按当班名单查当天缺卡。待核单列，窗口结束前不产生缺卡。"""
    cfg, moment, names = _settings(now, roster)
    _, end = _window(cfg, direction)
    due = moment.time() >= end
    day = moment.date().isoformat()
    params = day, direction
    with closing(conn()) as c, c:
        c.execute(_ATTEMPTS)
        c.execute("BEGIN")
        rows = c.execute("SELECT staff_id,status FROM attendance WHERE date=? AND direction=? "
                         "UNION ALL SELECT staff_id,status FROM attendance_attempts "
                         "WHERE date=? AND direction=?", params * 2).fetchall()
    done = {r["staff_id"] for r in rows if r["status"] in ("normal", "late", "early_leave")}
    pending = {r["staff_id"] for r in rows if r["status"] == "pending"}
    unseen = sorted(names.keys() - done - pending)
    return dict(date=day, direction=direction, due=due,
                missing=unseen if due else [], not_due=[] if due else unseen,
                pending=sorted((names.keys() & pending) - done),
                recorded=sorted(names.keys() & done))


def clock_in(frame_path: str, roster: list[dict], grace_minutes: int | None = None,
             threshold: float | None = None, now: datetime | None = None, *,
             staff_id: str | None = None, present: bool | None = None,
             confirmed: bool = False, allow_cloud: bool = False) -> dict:
    """兼容旧签名。默认不读取、不上传照片，云端候选只在显式授权后获取。"""
    cfg, local, _ = _settings(now, roster)
    confidence = None
    if (allow_cloud is True and staff_id is None and present is True
            and _active_direction(cfg, local) == "in"):
        staff_id, confidence = _cloud_candidate(frame_path, roster)
    return punch(staff_id, present=present, confirmed=confirmed, direction="in",
                 roster=roster, confidence=confidence, now=local,
                 grace_minutes=grace_minutes, threshold=threshold)


def _cloud_candidate(frame_path, roster):
    photos = [(person["id"], path) for person in roster
              for path in person.get("reference_photos", []) if Path(path).is_file()]
    if not photos or not Path(frame_path).is_file():
        return None, None
    from src.clients import minicpm

    ids, paths = zip(*photos)
    prompt = ("参考照依次对应工号 " + json.dumps(ids, ensure_ascii=False)
              + '。判断最后一张现场照匹配的工号，不明确填 null。'
                '只返回 JSON {"match": null, "confidence": 0.0}，分值 0 至 1。')
    try:
        reply = minicpm.ask_vision(prompt, [*paths, frame_path], max_tokens=400)
        candidate = minicpm.extract_json(reply)
    except (ValueError, RuntimeError, OSError):
        return None, None
    if not isinstance(candidate, dict) or candidate.get("match") not in ids:
        return None, None
    score = candidate.get("confidence")
    if type(score) not in (float, int) or not 0 <= score <= 1:
        return None, None
    return candidate["match"], score


def yolo_precheck(frame_path: str | None = None) -> bool | None:
    """板端只验证有人，不识别身份。多人或现场帧不一致返回未知，不落图。"""
    from maix import nn

    detector = nn.YOLO11(model="/root/models/yolo11n.mud", dual_buff=False)
    if "person" not in detector.labels:
        raise RuntimeError("本地检测模型没有 person 类别")

    def exactly_one(image):
        if image is None:
            raise RuntimeError("读取现场画面失败")
        objects = detector.detect(image, conf_th=0.5, iou_th=0.45)
        count = sum(detector.labels[obj.class_id] == "person" for obj in objects)
        return None if count > 1 else count == 1

    if frame_path is not None:
        from maix import image
        return exactly_one(image.load(frame_path))

    from src.camera import camera_session

    with camera_session(detector.input_width(), detector.input_height(), detector.input_format()) as cam:
        if hasattr(cam, "skip_frames"):
            cam.skip_frames(20)  # 等待 MaixCAM AE 收敛，避免首帧过曝导致双帧不一致
        first = exactly_one(cam.read())
        second = exactly_one(cam.read())
        return first if first is second else None
