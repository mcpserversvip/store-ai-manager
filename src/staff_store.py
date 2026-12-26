#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）员工花名册持久化存储与增删改查模块。

设计契约：
- 员工花名册持久化在业务 SQLite `staff_roster` 表（单一数据源，随 `/root/pineakeeper-data/store.db` 私有保存，永不进 git，升级应用不覆盖）；
- 首次初始化时从 `config/store.yaml` 自动导入默认示例员工（通过 `app_meta.staff_roster_seeded` 标记，用户后续手动删除后不会在重启时死灰复燃）；
- 支持 Web 工作台完整增删改查（CRUD），以及 O5 实时语音新增/修改/查询；
- 删除操作严格限定为 Web 工作台显式确认调用（O5 语音通道不注册任何删除工具）。
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STORE_YAML = ROOT / "config" / "store.yaml"
SHANGHAI = timezone(timedelta(hours=8))

DEFAULT_ROLE = "店员"
STAFF_ID_RE = re.compile(r"^[A-Z][A-Z0-9_-]{1,15}$")


def _now_iso(now_fn: Optional[Callable[[], datetime]] = None) -> str:
    dt = now_fn() if now_fn else datetime.now(SHANGHAI)
    return dt.replace(microsecond=0).isoformat()


def _normalize_id(raw_id: str) -> str:
    sid = str(raw_id or "").strip().upper()
    if not sid:
        raise ValueError("员工工号不能为空")
    if not STAFF_ID_RE.match(sid):
        raise ValueError("员工工号格式应为字母开头加数字/字母（如 S001、S002）")
    return sid


def _clean_text(val: Any, *, field: str, max_len: int, required: bool = False) -> str:
    txt = " ".join(str(val or "").split()).strip()
    if required and not txt:
        raise ValueError(f"{field}不能为空")
    if len(txt) > max_len:
        raise ValueError(f"{field}长度不能超过 {max_len} 字")
    return txt


def _load_seed_staff(seed_yaml: Optional[Path] = None) -> list[dict[str, str]]:
    path = Path(seed_yaml) if seed_yaml is not None else DEFAULT_STORE_YAML
    if not path.is_file():
        return [{"id": "S001", "name": "员工一", "role": DEFAULT_ROLE, "phone": "", "note": ""}]
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        cfg = {}
    out: list[dict[str, str]] = []
    for item in cfg.get("staff") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip().upper()
        name = str(item.get("name") or "").strip()
        if sid and name:
            out.append(
                {
                    "id": sid,
                    "name": name,
                    "role": str(item.get("role") or DEFAULT_ROLE).strip() or DEFAULT_ROLE,
                    "phone": str(item.get("phone") or "").strip(),
                    "note": str(item.get("note") or "").strip(),
                }
            )
    if not out:
        out.append({"id": "S001", "name": "员工一", "role": DEFAULT_ROLE, "phone": "", "note": ""})
    return out


