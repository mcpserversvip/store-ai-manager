#!/usr/bin/env python3
"""松果 CAM（MaixCAM2 / AX630C）端侧 NPU 人脸识别考勤模块（100% 本地离线，零人像上传云端）。

硬件与模型实测基线（2026-12-25）：
- 人脸检测 + 5 点关键点：/root/models/yolov8n_face.mud（3.2 MB）
- 人脸特征比对：/root/models/insghtface_webface_r50.mud（InsightFace ResNet50，43 MB）
- 板端实测：加载 0.83s、推理 10.5ms（~95 FPS）、Linux 内存仅增 ~0.8 MiB（权重驻 NPU CMM），离开打卡页自动释放；
- 特征向量仅保存在设备私有目录 `<db_dir>/faces.bin`（权限 0o600），绝不进入代码仓库、绝不上传云端。
"""
from __future__ import annotations

import gc
import os
import sqlite3
import struct
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

DETECT_MODEL_DEFAULT = "/root/models/yolov8n_face.mud"
FEATURE_MODEL_DEFAULT = "/root/models/insghtface_webface_r50.mud"
DEFAULT_COMPARE_TH = 0.78


@dataclass(frozen=True)
class FaceMatch:
    box: tuple[int, int, int, int]
    staff_id: Optional[str]
    score: float
    known: bool
    points: tuple[int, ...] = ()

    def to_dict(self) -> dict:
        return {
            "box": self.box,
            "staff_id": self.staff_id,
            "score": round(float(self.score), 3),
            "known": bool(self.known),
            "points": list(self.points),
        }


def faces_path_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "faces.bin"


def read_enrolled_ids_from_file(faces_path: Path) -> set[str]:
    """零 NPU 开销快速解析 MaixPy `faces.bin` 中已录入的员工工号集合（格式：<label>\\0 + uint16_le(dim) + dim*float32）。"""
    p = Path(faces_path)
    if not p.is_file():
        return set()
    try:
        data = p.read_bytes()
    except OSError:
        return set()
    if not data:
        return set()
    ids: set[str] = set()
    pos = 0
    total = len(data)
    while pos < total:
        nul = data.find(b"\x00", pos)
        if nul <= pos or nul + 3 > total:
            break
        try:
            label = data[pos:nul].decode("utf-8").strip()
        except UnicodeDecodeError:
            break
        dim = struct.unpack_from("<H", data, nul + 1)[0]
        feat_bytes = dim * 4
        nxt = nul + 3 + feat_bytes
        if not (1 <= dim <= 4096) or nxt > total:
            break
        if label and label.lower() != "unknown":
            ids.add(label)
        pos = nxt
    return ids


def evaluate_face_attendance(
    selected_staff_id: str,
    *,
    faces: list[dict],
    enrolled_ids: set[str],
    fallback_person_count: int = 0,
) -> dict:
    """纯业务逻辑核验：结合已录入人脸库与当前检测结果，决定是否允许签到/签退。

    规则：
    1. 若已启用人脸库（enrolled_ids 非空）：
       - 画面无人（0 脸）或多人（>1 脸） -> 拒绝（reason='absent'）；
       - 画面单人但为未录入人脸（known=False） -> 拒绝（reason='face_unregistered'）；
       - 画面单人识别为另一名员工（staff_id != selected_staff_id） -> 拒绝（reason='face_mismatch'）；
       - 画面单人且精准匹配 selected_staff_id -> 放行（mode='face_id'，附真实 NPU 相似度 confidence）。
    2. 若尚未录入任何人（enrolled_ids 为空）：
       - 优雅回退至原有单人在场辅助签到逻辑（1 脸或 fallback_person_count == 1 放行，mode='presence_only'）。
    """
    n_faces = len(faces)
    if enrolled_ids:
        if n_faces != 1:
            return {
                "allowed": False,
                "mode": "face_id",
                "reason": "absent",
                "detail": "未检测到单人正脸" if n_faces == 0 else f"检测到 {n_faces} 张人脸，请单人打卡",
                "confidence": None,
                "matched_staff_id": None,
            }
        f0 = faces[0]
        if not f0.get("known") or not f0.get("staff_id"):
            return {
                "allowed": False,
                "mode": "face_id",
                "reason": "face_unregistered",
                "detail": "未录入人脸，禁止代打卡（请先点顶栏录入本人人脸）",
                "confidence": round(float(f0.get("score") or 0.0), 3),
                "matched_staff_id": None,
            }
        matched = str(f0["staff_id"])
        score = round(float(f0.get("score") or 0.0), 3)
        if matched != selected_staff_id:
            return {
                "allowed": False,
                "mode": "face_id",
                "reason": "face_mismatch",
                "detail": f"人脸识别为 {matched}，与所选工号 {selected_staff_id} 不符",
                "confidence": score,
                "matched_staff_id": matched,
            }
        return {
            "allowed": True,
            "mode": "face_id",
            "reason": None,
            "detail": f"端侧人脸核验通过（{matched} · {int(round(score * 100))}%）",
            "confidence": score,
            "matched_staff_id": matched,
        }

    # 尚未录入任何员工人脸时，平滑兼容原有单人在场辅助考勤
    present = (n_faces == 1) or (n_faces == 0 and int(fallback_person_count) == 1)
    return {
        "allowed": bool(present),
        "mode": "presence_only",
        "reason": None if present else "absent",
        "detail": "单人在场（未录人脸，辅助模式）" if present else "未检测到单人在场",
        "confidence": None,
        "matched_staff_id": None,
    }


