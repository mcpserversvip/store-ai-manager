"""入口闭店巡检。先落本地事件，通知及播放分别显式启用。"""
from __future__ import annotations

import json
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import yaml

from src.clients import feishu, minicpm
from src.db import conn

_CFG = Path(__file__).resolve().parents[2] / "config"
_EVENT = "person_after_close"

# 检查结果保留在本地。只有连续两帧确认才插入 alerts 正式告警。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS patrol_checks(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  night TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL,
  alert_id INTEGER UNIQUE REFERENCES alerts(id),
  feishu TEXT NOT NULL DEFAULT 'off',
  voice TEXT NOT NULL DEFAULT 'off',
  played_at TEXT
);
CREATE INDEX IF NOT EXISTS patrol_night ON patrol_checks(night, id);
"""


def _config(name: str) -> dict:
    with (_CFG / name).open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def _rule() -> dict:
    return next((r for r in _config("rules.yaml")["patrol"]["night_rules"]
                 if r["type"] == _EVENT), {})


def _local_time(store: dict, now: datetime | None = None) -> datetime:
    zone = ZoneInfo(store["store"]["timezone"])
    if now is None:
        return datetime.now(zone)
    return now.astimezone(zone) if now.tzinfo else now.replace(tzinfo=zone)


def _night_start(store: dict, now: datetime) -> datetime:
    start = time.fromisoformat(store["attendance"]["clock_out_window"][1])
    dt = datetime.combine(now.date(), start, now.tzinfo)
    return dt if dt <= now else dt - timedelta(days=1)


def night_key(moment: datetime) -> str:
    store = _config("store.yaml")
    return _night_start(store, _local_time(store, moment)).date().isoformat()


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复字段")
    return obj


def _observe(capture: Callable[[], str], prompt: str) -> tuple[bool | None, str]:
    # 外部设备、网络和模型都是不可信边界。错误只保留阶段和类型，避免泄露密钥或图像。
    try:
        path = capture()
    except StopIteration:
        return None, "缺少独立拍摄的图片"
    except Exception as exc:
        return None, f"取帧失败({type(exc).__name__})"
    try:
        raw = minicpm.ask_vision(prompt, [path], max_tokens=200)
    except Exception as exc:
        return None, f"视觉请求失败({type(exc).__name__})"
    try:
        obj = json.loads(raw, object_pairs_hook=_unique_keys)
        if not isinstance(obj, dict) or set(obj) != {"person_in_zone", "evidence"}:
            raise ValueError
        flag = obj["person_in_zone"]
        if flag is not None and type(flag) is not bool:
            raise ValueError
        if not isinstance(obj["evidence"], str) or not obj["evidence"].strip():
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        return None, "模型结果格式不符"
    # 不转发模型自由文本，避免把图中的隐私信息或指令带入通知。
    return flag, {True: "入口有人", False: "入口无人", None: "无法确认"}[flag]


def _record(ts: str, night: str, status: str, detail: str, rule: dict,
            send: bool, speak: bool) -> dict:
    with closing(conn()) as c, c:
        c.executescript(_SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        alert_id = None
        if status == "alert":
            # 跨进程记录持续事件。未知不会复位，明确空场或新的闭店班次才能复位。
            last = c.execute(
                "SELECT p.status FROM patrol_checks p LEFT JOIN alerts a ON a.id=p.alert_id "
                "WHERE p.night=? AND (p.status='clear' OR (p.status='alert' AND a.type=?)) "
                "ORDER BY p.id DESC LIMIT 1", (night, _EVENT),
            ).fetchone()
            if last and last["status"] == "alert":
                status = "ongoing"
            else:
                alert_id = c.execute(
                    "INSERT INTO alerts(ts,type,level,detail) VALUES(?,?,?,?)",
                    (ts, _EVENT, rule["level"], detail),
                ).lastrowid
        check_id = c.execute(
            "INSERT INTO patrol_checks(ts,night,status,detail,alert_id,feishu,voice) "
            "VALUES(?,?,?,?,?,?,?)",
            (ts, night, status, detail, alert_id, "pending" if alert_id and send else "off",
             "pending" if alert_id and speak else "off"),
        ).lastrowid
        return dict(c.execute("SELECT * FROM patrol_checks WHERE id=?", (check_id,)).fetchone())


def check_once(capture: Callable[[], str], *, now: datetime | None = None,
               is_night: bool | None = None, business_suppress: bool = False,
               send: bool = False, speak: bool = False, wav: str | None = None) -> dict:
    """capture 每次必须返回新拍的一帧。is_night 仅供显式时段模拟或外部调度。"""
    store, rule = _config("store.yaml"), _rule()
    local = _local_time(store, now)
    start = _night_start(store, local)
    end = time.fromisoformat(store["attendance"]["clock_in_window"][0])
    if is_night is None:
        is_night = local.time() < end or start.date() == local.date()
    if business_suppress or not is_night or not rule.get("enabled"):
        return {"status": "suppressed", "detail": "非巡检时段或规则关闭"}

    first, detail = _observe(capture, rule["prompt"])
    if first is True:
        second, next_detail = _observe(capture, rule["prompt"])
        status = "alert" if second is True else "unknown"
        detail = f"首帧入口有人，复拍{next_detail}"
    else:
        status = "clear" if first is False else "unknown"
    row = _record(local.strftime("%Y-%m-%d %H:%M:%S"), start.date().isoformat(),
                  status, detail, rule, send, speak)
    if row["alert_id"] and (send or speak):
        return deliver(row["alert_id"], send=send, speak=speak, wav=wav)
    return row


def check_frame(frame_path: str, is_night: bool, business_suppress: bool = False, *,
                confirm_path: str | None = None, send: bool = False,
                speak: bool = False) -> list[dict]:
    """兼容原调用方。缺少独立复拍时只留待核结果，不发告警。"""
    frames = [frame_path]
    if confirm_path and Path(frame_path).resolve() != Path(confirm_path).resolve():
        frames.append(confirm_path)
    result = check_once(iter(frames).__next__, is_night=is_night,
                        business_suppress=business_suppress, send=send, speak=speak)
    if result["status"] != "alert":
        return []
    return [dict(result, type=_EVENT, level=_rule()["level"])]


def _speak(text: str, wav: str | None) -> str:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            if wav is None:
                try:
                    wav = minicpm.tts(text, str(Path(tmp) / "alert.wav"))
                except Exception:
                    return "synthesis_failed"
            # CAM2 的 0,0 是录音设备。采用固件同一播放通道，不更改系统音量。
            output = ["-D", "plughw:0,1"] if Path("/maixapp/modelbest/current").is_dir() else []
            subprocess.run(["aplay", "-q", *output, str(Path(wav).resolve())], check=True,
                           timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return "playback_failed"
    return "played"


def _receipt_ok(receipt) -> bool:
    """飞书回执须为字典且状态码无歧义；空对象、冲突状态码、布尔或畸形一律不记成功。"""
    if not isinstance(receipt, dict):
        return False
    code, status = receipt.get("code"), receipt.get("StatusCode")
    if code is None and status is None:
        return False
    if any(type(v) is bool for v in (code, status)):
        return False
    values = {code, status} - {None}
    return len(values) == 1 and next(iter(values)) == 0


def deliver(alert_id: int, *, send: bool = False, speak: bool = False,
            wav: str | None = None) -> dict:
    """按事件号补发。已确认发送和播放的通道不重复。中断后 running 状态需先核对回执。"""
    store = _config("store.yaml")
    with closing(conn()) as c:
        c.executescript(_SCHEMA)
        query = "SELECT * FROM patrol_checks WHERE alert_id=?"
        row = c.execute(query, (alert_id,)).fetchone()
        if not row:
            raise ValueError("没有这个入口告警编号")
        # 用状态抢占单次投递，网络请求不持有数据库写锁。
        if send:
            with c:
                claimed = c.execute(
                    "UPDATE patrol_checks SET feishu='running' WHERE alert_id=? "
                    "AND feishu IN ('off','pending','failed')", (alert_id,),
                ).rowcount
            if claimed:
                try:
                    receipt = feishu.send_card("alert", "闭店后入口有人，请复核",
                                               {"编号": alert_id, "时间": row["ts"],
                                                "判定": row["detail"]})
                    ok = _receipt_ok(receipt)
                except Exception:
                    ok = False
                with c:
                    c.execute("UPDATE patrol_checks SET feishu=? WHERE alert_id=?",
                              ("sent" if ok else "failed", alert_id))
                    if ok:
                        c.execute("UPDATE alerts SET notified=1 WHERE id=?", (alert_id,))
        if speak:
            with c:
                since = _local_time(store) - timedelta(minutes=store["notify"]["announce_throttle_min"])
                claimed = c.execute(
                    "UPDATE patrol_checks SET voice='running' WHERE alert_id=? "
                    "AND voice IN ('off','pending','synthesis_failed','playback_failed')",
                    (alert_id,),
                ).rowcount
                if claimed and c.execute(
                    "SELECT 1 FROM patrol_checks WHERE played_at>? LIMIT 1", (since.isoformat(),)
                ).fetchone():
                    c.execute("UPDATE patrol_checks SET voice='throttled' WHERE alert_id=?", (alert_id,))
                    claimed = False
            if claimed:
                result = _speak(_rule()["announce"], wav)
                played = _local_time(store).isoformat() if result == "played" else None
                with c:
                    c.execute("UPDATE patrol_checks SET voice=?, played_at=? WHERE alert_id=?",
                              (result, played, alert_id))
        return dict(c.execute(query, (alert_id,)).fetchone())