def ensure_schema(
    conn: sqlite3.Connection,
    *,
    seed_yaml: Optional[Path] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS app_meta(
             key TEXT PRIMARY KEY,
             value TEXT NOT NULL
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS staff_roster(
             id TEXT PRIMARY KEY,
             name TEXT NOT NULL,
             role TEXT NOT NULL DEFAULT '店员',
             phone TEXT NOT NULL DEFAULT '',
             note TEXT NOT NULL DEFAULT '',
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staff_name ON staff_roster(name)")

    seeded = conn.execute(
        "SELECT value FROM app_meta WHERE key='staff_roster_seeded'"
    ).fetchone()
    if seeded is None:
        existing = conn.execute("SELECT COUNT(*) FROM staff_roster").fetchone()[0]
        if int(existing or 0) == 0:
            ts = _now_iso(now_fn)
            for p in _load_seed_staff(seed_yaml):
                conn.execute(
                    """INSERT OR IGNORE INTO staff_roster
                       (id, name, role, phone, note, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (p["id"], p["name"], p["role"], p["phone"], p["note"], ts, ts),
                )
        conn.execute(
            "INSERT OR REPLACE INTO app_meta(key, value) VALUES ('staff_roster_seeded', '1')"
        )
        conn.commit()


def _open_conn(db_path: Path, *, seed_yaml: Optional[Path] = None) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn, seed_yaml=seed_yaml)
    return conn


def list_staff(
    db_path: Path,
    *,
    q: Optional[str] = None,
    seed_yaml: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """查询门店全部员工列表（支持按工号/姓名/岗位/电话/备注模糊搜索）。"""
    with closing(_open_conn(db_path, seed_yaml=seed_yaml)) as conn:
        sql = "SELECT id, name, role, phone, note, created_at, updated_at FROM staff_roster WHERE 1=1"
        params: list[Any] = []
        if q and str(q).strip():
            like = f"%{str(q).strip()}%"
            sql += " AND (id LIKE ? OR name LIKE ? OR role LIKE ? OR phone LIKE ? OR note LIKE ?)"
            params.extend([like, like, like, like, like])
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_staff(db_path: Path, staff_id: str) -> Optional[dict[str, Any]]:
    sid = str(staff_id or "").strip().upper()
    if not sid:
        return None
    with closing(_open_conn(db_path)) as conn:
        row = conn.execute(
            "SELECT id, name, role, phone, note, created_at, updated_at FROM staff_roster WHERE id=?",
            (sid,),
        ).fetchone()
    return dict(row) if row is not None else None


def find_staff(db_path: Path, identifier: str) -> list[dict[str, Any]]:
    """按工号或姓名查找员工（精确工号 -> 精确姓名 -> 模糊姓名）。"""
    key = str(identifier or "").strip()
    if not key:
        return []
    key_up = key.upper()
    all_rows = list_staff(db_path)
    exact_id = [r for r in all_rows if r["id"].upper() == key_up]
    if exact_id:
        return exact_id
    exact_name = [r for r in all_rows if r["name"] == key]
    if exact_name:
        return exact_name
    partial = [r for r in all_rows if key in r["name"] or key_up in r["id"].upper()]
    return partial


def _next_staff_id_in_conn(conn: sqlite3.Connection) -> str:
    max_num = 0
    for r in conn.execute("SELECT id FROM staff_roster").fetchall():
        m = re.match(r"^S(\d+)$", str(r[0] or "").upper())
        if m:
            max_num = max(max_num, int(m.group(1)))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "attendance" in tables:
        for r in conn.execute("SELECT DISTINCT staff_id FROM attendance").fetchall():
            m = re.match(r"^S(\d+)$", str(r[0] or "").upper())
            if m:
                max_num = max(max_num, int(m.group(1)))
    return f"S{max_num + 1:03d}"


def next_staff_id(db_path: Path) -> str:
    with closing(_open_conn(db_path)) as conn:
        return _next_staff_id_in_conn(conn)


def add_staff(
    db_path: Path,
    *,
    name: str,
    staff_id: Optional[str] = None,
    role: Optional[str] = None,
    phone: Optional[str] = None,
    note: Optional[str] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> dict[str, Any]:
    """新增员工（未指定工号时自动递增分配 S002/S003...）。"""
    clean_name = _clean_text(name, field="员工姓名", max_len=24, required=True)
    clean_role = _clean_text(role or DEFAULT_ROLE, field="岗位", max_len=16, required=False) or DEFAULT_ROLE
    clean_phone = _clean_text(phone or "", field="联系电话", max_len=24, required=False)
    clean_note = _clean_text(note or "", field="备注", max_len=80, required=False)
    ts = _now_iso(now_fn)

    with closing(_open_conn(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            sid = _normalize_id(staff_id) if (staff_id and str(staff_id).strip()) else _next_staff_id_in_conn(conn)
            dup_id = conn.execute("SELECT id, name FROM staff_roster WHERE id=?", (sid,)).fetchone()
            if dup_id is not None:
                raise ValueError(f"工号 {sid} 已存在（{dup_id['name']}），请更换工号或改为修改信息")
            dup_name = conn.execute("SELECT id FROM staff_roster WHERE name=?", (clean_name,)).fetchone()
            if dup_name is not None:
                raise ValueError(f"员工「{clean_name}」已在花名册中（工号 {dup_name['id']}），无需重复新增")
            conn.execute(
                """INSERT INTO staff_roster (id, name, role, phone, note, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (sid, clean_name, clean_role, clean_phone, clean_note, ts, ts),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, name, role, phone, note, created_at, updated_at FROM staff_roster WHERE id=?",
                (sid,),
            ).fetchone()
        except Exception:
            conn.rollback()
            raise
    return dict(row)


def update_staff(
    db_path: Path,
    target: str,
    *,
    name: Optional[str] = None,
    role: Optional[str] = None,
    phone: Optional[str] = None,
    note: Optional[str] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> dict[str, Any]:
    """按工号或现用姓名修改员工信息（仅更新传入的非 None 字段）。"""
    matches = find_staff(db_path, target)
    if not matches:
        raise ValueError(f"未找到员工「{target}」，请核对工号或姓名")
    if len(matches) > 1:
        names = "、".join(f"{m['id']}{m['name']}" for m in matches[:4])
        raise ValueError(f"匹配到多位员工（{names}），请指定确切工号或全名")
    cur = matches[0]
    sid = cur["id"]

    new_name = _clean_text(name, field="员工姓名", max_len=24, required=True) if name is not None else cur["name"]
    new_role = (
        (_clean_text(role, field="岗位", max_len=16, required=False) or DEFAULT_ROLE)
        if role is not None
        else cur["role"]
    )
    new_phone = _clean_text(phone, field="联系电话", max_len=24, required=False) if phone is not None else cur["phone"]
    new_note = _clean_text(note, field="备注", max_len=80, required=False) if note is not None else cur["note"]
    if (
        new_name == cur["name"]
        and new_role == cur["role"]
        and new_phone == cur["phone"]
        and new_note == cur["note"]
    ):
        return dict(cur)

    ts = _now_iso(now_fn)
    with closing(_open_conn(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if new_name != cur["name"]:
                dup = conn.execute(
                    "SELECT id FROM staff_roster WHERE name=? AND id<>?", (new_name, sid)
                ).fetchone()
                if dup is not None:
                    raise ValueError(f"姓名「{new_name}」已被工号 {dup['id']} 使用")
            conn.execute(
                """UPDATE staff_roster
                   SET name=?, role=?, phone=?, note=?, updated_at=?
                   WHERE id=?""",
                (new_name, new_role, new_phone, new_note, ts, sid),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, name, role, phone, note, created_at, updated_at FROM staff_roster WHERE id=?",
                (sid,),
            ).fetchone()
        except Exception:
            conn.rollback()
            raise
    return dict(row)


def delete_staff(db_path: Path, staff_id: str) -> dict[str, Any]:
    """删除员工（仅限局域网网页工作台显式确认调用；保留历史考勤审计记录）。"""
    sid = _normalize_id(staff_id)
    with closing(_open_conn(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id, name, role, phone, note, created_at, updated_at FROM staff_roster WHERE id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"员工工号 {sid} 不存在")
            conn.execute("DELETE FROM staff_roster WHERE id=?", (sid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return dict(row)


def format_voice_roster_answer(staff: list[dict[str, Any]]) -> str:
    """生成适合 O5 口播的门店员工花名册简明播报。"""
    if not staff:
        return "目前门店还没有登记员工信息，可以直接告诉我新增员工，或在网页工作台添加。"
    items = [f"{p['id']}{p['name']}（{p.get('role') or DEFAULT_ROLE}）" for p in staff[:6]]
    extra = f"等共{len(staff)}人" if len(staff) > 6 else f"共{len(staff)}人"
    return f"门店当前登记员工{extra}：{'、'.join(items)}。"