def evaluate_staff_face_verification(
    *,
    faces: list[dict],
    enrolled_ids: set[str],
) -> dict:
    """员工身份人脸核验（用于关闭闭店值守等敏感安全操作，要求至少已录入 1 名员工人脸且画面单人命中）。"""
    if not enrolled_ids:
        return {
            "verified": False,
            "reason": "no_enrolled_faces",
            "detail": "尚未录入任何员工人脸，请先在【实时打卡】录入员工人脸",
            "staff_id": None,
            "confidence": None,
        }
    n_faces = len(faces)
    if n_faces == 0:
        return {
            "verified": False,
            "reason": "no_face",
            "detail": "未检测到正脸，请由已录入员工正对镜头验证",
            "staff_id": None,
            "confidence": None,
        }
    if n_faces > 1:
        return {
            "verified": False,
            "reason": "multiple_faces",
            "detail": f"检测到 {n_faces} 张人脸，请仅由一位员工正对镜头验证",
            "staff_id": None,
            "confidence": None,
        }
    f0 = faces[0]
    score = round(float(f0.get("score") or 0.0), 3)
    matched = str(f0.get("staff_id") or "").strip()
    if not f0.get("known") or not matched or matched not in enrolled_ids:
        return {
            "verified": False,
            "reason": "face_unregistered",
            "detail": "未识别到已录入员工人脸，拒绝关闭闭店值守",
            "staff_id": None,
            "confidence": score,
        }
    return {
        "verified": True,
        "reason": None,
        "detail": f"员工人脸核验通过（{matched} · {int(round(score * 100))}%）",
        "staff_id": matched,
        "confidence": score,
    }


