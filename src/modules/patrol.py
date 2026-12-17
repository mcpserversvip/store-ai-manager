"""模块2 异常巡检告警（D10 夜巡 5 分钟/帧 + D6 VoxCPM2 播报 + 节流）。"""
from __future__ import annotations  # py3.9 兼容
from datetime import datetime

import yaml
from pathlib import Path

from src.clients import minicpm, feishu
from src.db import conn

_CFG = Path(__file__).resolve().parent.parent.parent / "config"
_last_announce: dict[str, str] = {}  # type -> ts，播报节流用（D6：同类告警 10 分钟内不重复）


def _load_rules() -> dict:
    with open(_CFG / "rules.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["patrol"]


def check_frame(frame_path: str, is_night: bool, business_suppress: bool = False) -> list[dict]:
    """一帧巡检：按规则集逐条判定，命中→写 alerts 表→推飞书卡（夜间）/仅记录。"""
    rules = _load_rules()
    fired = []
    for rule in rules.get("night_rules" if is_night else [], []):
        if not rule.get("enabled") or not rule.get("prompt"):
            continue
        if business_suppress and rule["type"] in rules.get("business_hours_suppress", []):
            continue
        out = minicpm.ask_vision(rule["prompt"], [frame_path], max_tokens=300)
        # 判定语义：模型回答里出现肯定信号即命中（prompt 已约束为可判定问句）
        hit = any(k in out for k in ("是", "有", "检测到")) and not any(k in out for k in ("否", "没有", "无"))
        if not hit:
            continue
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with conn() as c:
            c.execute("INSERT INTO alerts(ts,type,level,detail,frame_path) VALUES(?,?,?,?,?)",
                      (ts, rule["type"], rule["level"], out[:500], frame_path))
        fired.append({"type": rule["type"], "level": rule["level"], "detail": out[:200], "ts": ts})
        _push_alert(rule, out, ts)
    return fired


def _push_alert(rule: dict, detail: str, ts: str):
    """飞书告警卡 + 播报节流（同类 10 分钟内只推一次卡、播一次音）。"""
    last = _last_announce.get(rule["type"])
    if last and (datetime.now() - datetime.fromisoformat(last)).total_seconds() < 600:
        return
    _last_announce[rule["type"]] = datetime.now().isoformat()
    feishu.send_card(
        "alert",
        f"🚨 档口告警（{rule['level']}）：{rule['type']}",
        {"时间": ts, "类型": rule["type"], "模型判定": detail[:150]},
        announce_text=rule.get("announce"),
    )