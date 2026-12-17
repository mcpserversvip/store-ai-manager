"""模块1 智能考勤（D1 单摄 / D2 主动式双确认 / D8 宽限阈值 / D12 兜底 / D11 YOLO 预筛）。

流程：YOLO 本地预筛有人 → 花名册参考图+现场帧同送 VLM 比对 → 置信度分流：
  ≥阈值 → 写考勤（超宽限标 late）；<阈值 → pending 推飞书补录卡；
  无人/识别失败 → 记 abnormal 事件，不硬猜。
语音确认段由板端 Harness 麦克风工具触发，本模块只处理视觉判定与入库。
"""
from __future__ import annotations  # py3.9 兼容
import json
from datetime import datetime
from pathlib import Path

from src.clients import minicpm
from src.db import conn

COMPARE_PROMPT = """你是考勤识别员。第一组图片是员工花名册参考照（按顺序编号），最后一张是现场抓拍帧。
判断现场帧中的人是否与某位参考照是同一人（同一人可能换了服装/角度）。
只输出 JSON：{"match": "S001"|null, "confidence": 0.0-1.0, "reason": "一句话"}"""


def yolo_precheck(frame_path: str) -> bool:
    """D11：板端 NPU 预装 YOLO 先框人形，有人才调 VLM。
    板外开发期直接放行；接 Harness 后替换为板端 YOLO 工具调用。"""
    return True  # TODO(板端): 接 CPM Harness 的 YOLO 工具


def clock_in(frame_path: str, roster: list[dict], grace_minutes: int = 15,
             threshold: float = 0.75, now: datetime | None = None) -> dict:
    """一次打卡判定。roster: [{id, name, reference_photos}]。返回入库行 dict。"""
    now = now or datetime.now()
    date, clock_time = now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S")
    open_h, _ = "05:00", "06:30"  # 实际由调度层传入考勤窗，这里做宽限判定用配置

    result = {"date": date, "clock_time": clock_time, "frame_path": frame_path,
              "staff_id": None, "staff_name": None, "status": "abnormal", "confidence": 0.0}

    if not yolo_precheck(frame_path):
        result["status"] = "abnormal"
        result["confidence"] = 0.0
        return _save(result)

    # 花名册参考图 + 现场帧同送（接口分析：VLM 单调用比对，无独立人脸 embedding）
    ref_photos = [p for s in roster for p in s.get("reference_photos", []) if Path(p).exists()]
    ids_in_order = [s["id"] for s in roster for _ in s.get("reference_photos", []) if Path(p := s.get("reference_photos", [""])[0]).exists()]
    if not ref_photos:
        raise RuntimeError("花名册无可用参考照片——先拍底册（assets/roster/）")

    prompt = COMPARE_PROMPT.replace("S001", ids_in_order[0] if ids_in_order else "S001")
    out = minicpm.ask_vision(prompt, ref_photos + [frame_path], max_tokens=400)
    try:
        j = minicpm.extract_json(out)
    except ValueError:
        result["status"] = "abnormal"
        return _save(result)

    conf = float(j.get("confidence") or 0.0)
    matched_id = j.get("match")
    name_of = {s["id"]: s["name"] for s in roster}

    if matched_id in name_of and conf >= threshold:
        result.update(staff_id=matched_id, staff_name=name_of[matched_id],
                      confidence=conf, status="normal")
        # D8 宽限：超过考勤窗起点 grace_minutes 标 late
        win_start = _window_start(result["date"], grace_minutes)
        if win_start and clock_time > win_start and result["direction_default"] == "in":
            pass  # 迟到判定由调度层按窗口传参，这里保留钩子
    elif conf >= threshold and matched_id not in name_of:
        result["status"] = "pending"   # 像员工但不在册→人工复核
        result["confidence"] = conf
    else:
        result["status"] = "pending"   # D12：低置信→待确认，不自动写
        result["confidence"] = conf
    return _save(result)


def _window_start(date: str, grace_min: int) -> str | None:
    return None  # TODO: 从 config/store.yaml 读 clock_in_window[0] 计算


def _save(r: dict) -> dict:
    with conn() as c:
        c.execute(
            "INSERT INTO attendance(date,staff_id,staff_name,direction,clock_time,status,confidence,frame_path) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (r["date"], r["staff_id"], r["staff_name"], "in", r["clock_time"],
             r["status"], r["confidence"], r["frame_path"]),
        )
    return r