def record_patrol_disarm_audit(
    db_path: Path,
    *,
    verified: bool,
    staff_id: Optional[str],
    staff_name: str = "",
    reason: str = "",
    confidence: Optional[float] = None,
    moment: datetime,
    via: str = "voice",
) -> dict:
    """将闭店值守人脸核验解除（通过或拒绝）真实记入 patrol_checks 审计日志。"""
    ts = moment.replace(microsecond=0).isoformat()
    from src.modules.patrol import night_key
    night = night_key(moment)
    via_zh = {"voice": "语音", "face_auto": "刷脸", "touch": "触屏"}.get(via, via or "触屏")
    if verified:
        status = "disarmed"
        pct = f" {int(round(confidence * 100))}%" if confidence is not None else ""
        who = f"{staff_id or ''} {staff_name}".strip() or "已录入员工"
        detail = f"[值守解除·{via_zh}] {who}{pct} 本机口令验证通过，已关闭闭店值守"
    else:
        status = "disarm_denied"
        pct = f" ({int(round(confidence * 100))}%)" if confidence is not None else ""
        detail = f"[人脸核验拦截·{via_zh}] {reason or '未录入人脸'}{pct}，拒绝关闭闭店值守"
    with closing(sqlite3.connect(Path(db_path), timeout=10)) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS patrol_checks(
                 id INTEGER PRIMARY KEY,
                 ts TEXT NOT NULL,
                 night TEXT NOT NULL,
                 status TEXT NOT NULL,
                 detail TEXT NOT NULL,
                 alert_id INTEGER UNIQUE REFERENCES alerts(id),
                 feishu TEXT NOT NULL DEFAULT 'off',
                 voice TEXT NOT NULL DEFAULT 'off',
                 played_at TEXT
               )"""
        )
        cur = c.execute(
            "INSERT INTO patrol_checks(ts, night, status, detail, alert_id, feishu, voice) "
            "VALUES (?, ?, ?, ?, NULL, 'off', 'off')",
            (ts, night, status, detail),
        )
        c.commit()
        cid = int(cur.lastrowid)
    return {
        "check_id": cid,
        "ts": ts,
        "night": night,
        "status": status,
        "detail": detail,
        "verified": bool(verified),
    }


def record_face_rejection(
    db_path: Path,
    *,
    staff_id: str,
    direction: str,
    reason: str,
    moment: datetime,
    confidence: Optional[float] = None,
) -> dict:
    """将人脸不符/未录入拦截真实记入 attendance_attempts 审计表（正式 attendance 表 0 写入）。"""
    day = moment.date().isoformat()
    clk = moment.replace(microsecond=0).time().isoformat()
    with closing(sqlite3.connect(Path(db_path), timeout=10)) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS attendance_attempts(
                 id INTEGER PRIMARY KEY,
                 date TEXT NOT NULL,
                 clock_time TEXT NOT NULL,
                 staff_id TEXT,
                 direction TEXT,
                 status TEXT NOT NULL CHECK(status IN ('pending','abnormal')),
                 reason TEXT NOT NULL,
                 confidence REAL
               )"""
        )
        cur = c.execute(
            "INSERT INTO attendance_attempts(date,clock_time,staff_id,direction,status,reason,confidence) "
            "VALUES(?,?,?,?,'abnormal',?,?)",
            (day, clk, staff_id, direction, reason, confidence),
        )
        c.commit()
        aid = int(cur.lastrowid)
    return {
        "date": day,
        "clock_time": clk,
        "staff_id": staff_id,
        "direction": direction,
        "status": "abnormal",
        "reason": reason,
        "confidence": confidence,
        "recorded": False,
        "duplicate": False,
        "attempt_id": aid,
    }


class BoardFaceRecognizer:
    """MaixCAM2 端侧 NPU 人脸识别按需管理器（进打卡页加载、离页释放，特征私有存 faces.bin）。"""

    def __init__(
        self,
        faces_path: Path,
        *,
        detect_model: str = DETECT_MODEL_DEFAULT,
        feature_model: str = FEATURE_MODEL_DEFAULT,
        compare_th: float = DEFAULT_COMPARE_TH,
    ) -> None:
        self.faces_path = Path(faces_path)
        self.detect_model = detect_model
        self.feature_model = feature_model
        self.compare_th = float(compare_th)
        self._rec = None
        self.available: bool = (
            Path(self.detect_model).is_file() and Path(self.feature_model).is_file()
        )
        # 启动时零 NPU 开销从 faces.bin 预读已录入工号，避免未进打卡页前网页端误显示“未录人脸”
        self._enrolled: set[str] = read_enrolled_ids_from_file(self.faces_path)

    @property
    def is_loaded(self) -> bool:
        return self._rec is not None

    @property
    def enrolled_ids(self) -> set[str]:
        return set(self._enrolled)

    def has_saved_faces_file(self) -> bool:
        try:
            return self.faces_path.is_file() and self.faces_path.stat().st_size > 0
        except OSError:
            return False

    def _refresh_labels(self) -> set[str]:
        if self._rec is None:
            return set(self._enrolled)
        try:
            # labels[0] 恒为 'unknown'，后续为已录入工号
            self._enrolled = {str(lbl) for lbl in list(self._rec.labels)[1:] if str(lbl).strip()}
        except Exception:
            pass
        return set(self._enrolled)

    def _save_secure(self) -> None:
        if self._rec is None:
            return
        self.faces_path.parent.mkdir(parents=True, exist_ok=True)
        self._rec.save_faces(str(self.faces_path))
        try:
            if self.faces_path.is_file():
                os.chmod(self.faces_path, 0o600)
        except OSError:
            pass

    def open(self) -> bool:
        if self._rec is not None:
            return True
        if not self.available:
            return False
        try:
            from maix import nn

            rec = nn.FaceRecognizer(
                detect_model=self.detect_model,
                feature_model=self.feature_model,
                dual_buff=False,
            )
            if self.faces_path.is_file():
                try:
                    rec.load_faces(str(self.faces_path))
                except Exception:
                    pass
            self._rec = rec
            self._refresh_labels()
            return True
        except Exception:
            self._rec = None
            return False

    def close(self) -> None:
        if self._rec is not None:
            self._rec = None
            gc.collect()

    def recognize_frame(self, frame, *, get_feature: bool = False) -> tuple[list[dict], list]:
        """对单帧 MaixPy Image 做 NPU 人脸检测与身份比对，返回结构化列表与原始 FaceObjects。"""
        if self._rec is None and not self.open():
            return [], []
        rec = self._rec
        if rec is None:
            return [], []
        in_w, in_h = rec.input_width(), rec.input_height()
        src_w, src_h = int(frame.width()), int(frame.height())
        det_in = frame if (src_w == in_w and src_h == in_h) else frame.resize(in_w, in_h)
        sx = src_w / float(det_in.width())
        sy = src_h / float(det_in.height())
        objs = rec.recognize(det_in, 0.5, 0.45, self.compare_th, bool(get_feature), False)
        labels = list(rec.labels)
        out: list[dict] = []
        raw_objs = []
        for o in objs:
            raw_objs.append(o)
            cid = int(o.class_id)
            known = cid > 0 and cid < len(labels)
            staff_id = str(labels[cid]) if known else None
            pts_raw = list(getattr(o, "points", []) or [])
            pts = tuple(
                int(round(v * (sx if i % 2 == 0 else sy))) for i, v in enumerate(pts_raw)
            )
            m = FaceMatch(
                box=(
                    int(round(o.x * sx)),
                    int(round(o.y * sy)),
                    max(12, int(round(o.w * sx))),
                    max(12, int(round(o.h * sy))),
                ),
                staff_id=staff_id,
                score=float(o.score),
                known=known,
                points=pts,
            )
            out.append(m.to_dict())
        return out, raw_objs

    def enroll(self, frame, staff_id: str) -> dict:
        """从当前画面录入指定工号的人脸特征到私有 faces.bin（严格要求画面仅 1 张正脸）。"""
        sid = str(staff_id or "").strip()
        if not sid:
            return {"ok": False, "error": "工号不能为空"}
        if self._rec is None and not self.open():
            return {"ok": False, "error": "板端 NPU 人脸引擎不可用"}
        faces, raw_objs = self.recognize_frame(frame, get_feature=True)
        if len(raw_objs) == 0:
            return {"ok": False, "error": "未检测到清晰正脸，请正对镜头重试"}
        if len(raw_objs) > 1:
            return {"ok": False, "error": f"检测到 {len(raw_objs)} 张人脸，录入时请确保仅本人入画"}
        # 若该工号已录过，先删旧特征再写入新特征，避免重复标签
        try:
            while sid in list(self._rec.labels)[1:]:
                self._rec.remove_face(label=sid)
        except Exception:
            pass
        self._rec.add_face(raw_objs[0], sid)
        self._save_secure()
        self._refresh_labels()
        return {"ok": True, "staff_id": sid, "enrolled_ids": sorted(self._enrolled)}

    def remove(self, staff_id: str) -> dict:
        """删除指定工号的本地人脸特征。"""
        sid = str(staff_id or "").strip()
        if self._rec is None and not self.open():
            return {"ok": False, "error": "板端 NPU 人脸引擎不可用"}
        removed = False
        try:
            while sid in list(self._rec.labels)[1:]:
                self._rec.remove_face(label=sid)
                removed = True
        except Exception:
            pass
        self._refresh_labels()
        if self._enrolled:
            self._save_secure()
        elif self.faces_path.is_file():
            try:
                self.faces_path.unlink()
            except OSError:
                pass
        return {"ok": True, "removed": removed, "staff_id": sid, "enrolled_ids": sorted(self._enrolled)}
