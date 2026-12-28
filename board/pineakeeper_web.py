#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）设备受控响应式网页工作台 + 纯 Python QR 码引擎。

安全与架构契约：
- 默认关闭；由松果 CAM 设备端触屏一键启停（或显式 CLI `--web-on`），关闭后彻底释放监听端口；
- 严格独立于本地 O5 回环工具服务（127.0.0.1:8001），局域网仅暴露受鉴权的网页工作台（默认 :8088）；
- 双轨认证：手机扫设备屏二维码（`/?token=...`）自动换取 HttpOnly Cookie 并跳转干净 URL；
  电脑端可手动访问 `http://<设备IP>:8088` 输入屏幕 6 位动态口令登录（5 次输错锁定 60 秒）；
  设备端点击【换新口令】立即轮换口令与二维码令牌并强制注销全部旧会话；
- 所有业务读写直接走 `src/chestnut_ops.py` 与持久化 SQLite 单一数据源，与松果 CAM 小屏秒级同步；
- 考勤与闭店日志在网页端严格只读，禁止远程代打卡；
- 零外部 CDN 与零第三方依赖（纯 Python 标准库 + 内置 ISO/IEC 18004 QR 编码器），离线热点可用。
"""
from __future__ import annotations

import csv
import io
import json
import secrets
import socket
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlparse

from src import chestnut_ops, face_id, feishu_notify, staff_store, wake_word, weather_store

SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_WEB_PORT = 8088

# ── 零依赖纯 Python ISO/IEC 18004 QR 码编码器（Version 1..6, ECC Level L, Byte 模式）──
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]

# Version 1..6, Error Correction Level L: (version, total_codewords, data_codewords, ec_codewords, align_centers)
_QR_VER_L = (
    (1, 26, 19, 7, ()),
    (2, 44, 34, 10, (6, 18)),
    (3, 70, 55, 15, (6, 22)),
    (4, 100, 80, 20, (6, 26)),
    (5, 134, 108, 26, (6, 30)),
    (6, 172, 136, 36, (6, 34)),  # single block for V1..V5; V6 uses 2 blocks (68 data + 18 ec each)
)


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        g = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, g)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen_poly(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _format_bits_l(mask: int) -> int:
    # ECC Level L = 01 (2 bits) + 3-bit mask -> 5-bit data + 10-bit BCH, XOR 0x5412
    data = (0b01 << 3) | (mask & 0x7)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _qr_penalty(mat: list[list[bool]]) -> int:
    n = len(mat)
    score = 0
    # Rule 1: runs of 5+
    for r in range(n):
        run = 1
        for c in range(1, n):
            if mat[r][c] == mat[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    for c in range(n):
        run = 1
        for r in range(1, n):
            if mat[r][c] == mat[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """将 UTF-8 文本编码为标准 ISO/IEC 18004 QR 布尔矩阵（True=黑块，Version 1..6, ECC L）。"""
    payload = text.encode("utf-8")
    chosen = None
    for spec in _QR_VER_L:
        # Byte mode overhead: 4-bit mode + 8-bit length + 4-bit terminator = 2 bytes max
        if len(payload) + 2 <= spec[2]:
            chosen = spec
            break
    if chosen is None:
        raise ValueError(f"QR 内容过长（{len(payload)} bytes > 134 bytes）")

    ver, _total_cw, data_cw, ec_cw, aligns = chosen
    size = 17 + 4 * ver

    # 1. 打包数据比特流（Byte mode 0100 + 8-bit len + payload + terminator + pad bytes）
    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)
    _push(len(payload), 8)
    for b in payload:
        _push(b, 8)
    cap_bits = data_cw * 8
    _push(0, min(4, cap_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    data_bytes = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_cycle = (0xEC, 0x11)
    p_idx = 0
    while len(data_bytes) < data_cw:
        data_bytes.append(pad_cycle[p_idx & 1])
        p_idx += 1

    # 2. 计算 Reed-Solomon 纠错码（V1..V5 单块，V6 为 2 块交织）
    if ver < 6:
        ec_bytes = _rs_remainder(data_bytes, ec_cw)
        codewords = data_bytes + ec_bytes
    else:
        b1, b2 = data_bytes[:68], data_bytes[68:]
        e1, e2 = _rs_remainder(b1, 18), _rs_remainder(b2, 18)
        codewords = []
        for i in range(68):
            codewords.append(b1[i])
            codewords.append(b2[i])
        for i in range(18):
            codewords.append(e1[i])
            codewords.append(e2[i])

    # 3. 放置固定功能图形
    mat: list[list[Optional[bool]]] = [[None] * size for _ in range(size)]
    func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    def _draw_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    on = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                else:
                    on = False
                _set_func(r, c, on)

    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    # Alignment patterns
    for ar in aligns:
        for ac in aligns:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    on = max(abs(dr), abs(dc)) != 1
                    _set_func(ar + dr, ac + dc, on)

    # Dark module & format info reservation
    _set_func(4 * ver + 9, 8, True)
    for i in range(9):
        if i != 6:
            _set_func(8, i, False)
            _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
        _set_func(size - 1 - i, 8, False)

    # 4. 按蛇形顺序填入数据位
    stream = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]
    bit_i = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    v = bool(stream[bit_i]) if bit_i < len(stream) else False
                    bit_i += 1
                    mat[r][c] = v
        upward = not upward
        col -= 2

    # 5. 选最优掩码并写入 15 位格式信息
    best_mat: Optional[list[list[bool]]] = None
    best_score = 10**9

    for mask in range(8):
        cand: list[list[bool]] = [
            [
                (bool(mat[r][c]) ^ _mask_cond(mask, r, c)) if not func[r][c] else bool(mat[r][c])
                for c in range(size)
            ]
            for r in range(size)
        ]
        fmt = _format_bits_l(mask)
        # Write format bits around top-left finder
        coords_tl = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        for idx, (r, c) in enumerate(coords_tl):
            cand[r][c] = bool((fmt >> (14 - idx)) & 1)
        # Write format bits split between bottom-left and top-right
        for idx in range(7):
            cand[size - 1 - idx][8] = bool((fmt >> idx) & 1)
        for idx in range(8):
            cand[8][size - 8 + idx] = bool((fmt >> (7 + idx)) & 1)

        sc = _qr_penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    return best_mat


def detect_lan_ip() -> str:
    """获取设备局域网 IP（不发出真实网络包，失败时回落 127.0.0.1）。"""
    for target in (("192.168.31.1", 80), ("10.0.0.1", 80), ("8.8.8.8", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(target)
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    return ip
        except OSError:
            continue
    return "127.0.0.1"


# ── 双轨鉴权管理（扫码自动登录 + 6 位一次性3分钟口令 + 30分钟闲置过期 + 防爆破）──────────
class WebAuthManager:
    """管理设备屏幕 6 位一次性动态口令（3 分钟有效）、扫码免输令牌与 30 分钟无操作自动过期会话。"""

    COOKIE_NAME = "pk_session"
    MAX_FAILS = 5
    LOCK_SECONDS = 60.0
    PIN_TTL_SECONDS = 180.0
    SESSION_IDLE_TIMEOUT_SECONDS = 1800.0

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        session_idle_timeout: float = SESSION_IDLE_TIMEOUT_SECONDS,
    ):
        self._lock = threading.Lock()
        self._clock = clock
        self.session_idle_timeout = max(1.0, float(session_idle_timeout))
        self.pin: str = ""
        self.qr_token: str = ""
        self._sessions: dict[str, float] = {}
        self._fail_count: int = 0
        self._locked_until: float = 0.0
        self._pin_created_at: float = 0.0
        self._pin_used: bool = False
        self._pin_used_at: float = 0.0
        self.rotate()

    def _prune_expired_sessions_locked(self, now: float) -> None:
        cutoff = now - self.session_idle_timeout
        expired = [sid for sid, last_at in self._sessions.items() if last_at <= cutoff]
        for sid in expired:
            self._sessions.pop(sid, None)

    def rotate(self) -> tuple[str, str]:
        """轮换 6 位一次性口令与扫码令牌，并立即踢出全部已登录会话。"""
        with self._lock:
            now = self._clock()
            self.pin = f"{secrets.randbelow(1_000_000):06d}"
            self.qr_token = secrets.token_hex(16)
            self._qr_used = False
            self._sessions.clear()
            self._fail_count = 0
            self._locked_until = 0.0
            self._pin_created_at = now
            self._pin_used = False
            self._pin_used_at = 0.0
            return self.pin, self.qr_token

    def qr_active(self):
        with self._lock:
            return not self._qr_used and self._clock() - self._pin_created_at < self.PIN_TTL_SECONDS

    def pin_status(self) -> dict[str, Any]:
        """返回当前 6 位口令的一次性状态与 3 分钟倒计时剩余秒数。"""
        now = self._clock()
        with self._lock:
            ttl = int(self.PIN_TTL_SECONDS)
            if self._pin_used:
                return {
                    "pin_state": "used",
                    "pin_used": True,
                    "pin_remaining_sec": 0,
                    "pin_ttl_sec": ttl,
                }
            elapsed = max(0.0, now - self._pin_created_at)
            rem = max(0, int(self.PIN_TTL_SECONDS - elapsed + 0.999))
            if elapsed >= self.PIN_TTL_SECONDS:
                return {
                    "pin_state": "expired",
                    "pin_used": False,
                    "pin_remaining_sec": 0,
                    "pin_ttl_sec": ttl,
                }
            return {
                "pin_state": "active",
                "pin_used": False,
                "pin_remaining_sec": rem,
                "pin_ttl_sec": ttl,
            }

    def clear_sessions(self) -> None:
        with self._lock:
            self._sessions.clear()

    def active_sessions(self) -> int:
        now = self._clock()
        with self._lock:
            self._prune_expired_sessions_locked(now)
            return len(self._sessions)

    def login_with_pin(self, raw_pin: str) -> tuple[bool, str]:
        now = self._clock()
        cleaned = "".join(ch for ch in str(raw_pin or "") if ch.isdigit())
        with self._lock:
            if now < self._locked_until:
                left = max(1, int(self._locked_until - now))
                return False, f"口令错误次数过多，请 {left} 秒后重试或扫码登录"
            if self._pin_used:
                return False, "该 6 位口令已使用失效，请在松果 CAM 点击【换新口令】重新生成"
            if (now - self._pin_created_at) >= self.PIN_TTL_SECONDS:
                return False, "该 6 位口令已超过 3 分钟有效期，请在松果 CAM 点击【换新口令】重新生成"
            if cleaned and secrets.compare_digest(cleaned, self.pin):
                self._fail_count = 0
                self._locked_until = 0.0
                self._pin_used = True
                self._pin_used_at = now
                sid = secrets.token_urlsafe(24)
                self._sessions[sid] = now
                return True, sid
            self._fail_count += 1
            if self._fail_count >= self.MAX_FAILS:
                self._locked_until = now + self.LOCK_SECONDS
                self._fail_count = 0
                return False, "连续输错 5 次，已锁定 60 秒"
            return False, f"口令不正确（剩余 {self.MAX_FAILS - self._fail_count} 次机会）"

    def login_with_token(self, token: str) -> Optional[str]:
        tok = str(token or "").strip()
        now = self._clock()
        with self._lock:
            self._prune_expired_sessions_locked(now)
            if (tok and not self._qr_used and now - self._pin_created_at < self.PIN_TTL_SECONDS
                    and secrets.compare_digest(tok, self.qr_token)):
                self._qr_used = True
                sid = secrets.token_urlsafe(24)
                self._sessions[sid] = now
                return sid
            return None

    def is_valid_session(self, sid: Optional[str], *, touch: bool = True) -> bool:
        if not sid:
            return False
        now = self._clock()
        with self._lock:
            self._prune_expired_sessions_locked(now)
            if sid not in self._sessions:
                return False
            if touch:
                self._sessions[sid] = now
            return True

    def logout(self, sid: Optional[str]) -> None:
        if not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)


# ── 数据查询辅助函数（复用同一持久化 SQLite）─────────────────────
_LEDGER_OPTIONS_LOCK = threading.Lock()
_LEDGER_OPTIONS_CACHE: dict[str, tuple[tuple[int, int, int, int, int, int], list[str], list[str]]] = {}
_LEDGER_OPTIONS_MAX = 16


def _web_db_signature(db_path: Path) -> tuple[int, int, int, int, int, int]:
    p = Path(db_path)
    try:
        st = p.stat()
        d1, i1, m1, s1 = int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return (0, 0, 0, 0, 0, 0)
    wal = p.with_name(p.name + "-wal")
    try:
        wst = wal.stat()
        m2, s2 = int(wst.st_mtime_ns), int(wst.st_size)
    except OSError:
        m2, s2 = 0, 0
    return (d1, i1, m1, s1, m2, s2)


def _invalidate_ledger_options_cache(db_path: Optional[Path] = None) -> None:
    with _LEDGER_OPTIONS_LOCK:
        if db_path is None:
            _LEDGER_OPTIONS_CACHE.clear()
        else:
            _LEDGER_OPTIONS_CACHE.pop(str(Path(db_path).resolve()), None)


def query_ledger_filter_options(db_path: Path) -> tuple[list[str], list[str]]:
    """按数据库文件签名缓存网页流水筛选项（品种与地区列表），避免每次翻页全表去重。"""
    resolved = str(Path(db_path).resolve())
    sig = _web_db_signature(db_path)
    with _LEDGER_OPTIONS_LOCK:
        hit = _LEDGER_OPTIONS_CACHE.get(resolved)
        if hit is not None and hit[0] == sig and sig != (0, 0, 0, 0, 0, 0):
            return list(hit[1]), list(hit[2])
    with closing(_open_ro_conn(db_path)) as conn:
        v_list = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT variety_name FROM stall_stock_ledger WHERE variety_name <> '' ORDER BY variety_name"
            ).fetchall()
        ]
        r_list = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT region FROM stall_stock_ledger WHERE region <> '' ORDER BY region"
            ).fetchall()
        ]
    after_sig = _web_db_signature(db_path)
    if after_sig == sig and sig != (0, 0, 0, 0, 0, 0):
        with _LEDGER_OPTIONS_LOCK:
            if len(_LEDGER_OPTIONS_CACHE) >= _LEDGER_OPTIONS_MAX and resolved not in _LEDGER_OPTIONS_CACHE:
                _LEDGER_OPTIONS_CACHE.pop(next(iter(_LEDGER_OPTIONS_CACHE)))
            _LEDGER_OPTIONS_CACHE[resolved] = (sig, list(v_list), list(r_list))
    return v_list, r_list


def _open_ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    chestnut_ops.ensure_schema(conn)
    return conn


def _ledger_batches(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    kind: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    region: Optional[str] = None,
    q: Optional[str] = None,
    limit: Optional[int] = 300,
    offset: int = 0,
    totals: Optional[dict] = None,
):
    where_sql = " WHERE 1=1"
    params: list[Any] = []
    if date_from or date_to:
        if date_from:
            where_sql += " AND biz_date >= ?"
            params.append(date_from)
        if date_to:
            where_sql += " AND biz_date <= ?"
            params.append(date_to)
    elif biz_date:
        where_sql += " AND biz_date = ?"
        params.append(biz_date)
    if kind in ("sale", "pickup"):
        where_sql += " AND kind = ?"
        params.append(kind)
    if variety and variety.strip():
        where_sql += " AND variety_name = ?"
        params.append(variety.strip())
    if grade is not None and str(grade).strip() != "":
        g_val = str(grade).strip()
        if g_val == "__NONE__":
            where_sql += " AND COALESCE(grade, '') = ''"
        else:
            where_sql += " AND grade = ?"
            params.append(g_val)
    if region is not None and str(region).strip() != "":
        r_val = str(region).strip()
        if r_val == "__NONE__":
            where_sql += " AND COALESCE(region, '') = ''"
        else:
            where_sql += " AND region = ?"
            params.append(r_val)
    if q and q.strip():
        like = f"%{q.strip()}%"
        where_sql += " AND (variety_name LIKE ? OR COALESCE(customer,'') LIKE ? OR COALESCE(region,'') LIKE ? OR COALESCE(grade,'') LIKE ? OR COALESCE(bag_color,'') LIKE ? OR COALESCE(weather_summary,'') LIKE ?)"
        params.extend([like, like, like, like, like, like])
    sql = (
        "SELECT move_id, draft_id, line_no, biz_date, kind, variety_name, grade,"
        " bag_color, delta_base_qty, base_unit, pack_desc, amount_cents,"
        " customer, COALESCE(region, '') AS region, confirmed_by,"
        " COALESCE(weather_summary, '') AS weather_summary, created_at"
        " FROM stall_stock_ledger"
        + where_sql
    )
    with closing(_open_ro_conn(db_path)) as conn:
        conn.execute("BEGIN")
        if totals is not None:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN kind='sale' THEN amount_cents ELSE 0 END), 0)"
                " FROM stall_stock_ledger"
                + where_sql,
                params,
            ).fetchone()
            totals.update(count=row[0], sales_cents=row[1])
        sql += " ORDER BY biz_date DESC, move_id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        cursor = conn.execute(sql, params)
        while True:
            batch = [dict(r) for r in cursor.fetchmany(300)]
            if not batch:
                return
            for d in batch:
                d["amount_yuan"] = d["amount_cents"] / 100
            yield batch


def query_ledger_rows(db_path: Path, **filters) -> list[dict]:
    return [row for batch in _ledger_batches(db_path, **filters) for row in batch]


def build_ledger_csv(rows: list[dict], *, header=True) -> bytes:
    """导出带 UTF-8 BOM 的 Excel 友好对账单 CSV。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "日期", "记录时间", "类型", "地区", "客户", "板栗品种", "规格", "口袋颜色",
        "包装与换算", "库存变动", "基准单位", "金额(元)", "确认方式", "当时天气", "草稿编号",
    ])
    if not header:
        buf.seek(0)
        buf.truncate()
    confirm_map = {
        "voice_2step": "语音二次确认",
        "touch": "设备触屏确认",
        "web": "网页端确认",
        "cli": "命令行确认",
    }
    for r in rows:
        writer.writerow([
            r.get("biz_date", ""),
            r.get("created_at", ""),
            "库房取货" if r.get("kind") == "pickup" else "销售出货",
            r.get("region") or "",
            r.get("customer") or "",
            r.get("variety_name", ""),
            r.get("grade") or "",
            r.get("bag_color") or "",
            r.get("pack_desc", ""),
            f"{float(r.get('delta_base_qty') or 0):+g}",
            r.get("base_unit", "斤"),
            f"{float(r.get('amount_yuan') or 0):.2f}",
            confirm_map.get(r.get("confirmed_by", ""), r.get("confirmed_by", "")),
            r.get("weather_summary") or "",
            f"#{r.get('draft_id', '')}",
        ])
    return (("\ufeff" if header else "") + buf.getvalue()).encode("utf-8")


def query_readonly_logs(db_path: Path, *, biz_date: Optional[str] = None) -> dict:
    """读取只读考勤记录（含异常尝试）与闭店巡检日志。"""
    day = biz_date or datetime.now(SHANGHAI).date().isoformat()
    attendance: list[dict] = []
    attempts: list[dict] = []
    patrols: list[dict] = []
    alerts: list[dict] = []
    roster_map: dict[str, str] = {}
    try:
        for p in staff_store.list_staff(db_path):
            roster_map[str(p["id"]).upper()] = str(p["name"] or "")
    except Exception:
        pass
    with closing(_open_ro_conn(db_path)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "attendance" in tables:
            for r in conn.execute(
                "SELECT id, date, staff_id, staff_name, direction, clock_time, status, confidence FROM attendance WHERE date=? ORDER BY id DESC LIMIT 100",
                (day,),
            ).fetchall():
                item = dict(r)
                sid_u = str(item.get("staff_id") or "").upper()
                item["staff_name"] = roster_map.get(sid_u) or str(item.get("staff_name") or "") or sid_u
                attendance.append(item)
        if "attendance_attempts" in tables:
            for r in conn.execute(
                "SELECT id, date, clock_time, staff_id, direction, status, reason FROM attendance_attempts ORDER BY id DESC LIMIT 50"
            ).fetchall():
                item = dict(r)
                sid_u = str(item.get("staff_id") or "").upper()
                item["staff_name"] = roster_map.get(sid_u, "")
                attempts.append(item)
        if "patrol_checks" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(patrol_checks)").fetchall()}
            sel_img = ", image_file" if "image_file" in cols else ", NULL AS image_file"
            for r in conn.execute(
                f"SELECT id, ts, night, status, detail, alert_id, feishu{sel_img} FROM patrol_checks ORDER BY id DESC LIMIT 60"
            ).fetchall():
                item = dict(r)
                img_name = str(item.get("image_file") or "").strip()
                if img_name and feishu_notify.safe_evidence_path(db_path, img_name) is not None:
                    item["image_url"] = f"/api/evidence/{img_name}"
                else:
                    item["image_url"] = ""
                patrols.append(item)
        if "alerts" in tables:
            alerts = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, ts, type, level, detail, notified FROM alerts ORDER BY id DESC LIMIT 40"
                ).fetchall()
            ]
        sys_events: list[dict] = []
        if "system_events" in tables:
            sys_events = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, ts, page, reason, detail, spoken FROM system_events ORDER BY id DESC LIMIT 40"
                ).fetchall()
            ]
    return {
        "date": day,
        "attendance": attendance,
        "attendance_attempts": attempts,
        "patrol_checks": patrols,
        "alerts": alerts,
        "system_events": sys_events,
    }


def query_overview(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
    voice_state: str = "off",
    catalog_path: Optional[Path] = None,
    device_status: Optional[dict] = None,
) -> dict:
    day = biz_date or datetime.now(SHANGHAI).date().isoformat()
    stock = chestnut_ops.query_stock_summary(db_path, biz_date=day)
    today_pickup_jin = round(
        sum(float(it.get("today_pickup") or 0.0) for it in stock["items"] if it.get("base_unit") == "斤"),
        3,
    )
    today_sold_jin = round(
        sum(float(it.get("today_sold") or 0.0) for it in stock["items"] if it.get("base_unit") == "斤"),
        3,
    )

    with closing(_open_ro_conn(db_path)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        from src import store_tools
        sales_row = store_tools.sales_metrics(conn, day)
        pending_count = sum(store_tools.pending_counts(conn, day))
        clocked_in = 0
        if "attendance" in tables:
            r = conn.execute(
                "SELECT COUNT(DISTINCT staff_id) FROM attendance WHERE date=? AND direction='in' AND status IN ('normal','late')",
                (day,),
            ).fetchone()
            clocked_in = int(r[0] or 0) if r else 0
        last_patrol = "未巡检"
        if "patrol_checks" in tables:
            p = conn.execute("SELECT status, detail FROM patrol_checks ORDER BY id DESC LIMIT 1").fetchone()
            if p:
                last_patrol = f"{p['status']} · {p['detail'] or ''}".strip(" ·")

    dev = dict(device_status or {})
    wx = weather_store.get_latest_weather(db_path, biz_date=day)
    return {
        "ok": True,
        "date": day,
        "voice_state": voice_state,
        "weather": wx,
        "battery": dev.get("battery") or {"available": False, "percent": None, "charging": False, "low": False},
        "fill_light": dev.get("fill_light") or {"available": False, "mode": "off"},
        "confirmed_sales_yuan": round(int(sales_row["cents"] or 0) / 100.0, 2),
        "confirmed_sale_orders": int(sales_row["cnt"] or 0),
        "today_pickup_jin": today_pickup_jin,
        "today_sold_jin": today_sold_jin,
        "pending_count": pending_count,
        "clocked_in": clocked_in,
        "last_patrol": last_patrol,
        "shortage_count": stock["shortage_count"],
        "stock_items": stock["items"],
    }


# ── 前端 HTML（栗金暖白 · 手机/电脑自适应 · 零外网 CDN）────────────
_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · 松果掌柜 Web 工作台</title>
<style>
  :root{--bg:#F5F2EC;--card:#FFFFFF;--border:#E7E2D8;--ink:#1C1917;--sub:#78716C;--brand:#C26D2D;--brand-soft:#FEF3E8;--rose:#DC2626;--rose-soft:#FEF2F2;}
  *{box-sizing:border-box;margin:0;padding:0;}
  body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;background:var(--bg);color:var(--ink);min-height:100svh;display:grid;place-items:center;padding:20px;}
  .box{width:min(400px,100%);background:var(--card);border:1px solid var(--border);border-radius:24px;padding:28px 24px;box-shadow:0 16px 40px rgba(28,25,23,.08);}
  .logo{display:flex;align-items:center;gap:12px;margin-bottom:18px;}
  .badge{width:44px;height:44px;border-radius:14px;background:var(--brand);color:#FFF8EE;display:grid;place-items:center;font-weight:700;font-size:20px;}
  h1{font-size:22px;line-height:1.2;}
  .sub{font-size:13px;color:var(--sub);margin-top:4px;}
  label{display:block;font-size:13px;font-weight:600;margin:18px 0 8px;}
  input{width:100%;font-size:26px;letter-spacing:8px;text-align:center;padding:12px 14px;border:1.5px solid var(--border);border-radius:14px;background:#FAF8F4;color:var(--ink);outline:none;}
  input:focus{border-color:var(--brand);background:#fff;}
  button{width:100%;margin-top:16px;padding:13px;border:none;border-radius:14px;background:var(--brand);color:#fff;font-size:16px;font-weight:600;cursor:pointer;}
  button:hover{filter:brightness(.95);}
  .err{margin-top:12px;padding:10px 12px;border-radius:12px;background:var(--rose-soft);color:var(--rose);font-size:13px;display:none;}
  .tip{margin-top:18px;padding:12px;border-radius:14px;background:var(--brand-soft);color:#9A4E18;font-size:12.5px;line-height:1.55;}
</style>
</head>
<body>
  <main class="box">
    <div class="logo">
      <div class="badge" aria-hidden="true">栗</div>
      <div>
        <h1>松果掌柜</h1>
        <p class="sub">板栗批发档口 · 局域网安全工作台</p>
      </div>
    </div>
    <form id="login-form">
      <label for="pin">请输入松果 CAM 屏幕上的 6 位一次性口令</label>
      <input id="pin" name="pin" type="text" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" autocomplete="one-time-code" placeholder="••••••" autofocus required>
      <button type="submit">登录工作台</button>
    </form>
    <div id="err" class="err" role="alert"></div>
    <p class="tip">安全说明：6 位电脑登录口令为<strong>一次性</strong>且 <strong>3 分钟内有效</strong>；登录后默认 <strong>30 分钟无操作自动过期</strong>，过期或口令失效后请在松果 CAM 点击【换新口令】重新生成并登录。手机端也可直接扫码免输口令进入。</p>
  </main>
  <script>
    const form = document.getElementById('login-form');
    const pinEl = document.getElementById('pin');
    const errEl = document.getElementById('err');
    if (new URLSearchParams(location.search).get('expired') === '1') {
      errEl.textContent = '登录会话已超时（超过 30 分钟未使用）或已失效，请在松果 CAM 获取新口令重新登录';
      errEl.style.display = 'block';
    }
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      errEl.style.display = 'none';
      const resp = await fetch('/api/login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({pin: pinEl.value.trim()})
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data.ok) {
        location.replace('/');
      } else {
        errEl.textContent = data.error || '登录失败，请核对设备屏幕口令';
        errEl.style.display = 'block';
        pinEl.select();
      }
    });
  </script>
</body>
</html>
"""

_APP_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>松果掌柜（PineaKeeper）· Web 工作台</title>
<style>
  :root{
    --bg:#F5F2EC; --surface:#FFFFFF; --alt:#FAF8F4; --border:#E7E2D8;
    --ink:#1C1917; --mid:#44403C; --sub:#78716C;
    --brand:#C26D2D; --brand-soft:#FEF3E8;
    --green:#16A34A; --green-soft:#ECFDF5;
    --sky:#2563EB; --sky-soft:#EFF6FF;
    --rose:#DC2626; --rose-soft:#FEF2F2;
    --amber:#D97706; --amber-soft:#FFFBEB;
    --radius:16px;
  }
  *{box-sizing:border-box;margin:0;padding:0;}
  body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;background:var(--bg);color:var(--ink);line-height:1.5;min-height:100svh;}
  header{position:sticky;top:0;z-index:20;background:rgba(255,255,255,.94);backdrop-filter:blur(10px);border-bottom:1px solid var(--border);}
  .head-in{max-width:1120px;margin:0 auto;padding:12px 16px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;}
  .brand{display:flex;align-items:center;gap:10px;}
  .brand-mark{width:34px;height:34px;border-radius:11px;background:var(--brand);color:#FFF8EE;display:grid;place-items:center;font-weight:700;font-size:17px;}
  .brand h1{font-size:18px;font-weight:700;}
  .brand small{display:block;font-size:11.5px;color:var(--sub);}
  .head-tools{display:flex;flex-wrap:wrap;align-items:center;gap:8px;}
  input,select,textarea{font:inherit;color:var(--ink);background:var(--alt);border:1px solid var(--border);border-radius:10px;padding:7px 10px;}
  input:focus,select:focus{outline:2px solid rgba(194,109,45,.3);border-color:var(--brand);background:#fff;}
  button,.btn-link{font:inherit;border-radius:10px;padding:7px 13px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px;font-size:13.5px;font-weight:500;}
  button:hover,.btn-link:hover{background:var(--alt);}
  .btn-primary{background:var(--brand);color:#fff;border-color:var(--brand);}
  .btn-primary:hover{filter:brightness(.94);background:var(--brand);}
  .btn-green{background:var(--green);color:#fff;border-color:var(--green);}
  .btn-green:hover{filter:brightness(.94);background:var(--green);}
  .btn-danger{background:var(--rose-soft);color:var(--rose);border-color:#FECACA;}
  .btn-danger:hover{background:#FEE2E2;}
  .btn-sm{padding:5px 10px;font-size:12.5px;border-radius:8px;}

  /* Semantic page nav (not ARIA tablist for app navigation) */
  nav.main-nav{max-width:1120px;margin:0 auto;padding:0 16px;display:flex;overflow-x:auto;gap:4px;scrollbar-width:none;border-top:1px solid #F1EDE5;}
  nav.main-nav::-webkit-scrollbar{display:none;}
  nav.main-nav button{flex:none;position:relative;border:none;border-radius:0;background:transparent;padding:11px 14px;color:var(--sub);font-weight:600;}
  nav.main-nav button[aria-current="page"]{color:var(--brand);}
  nav.main-nav button[aria-current="page"]::after{content:"";position:absolute;inset:auto 8px 0;border-block-end:3px solid var(--brand);}

  main{max-width:1120px;margin:0 auto;padding:18px 16px 48px;}
  .view[hidden]{display:none;}
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:18px;}
  .kpi{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px 18px;}
  .kpi .lbl{font-size:12.5px;color:var(--sub);margin-bottom:6px;}
  .kpi .val{font-size:26px;font-weight:700;letter-spacing:-.4px;}
  .kpi .sub{font-size:12px;color:var(--sub);margin-top:6px;}
  .kpi.danger .val{color:var(--rose);}
  .card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px 18px;margin-bottom:16px;}
  .card-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;}
  .card-head h2{font-size:16px;font-weight:700;}
  .pill{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap;}
  .pill-dot{width:7px;height:7px;border-radius:50%;display:inline-block;}
  .pill-green{background:var(--green-soft);color:var(--green);}
  .pill-rose{background:var(--rose-soft);color:var(--rose);}
  .pill-brand{background:var(--brand-soft);color:var(--brand);}
  .pill-sky{background:var(--sky-soft);color:var(--sky);}
  .pill-amber{background:var(--amber-soft);color:var(--amber);}

  /* Responsive tables (modern-web-guidance: responsive-table) */
  .table-wrapper{overflow:auto;max-inline-size:100%;max-block-size:min(540px,72vh);container-type:inline-size;border:1px solid var(--border);border-radius:12px;}
  table{width:100%;border-collapse:separate;border-spacing:0;font-size:13.5px;}
  caption.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);}
  thead{position:sticky;inset-block-start:0;z-index:2;background:var(--alt);}
  th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--border);vertical-align:middle;}
  thead th{font-size:12px;font-weight:600;color:var(--sub);white-space:nowrap;}
  tbody th{position:sticky;inset-inline-start:0;background:var(--surface);font-weight:600;z-index:1;}
  tbody tr:last-child th,tbody tr:last-child td{border-bottom:none;}
  tbody tr.shortage-row,tbody tr.shortage-row th{background:#FFF7F7;}
  @container (width < 600px){
    .table-wrapper{border:none;max-block-size:none;}
    table,thead,tbody,tr,th,td{display:block;}
    thead{display:none;}
    tbody tr{background:var(--surface);border:1px solid var(--border);border-radius:14px;margin-block-end:12px;overflow:hidden;}
    tbody th{position:sticky;inset-block-start:0;z-index:2;background:var(--alt);border-bottom:1px solid var(--border);}
    tbody td{display:flex;justify-content:space-between;align-items:center;gap:10px;border-bottom:1px dashed #EEEAE2;padding:8px 12px;}
    tbody td::before{content:attr(data-label) "：";font-size:12px;color:var(--sub);font-weight:500;flex-shrink:0;}
  }

  /* Sub-tabs (modern-web-guidance: tabs) */
  [role="tablist"]{display:flex;gap:6px;border-bottom:1px solid var(--border);margin-bottom:12px;overflow-x:auto;}
  [role="tab"]{position:relative;border:none;border-radius:0;background:transparent;padding:9px 14px;color:var(--sub);font-weight:600;}
  [role="tab"][aria-selected="true"]{color:var(--brand);}
  [role="tab"][aria-selected="true"]::after{content:"";position:absolute;inset:auto 0 0;border-block-end:3px solid var(--brand);}
  .panel-inner{padding-top:4px;}

  .grid-form{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;}
  .field label{display:block;font-size:12px;color:var(--sub);margin-bottom:4px;font-weight:600;}
  .field input,.field select{width:100%;}
  .draft-card{border:1px solid var(--border);border-radius:14px;padding:14px;margin-bottom:10px;background:var(--alt);}
  .draft-head{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;margin-bottom:8px;}
  .draft-warn{color:var(--rose);background:var(--rose-soft);border-radius:10px;padding:7px 10px;font-size:12.5px;margin:8px 0;}
  .draft-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;}
  .mirror-box{width:min(640px,100%);aspect-ratio:4/3;border-radius:16px;overflow:hidden;border:1px solid var(--border);background:#1C1917;}
  .mirror-box img{width:100%;height:100%;object-fit:contain;display:block;}
  .toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#1C1917;color:#fff;padding:10px 18px;border-radius:999px;font-size:13.5px;z-index:100;display:none;box-shadow:0 10px 28px rgba(0,0,0,.25);}

  /* Native modal <dialog> (modern-web-guidance: dialog) */
  dialog{margin:auto;border:1px solid var(--border);border-radius:20px;padding:22px;width:min(520px,calc(100% - 28px));background:var(--surface);color:var(--ink);box-shadow:0 24px 60px rgba(0,0,0,.22);}
  dialog:modal{overscroll-behavior:contain;}
  dialog::backdrop{background:rgba(28,25,23,.48);overflow:hidden;overscroll-behavior:contain;}
  dialog h1{font-size:18px;margin-bottom:10px;}
  .dlg-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:16px;}
  .empty{text-align:center;color:var(--sub);padding:26px 12px;font-size:13.5px;}
</style>
</head>
<body>
<header>
  <div class="head-in">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true">栗</div>
      <div>
        <h1>松果掌柜 · Web 工作台</h1>
        <small id="sync-status">实时连接松果 CAM · 单一数据源同步</small>
      </div>
    </div>
    <div class="head-tools">
      <button type="button" id="store-weather-pill" class="pill pill-sky" style="cursor:pointer;border:none;" title="点击前往门店位置与天气设置">天气 --</button>
      <span id="device-bat-pill" class="pill pill-green" hidden aria-label="设备电池电量">电量 --</span>
      <input id="biz-date" type="date" aria-label="业务日期">
      <a id="export-csv-btn" class="btn-link btn-primary" href="/api/export.csv">导出对账单 CSV</a>
      <button type="button" id="refresh-btn">刷新</button>
      <button type="button" id="logout-btn">退出</button>
    </div>
  </div>
  <nav class="main-nav" aria-label="主导航">
    <button type="button" data-view="overview" aria-current="page">经营总览与库存</button>
    <button type="button" data-view="ledger">流水账本</button>
    <button type="button" data-view="drafts">待核草稿与录单</button>
    <button type="button" data-view="catalog">品种词典设置</button>
    <button type="button" data-view="staff">员工管理</button>
    <button type="button" data-view="logs">考勤与闭店日志</button>
    <button type="button" data-view="device">设备与飞书设置</button>
  </nav>
</header>

<main>
  <!-- 1. 总览与实时库存 -->
  <section id="view-overview" class="view">
    <div class="kpis">
      <div class="kpi"><div class="lbl">当日已确认销售</div><div class="val" id="kpi-sales">¥0.00</div><div class="sub" id="kpi-sales-sub">0 笔销售</div></div>
      <div class="kpi" id="kpi-stock-card"><div class="lbl">门店库存状态</div><div class="val" id="kpi-shortage">正常</div><div class="sub" id="kpi-io-sub">取货 0 斤 · 售出 0 斤</div></div>
      <div class="kpi"><div class="lbl">待核草稿</div><div class="val" id="kpi-pending">0 笔</div><div class="sub" id="kpi-voice-sub">语音状态：--</div></div>
      <div class="kpi"><div class="lbl">在岗与值守</div><div class="val" id="kpi-staff">0 人</div><div class="sub" id="kpi-patrol-sub">巡检：--</div></div>
    </div>
    <div class="card">
      <div class="card-head">
        <h2>门店各板栗品种实时结存</h2>
        <div class="head-tools">
          <button type="button" class="btn-sm" id="quick-feishu-report-btn">推送今日日报到飞书</button>
          <button type="button" class="btn-primary btn-sm" id="quick-pickup-btn">+ 登记库房取货 (1B)</button>
        </div>
      </div>
      <div tabindex="0" role="region" aria-labelledby="stock-cap" class="table-wrapper">
        <table>
          <caption id="stock-cap" class="sr-only">门店板栗品种实时库存表</caption>
          <thead>
            <tr><th>品种与规格</th><th>口袋颜色</th><th>当前结存</th><th>当日取货</th><th>当日销量</th><th>当日销售额</th><th>状态与快捷操作</th></tr>
          </thead>
          <tbody id="stock-tbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 2. 流水账本（完整增删改查 + 日期/品种/规格快速筛选） -->
  <section id="view-ledger" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>销售与库房取货明细账本（支持增删改查）</h2>
        <div class="head-tools">
          <button type="button" class="btn-green btn-sm" id="add-ledger-btn">+ 新增流水</button>
          <a id="ledger-export-btn" class="btn-link btn-primary btn-sm" href="/api/export.csv">导出当前 CSV</a>
        </div>
      </div>
      <div class="head-tools" style="margin-bottom:10px;gap:6px;flex-wrap:wrap;">
        <span style="font-size:12.5px;color:var(--sub);">快捷日期：</span>
        <button type="button" class="btn-sm l-date-preset" data-range="today">今天</button>
        <button type="button" class="btn-sm l-date-preset" data-range="yesterday">昨天</button>
        <button type="button" class="btn-sm l-date-preset" data-range="7d">近7天</button>
        <button type="button" class="btn-sm l-date-preset" data-range="month">本月</button>
        <button type="button" class="btn-sm l-date-preset" data-range="all">全部日期</button>
        <input id="ledger-date-from" type="date" aria-label="起始日期" style="padding:5px 8px;border:1px solid var(--border);border-radius:8px;font-size:12.5px;">
        <span style="font-size:12px;color:var(--sub);">至</span>
        <input id="ledger-date-to" type="date" aria-label="截止日期" style="padding:5px 8px;border:1px solid var(--border);border-radius:8px;font-size:12.5px;">
      </div>
      <div class="head-tools" style="margin-bottom:12px;gap:8px;flex-wrap:wrap;">
        <select id="ledger-kind" aria-label="流水类型">
          <option value="">全部类型</option>
          <option value="sale">仅销售出货</option>
          <option value="pickup">仅库房取货</option>
        </select>
        <select id="ledger-region" aria-label="按地区筛选">
          <option value="">全部地区</option>
          <option value="__NONE__">未填地区</option>
        </select>
        <select id="ledger-variety" aria-label="按品种筛选">
          <option value="">全部品种</option>
        </select>
        <select id="ledger-grade" aria-label="按规格筛选">
          <option value="">全部规格</option>
          <option value="大标">大标</option>
          <option value="中标">中标</option>
          <option value="小标">小标</option>
          <option value="__NONE__">未分标</option>
        </select>
        <input id="ledger-q" type="search" placeholder="搜地区/客户/品种/袋色/天气">
        <button type="button" class="btn-sm" id="ledger-reset-filter-btn">重置筛选</button>
        <button type="button" id="ledger-prev" class="btn-sm" disabled>上一页</button>
        <button type="button" id="ledger-next" class="btn-sm" disabled>下一页</button>
        <span id="ledger-summary-pill" class="pill pill-brand" style="margin-left:auto;">共 0 条</span>
      </div>
      <div tabindex="0" role="region" aria-labelledby="ledger-cap" class="table-wrapper">
        <table>
          <caption id="ledger-cap" class="sr-only">板栗档口进销存流水明细</caption>
          <thead>
            <tr><th>日期 / 单号</th><th>类型</th><th>地区</th><th>客户</th><th>品种与规格</th><th>包装换算</th><th>库存变动</th><th>金额(元)</th><th>当时天气</th><th>确认方式</th><th>操作</th></tr>
          </thead>
          <tbody id="ledger-tbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 3. 待核草稿与手工录单 -->
  <section id="view-drafts" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>待核草稿队列（同步语音口述与 1600×900 高清拍单）</h2>
        <span class="pill pill-brand" id="draft-count-pill">0 笔待核</span>
      </div>
      <div id="drafts-list"></div>
    </div>
    <div class="card">
      <div class="card-head"><h2>大屏手工录单（销售单 / 1B 库房取货）</h2></div>
      <form id="manual-form">
        <div class="grid-form">
          <div class="field"><label for="m-kind">单据类型</label><select id="m-kind"><option value="sale">销售出货单</option><option value="pickup">库房取货单 (1B)</option></select></div>
          <div class="field"><label for="m-region">地区（销售选填）</label><input id="m-region" list="lg-region-dl" placeholder="如：内江 / 唐山"></div>
          <div class="field"><label for="m-customer">客户（销售选填）</label><input id="m-customer" placeholder="如：老王"></div>
          <div class="field"><label for="m-variety">板栗品种</label><select id="m-variety"></select></div>
          <div class="field"><label for="m-grade">规格等级</label><select id="m-grade"><option value="">不区分</option><option value="大标">大标</option><option value="中标">中标</option><option value="小标">小标</option></select></div>
          <div class="field"><label for="m-color">口袋颜色</label><select id="m-color"></select></div>
          <div class="field"><label for="m-qty">数量</label><input id="m-qty" type="number" step="any" min="0.01" required placeholder="如：6"></div>
          <div class="field"><label for="m-unit">计量单位</label><select id="m-unit"><option value="袋">袋（需选每袋斤数）</option><option value="斤">斤</option><option value="公斤">公斤</option><option value="箱">箱</option></select></div>
          <div class="field" id="m-bw-wrap"><label for="m-bw">每袋斤数</label><input id="m-bw" type="number" step="any" min="1" value="50" placeholder="30 / 50 / 100"></div>
          <div class="field" id="m-price-wrap"><label for="m-price">单价元（选填）</label><input id="m-price" type="number" step="any" min="0" placeholder="自动反推"></div>
          <div class="field"><label for="m-basis">计价单位</label><select id="m-basis"><option value="">未指定</option><option>元/斤</option><option>元/公斤</option><option>元/袋</option><option>元/箱</option></select></div>
          <div class="field" id="m-amount-wrap"><label for="m-amount">总金额元</label><input id="m-amount" type="number" step="any" min="0" placeholder="如：900"></div>
        </div>
        <div class="draft-actions" style="margin-top:14px;">
          <button type="submit" class="btn-green" data-auto="1">提交并直接入账</button>
          <button type="submit" class="btn-primary" data-auto="0">仅生成待核草稿</button>
        </div>
      </form>
    </div>
  </section>

  <!-- 4. 品种与袋规词典 -->
  <section id="view-catalog" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>板栗品种、大中小标与口袋预设（config/catalog.yaml）</h2>
        <div class="head-tools">
          <button type="button" class="btn-sm" id="add-var-btn">+ 新增品种</button>
          <button type="button" class="btn-primary btn-sm" id="save-cat-btn">保存词典</button>
        </div>
      </div>
      <div class="grid-form" style="margin-bottom:14px;">
        <div class="field"><label for="cat-weights">常用袋装斤数（逗号分隔）</label><input id="cat-weights" value="30, 50, 100"></div>
        <div class="field"><label for="cat-grades">规格等级（逗号分隔）</label><input id="cat-grades" value="大标, 中标, 小标"></div>
      </div>
      <div tabindex="0" role="region" aria-labelledby="cat-cap" class="table-wrapper">
        <table>
          <caption id="cat-cap" class="sr-only">板栗品种词典配置表</caption>
          <thead>
            <tr><th>品种标准名</th><th>口音/谐音别名（逗号分隔）</th><th>默认口袋颜色</th><th>备注</th><th>操作</th></tr>
          </thead>
          <tbody id="cat-tbody"></tbody>
        </table>
      </div>
      <p style="font-size:12.5px;color:var(--sub);margin-top:10px;">保存后立即生效于网页端、OCR 归一与设备库存页；若需 O5 语音立刻识别新增品种，在设备顶栏点击一次【语音开关】重连即可。</p>
    </div>
  </section>

  <!-- 4.5 员工信息管理（支持网页增删改查；删除仅限网页端） -->
  <section id="view-staff" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>门店员工花名册管理（增删改查）</h2>
        <div class="head-tools">
          <input id="staff-q" type="search" placeholder="搜工号/姓名/岗位/电话">
          <button type="button" class="btn-primary btn-sm" id="add-staff-btn">+ 新增员工</button>
        </div>
      </div>
      <p style="font-size:12.5px;color:var(--sub);margin-bottom:12px;">员工信息支持在本网页端进行完整增删改查，也支持通过 O5 实时语音新增与修改；为防止误删，<strong>删除员工仅支持在网页工作台操作</strong>（删除时自动清除对应端侧人脸特征，同时保留历史考勤审计记录）。</p>
      <div tabindex="0" role="region" aria-labelledby="staff-cap" class="table-wrapper">
        <table>
          <caption id="staff-cap" class="sr-only">门店员工花名册管理表</caption>
          <thead>
            <tr><th>工号</th><th>姓名</th><th>岗位</th><th>联系电话</th><th>端侧人脸</th><th>备注</th><th>操作</th></tr>
          </thead>
          <tbody id="staff-tbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 5. 考勤与闭店只读日志 -->
  <section id="view-logs" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>考勤与闭店自主值守记录（只读防篡改）</h2>
        <span class="pill pill-sky">考勤打卡仅限松果 CAM 本机在场确认</span>
      </div>
      <div role="tablist" aria-label="日志分类">
        <button type="button" role="tab" id="tab-att" aria-selected="true">员工考勤明细</button>
        <button type="button" role="tab" id="tab-pat" aria-selected="false">闭店巡检与告警</button>
      </div>
      <div role="tabpanel" id="panel-att" aria-labelledby="tab-att">
        <div class="panel-inner">
          <div tabindex="0" role="region" aria-labelledby="att-cap" class="table-wrapper">
            <table>
              <caption id="att-cap" class="sr-only">当日员工正式考勤表</caption>
              <thead><tr><th>工号</th><th>姓名</th><th>日期</th><th>动作</th><th>时刻</th><th>状态</th></tr></thead>
              <tbody id="att-tbody"></tbody>
            </table>
          </div>
          <h3 style="font-size:14px;margin:16px 0 8px;">近期打卡拦截与尝试记录</h3>
          <div tabindex="0" role="region" aria-labelledby="att-try-cap" class="table-wrapper">
            <table>
              <caption id="att-try-cap" class="sr-only">打卡拦截记录</caption>
              <thead><tr><th>时间</th><th>工号</th><th>姓名</th><th>动作</th><th>结果</th><th>原因</th></tr></thead>
              <tbody id="att-try-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>
      <div role="tabpanel" id="panel-pat" aria-labelledby="tab-pat" hidden>
        <div class="panel-inner">
          <div tabindex="0" role="region" aria-labelledby="pat-cap" class="table-wrapper">
            <table>
              <caption id="pat-cap" class="sr-only">闭店巡检日志</caption>
              <thead><tr><th>巡检时间</th><th>状态</th><th>视觉判定摘要</th><th>关联告警</th><th>高清抓拍</th><th>飞书通知</th></tr></thead>
              <tbody id="pat-tbody"></tbody>
            </table>
          </div>
          <h3 style="font-size:14px;margin:16px 0 8px;">设备自动返回主页与省电保护日志</h3>
          <div tabindex="0" role="region" aria-labelledby="sys-ev-cap" class="table-wrapper">
            <table>
              <caption id="sys-ev-cap" class="sr-only">设备自动返回主页日志</caption>
              <thead><tr><th>时间</th><th>页面</th><th>原因类型</th><th>详细说明</th><th>语音播报</th></tr></thead>
              <tbody id="sys-ev-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- 6. 设备实时画面与演示重置 -->
  <section id="view-device" class="view" hidden>
    <div class="card">
      <div class="card-head">
        <h2>松果 CAM 实时屏幕镜像（640×480）</h2>
        <div class="head-tools">
          <a class="btn-link btn-sm" href="/mirror?clean=1" target="_blank" rel="noopener">纯净画中画窗口</a>
          <a class="btn-link btn-sm" href="/mirror/frame.jpg" download="pineakeeper_screen.jpg">保存单帧截图</a>
        </div>
      </div>
      <div class="mirror-box"><img id="mirror-img" alt="松果 CAM 实时画面"></div>
    </div>
    <div class="card">
      <div class="card-head">
        <h2>离线语音唤醒与省流设置（sherpa-onnx 3.3M · 0 Token 待机）</h2>
        <span id="wk-status-pill" class="pill pill-green">省流待唤醒</span>
      </div>
      <p style="font-size:12.5px;color:var(--sub);margin-bottom:12px;">待机时仅由本机离线监听自定义唤醒词（不耗云端 O5 Token）；命中后并行播报 O5 同款应答语并拉起实时对话，聊完说「先休息」或静默超时自动回待机。触发门限建议 0.20~0.35（越低越灵敏），输入任意中文即可自动转拼音，保存立即热生效。</p>
      <div class="grid-form" style="margin-bottom:12px;">
        <div class="field">
          <label for="wk-reply">唤醒瞬时应答语（建议 3~6 字）</label>
          <input id="wk-reply" maxlength="20" placeholder="在呢，请说。">
        </div>
        <div class="field">
          <label for="wk-idle">对话静默自动休眠（省 Token）</label>
          <select id="wk-idle">
            <option value="30">静默 30 秒自动休眠</option>
            <option value="60">静默 60 秒自动休眠（推荐）</option>
            <option value="90">静默 90 秒自动休眠</option>
            <option value="120">静默 120 秒自动休眠</option>
            <option value="0">不自动休眠（需手动或口令「先休息」）</option>
          </select>
        </div>
      </div>
      <div class="head-tools" style="margin:0 0 12px;gap:14px;">
        <label style="font-size:13px;display:flex;align-items:center;gap:6px;"><input id="wk-enabled" type="checkbox" checked> 启用离线语音唤醒省流模式（取消勾选则切为常开实时对话）</label>
      </div>
      <div class="table-wrapper" style="margin-bottom:10px;">
        <table>
          <thead><tr><th>自定义唤醒词（中文）</th><th>NPU 识别拼音（自动生成，可微调）</th><th style="width:110px;">触发门限</th><th style="width:76px;">操作</th></tr></thead>
          <tbody id="wk-tbody"></tbody>
        </table>
      </div>
      <div class="head-tools" style="gap:8px;flex-wrap:wrap;margin-bottom:10px;">
        <input id="wk-new-phrase" placeholder="输入新唤醒词（2~8个汉字，如：小栗子、老板查账）" style="flex:1;min-width:220px;padding:8px 11px;border:1px solid var(--border);border-radius:10px;font-size:13.5px;">
        <button type="button" class="btn-sm" id="wk-add-btn">＋ 自动转拼音并添加</button>
      </div>
      <div class="draft-actions">
        <button type="button" class="btn-primary btn-sm" id="wk-save-btn">保存唤醒设置并热生效</button>
        <button type="button" class="btn-sm" id="wk-reset-btn">恢复默认（你好松果 / 松果掌柜）</button>
      </div>
    </div>
    <div class="card">
      <div class="card-head">
        <h2>门店位置与天气联动设置（早 / 中 / 晚各查一次）</h2>
        <span id="wx-status-pill" class="pill pill-amber">未设位置</span>
      </div>
      <p style="font-size:12.5px;color:var(--sub);margin-bottom:12px;">设置门店所在城市或区县后，语音查天气默认查门店当地，系统每天早（05-10点）/ 中（11-16点）/ 晚（17-23点）各自动查一次，销售入账也会自动记录当时天气。</p>
      <form id="weather-form">
        <div class="grid-form" style="margin-bottom:10px;">
          <div class="field">
            <label for="wx-location">门店所在城市 / 区县</label>
            <input id="wx-location" placeholder="如：迁西、北京、杭州、成都" autocomplete="off">
          </div>
          <div class="field">
            <label>当前天气与今日早/中/晚快照</label>
            <div id="wx-summary-box" style="padding:8px 11px;border-radius:10px;background:#FAF8F4;border:1px solid var(--border);font-size:13px;color:var(--mid);">尚未设置门店位置</div>
          </div>
        </div>
        <div class="head-tools" style="margin-bottom:12px;gap:6px;flex-wrap:wrap;" id="wx-presets">
          <button type="button" class="btn-sm wx-preset-btn" data-loc="迁西">迁西</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="北京">北京</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="上海">上海</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="杭州">杭州</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="广州">广州</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="深圳">深圳</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="成都">成都</button>
          <button type="button" class="btn-sm wx-preset-btn" data-loc="南京">南京</button>
        </div>
        <div class="draft-actions">
          <button type="submit" class="btn-primary btn-sm">保存门店位置并拉取天气</button>
          <button type="button" class="btn-green btn-sm" id="wx-refresh-btn">立即手动刷新天气</button>
        </div>
      </form>
    </div>
    <div class="card">
      <div class="card-head">
        <h2>飞书群机器人推送设置（单向推送 · 不回写账本）</h2>
        <span id="fs-status-pill" class="pill pill-amber">未配置</span>
      </div>
      <p style="font-size:12.5px;color:var(--sub);margin-bottom:12px;">在飞书群 → 设置 → 群机器人 → 添加「自定义机器人」，复制 Webhook 粘贴于此。配置仅保存在设备私有目录（0600 权限），绝不写入代码仓库。</p>
      <form id="feishu-form">
        <div class="grid-form">
          <div class="field" style="grid-column:1 / -1;">
            <label for="fs-webhook">飞书自定义机器人 Webhook 地址 <small id="fs-masked" style="color:var(--brand);font-weight:500;"></small></label>
            <input id="fs-webhook" type="url" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." autocomplete="off">
          </div>
          <div class="field" style="grid-column:1 / -1;">
            <label for="fs-secret">签名校验密钥（可选；若机器人未开启签名校验请留空）</label>
            <input id="fs-secret" type="password" placeholder="留空表示保持原密钥或不使用签名校验" autocomplete="off">
          </div>
          <div class="field">
            <label for="fs-app-id">飞书自建应用 App ID（可选 · 用于告警随卡发高清图） <small id="fs-app-masked" style="color:var(--brand);font-weight:500;"></small></label>
            <input id="fs-app-id" type="text" placeholder="cli_xxxxxxxxxxxxxxxx（开通 im:resource 权限）" autocomplete="off">
          </div>
          <div class="field">
            <label for="fs-app-secret">飞书自建应用 App Secret（可选 · 0600 私有保存）</label>
            <input id="fs-app-secret" type="password" placeholder="留空表示保持原密钥" autocomplete="off">
          </div>
        </div>
        <div class="head-tools" style="margin:12px 0;gap:14px;">
          <label style="font-size:13px;display:flex;align-items:center;gap:6px;"><input id="fs-enabled" type="checkbox" checked> 启用飞书推送</label>
          <label style="font-size:13px;display:flex;align-items:center;gap:6px;"><input id="fs-alert" type="checkbox" checked> 闭店入侵与六轴防搬动自动推红卡</label>
          <label style="font-size:13px;display:flex;align-items:center;gap:6px;"><input id="fs-shortage" type="checkbox" checked> 2A 账面欠库自动推橙卡</label>
        </div>
        <div class="draft-actions">
          <button type="submit" class="btn-primary btn-sm">保存飞书配置</button>
          <button type="button" class="btn-green btn-sm" id="fs-test-btn">发送测试卡片</button>
          <button type="button" class="btn-sm" id="fs-report-btn">推送今日经营日报</button>
          <button type="button" class="btn-sm" id="fs-retry-btn">补发失败告警 (<span id="fs-failed-n">0</span>)</button>
          <button type="button" class="btn-danger btn-sm" id="fs-clear-btn">清除配置</button>
        </div>
      </form>
    </div>
    <div class="card" id="demo-reset-card" style="border-color:#FECACA;">
      <div class="card-head">
        <h2 style="color:var(--rose);">演示数据重置（危险操作）</h2>
        <button type="button" class="btn-danger" id="open-reset-btn">清空演示数据</button>
      </div>
      <p style="font-size:13px;color:var(--sub);">清空全部销售/取货流水、待核草稿、考勤与闭店巡检记录（保留板栗品种预设词典），方便重新录制演示视频。点击后需二次输入确认文字，清空前自动备份演示库。</p>
    </div>
  </section>
</main>

<!-- Native Modal Dialog 1: 编辑待核草稿 -->
<dialog id="edit-draft-dlg" closedby="any" aria-labelledby="edit-dlg-title">
  <h1 id="edit-dlg-title">编辑待核草稿</h1>
  <form id="edit-draft-form">
    <input type="hidden" id="ed-id">
    <div class="field"><label for="ed-index">选择要修改的明细</label><select id="ed-index"></select></div>
    <div class="grid-form">
      <div class="field"><label for="ed-region">地区（选填）</label><input id="ed-region" list="lg-region-dl" placeholder="如：内江 / 唐山"></div>
      <div class="field"><label for="ed-customer">客户</label><input id="ed-customer"></div>
      <div class="field"><label for="ed-variety">品种</label><input id="ed-variety" required></div>
      <div class="field"><label for="ed-grade">规格</label><select id="ed-grade"><option value="">不区分</option><option value="大标">大标</option><option value="中标">中标</option><option value="小标">小标</option></select></div>
      <div class="field"><label for="ed-qty">数量</label><input id="ed-qty" type="number" step="any" min="0.01" required></div>
      <div class="field"><label for="ed-unit">单位</label><select id="ed-unit"><option value="袋">袋</option><option value="斤">斤</option><option value="公斤">公斤</option><option value="箱">箱</option></select></div>
      <div class="field"><label for="ed-bw">每袋斤数</label><input id="ed-bw" type="number" step="any" min="0"></div>
      <div class="field"><label for="ed-price">单价(元)</label><input id="ed-price" type="number" step="any" min="0"></div>
      <div class="field"><label for="ed-basis">计价单位</label><select id="ed-basis"><option value="">未指定</option><option>元/斤</option><option>元/公斤</option><option>元/袋</option><option>元/箱</option></select></div>
          <div class="field"><label for="ed-amount">金额(元)</label><input id="ed-amount" type="number" step="any" min="0"></div>
    </div>
    <div class="dlg-actions">
      <button type="button" id="ed-cancel">取消</button>
      <button type="submit" class="btn-primary">保存修改</button>
    </div>
  </form>
</dialog>

<!-- Native Modal Dialog 2: 清空演示数据二次确认（autofocus 在安全取消按钮） -->
<dialog id="reset-dlg" aria-labelledby="reset-dlg-title">
  <h1 id="reset-dlg-title">确认清空全部演示数据？</h1>
  <p style="font-size:13.5px;color:var(--mid);margin-bottom:12px;">此操作会清空销售账本、库存变动、待核草稿、考勤与巡检记录（保留品种词典），且不可撤销。</p>
  <div class="field">
    <label for="reset-confirm-input">请输入「清空演示数据」以解锁按钮</label>
    <input id="reset-confirm-input" placeholder="清空演示数据">
  </div>
  <form method="dialog" class="dlg-actions">
    <button value="cancel" autofocus>取消保留</button>
    <button value="confirm" id="reset-do-btn" class="btn-danger" disabled>确认清空</button>
  </form>
</dialog>

<!-- Native Modal Dialog 3: 告警高清取证原图预览 -->
<dialog id="evidence-dlg" closedby="any" aria-labelledby="ev-dlg-title" style="width:min(860px,calc(100% - 28px));">
  <h1 id="ev-dlg-title">告警高清现场抓拍</h1>
  <p id="ev-dlg-sub" style="font-size:13px;color:var(--sub);margin-bottom:10px;"></p>
  <div style="border-radius:14px;overflow:hidden;border:1px solid var(--border);background:#1C1917;">
    <img id="ev-dlg-img" alt="告警高清现场抓拍" style="display:block;width:100%;max-height:66vh;object-fit:contain;">
  </div>
  <div class="dlg-actions">
    <a id="ev-dlg-dl" class="btn-link btn-sm" download="alert_hd.jpg">下载原图</a>
    <button type="button" class="btn-primary btn-sm" id="ev-dlg-close">关闭</button>
  </div>
</dialog>

<!-- Native Modal Dialog 4: 新增/编辑员工信息 -->
<dialog id="staff-edit-dlg" closedby="any" aria-labelledby="staff-dlg-title">
  <h1 id="staff-dlg-title">新增员工</h1>
  <form id="staff-edit-form">
    <input type="hidden" id="sf-mode" value="add">
    <div class="grid-form">
      <div class="field">
        <label for="sf-id">工号（新增留空自动分配）</label>
        <input id="sf-id" placeholder="如 S002" autocomplete="off">
      </div>
      <div class="field">
        <label for="sf-name">员工姓名（必填）</label>
        <input id="sf-name" required maxlength="24" placeholder="如：张三" autocomplete="off">
      </div>
      <div class="field">
        <label for="sf-role">岗位</label>
        <input id="sf-role" maxlength="16" value="店员" placeholder="如：店长 / 店员 / 库管">
      </div>
      <div class="field">
        <label for="sf-phone">联系电话（选填）</label>
        <input id="sf-phone" maxlength="24" placeholder="如：13800138000" autocomplete="off">
      </div>
      <div class="field" style="grid-column:1 / -1;">
        <label for="sf-note">备注（选填）</label>
        <input id="sf-note" maxlength="80" placeholder="如：早班负责冷库提货" autocomplete="off">
      </div>
    </div>
    <div class="dlg-actions">
      <button type="button" id="sf-cancel">取消</button>
      <button type="submit" class="btn-primary">保存员工信息</button>
    </div>
  </form>
</dialog>

<!-- Native Modal Dialog 5: 删除员工确认（仅网页端支持删除，默认聚焦取消按钮） -->
<dialog id="staff-del-dlg" aria-labelledby="staff-del-title">
  <h1 id="staff-del-title" style="color:var(--rose);">确认删除该员工？</h1>
  <p id="staff-del-msg" style="font-size:13.5px;color:var(--mid);margin-bottom:12px;"></p>
  <form method="dialog" class="dlg-actions">
    <button value="cancel" autofocus>取消保留</button>
    <button value="confirm" class="btn-danger">确认删除</button>
  </form>
</dialog>

<!-- Native Modal Dialog 6: 新增/编辑正式流水记录 -->
<dialog id="ledger-edit-dlg" closedby="any" aria-labelledby="lg-dlg-title">
  <h1 id="lg-dlg-title">新增流水记录</h1>
  <form id="ledger-edit-form">
    <input type="hidden" id="lg-move-id" value="">
    <div class="grid-form">
      <div class="field"><label for="lg-date">业务日期</label><input id="lg-date" type="date" required></div>
      <div class="field"><label for="lg-kind">流水类型</label><select id="lg-kind"><option value="sale">销售出货</option><option value="pickup">库房取货 (1B)</option></select></div>
      <div class="field"><label for="lg-region">地区（选填）</label><input id="lg-region" list="lg-region-dl" placeholder="如：内江 / 唐山 / 承德"><datalist id="lg-region-dl"></datalist></div>
      <div class="field"><label for="lg-customer">客户（选填）</label><input id="lg-customer" placeholder="如：李三哥 / 老王"></div>
      <div class="field"><label for="lg-variety">品种名称</label><input id="lg-variety" list="lg-variety-dl" required placeholder="如：迁西板栗 / 勾七板栗"><datalist id="lg-variety-dl"></datalist></div>
      <div class="field"><label for="lg-grade">规格等级</label><select id="lg-grade"><option value="">未分标</option><option value="大标">大标</option><option value="中标">中标</option><option value="小标">小标</option></select></div>
      <div class="field"><label for="lg-color">口袋颜色</label><select id="lg-color"><option value="">自动匹配</option><option value="红袋">红袋</option><option value="蓝袋">蓝袋</option><option value="绿袋">绿袋</option><option value="黄袋">黄袋</option><option value="白袋">白袋</option><option value="橙袋">橙袋</option><option value="紫袋">紫袋</option><option value="黑袋">黑袋</option></select></div>
      <div class="field"><label for="lg-qty">数量</label><input id="lg-qty" type="number" step="any" min="0.01" required placeholder="如：200"></div>
      <div class="field"><label for="lg-unit">单位</label><select id="lg-unit"><option value="斤">斤</option><option value="袋">袋</option><option value="公斤">公斤</option><option value="箱">箱</option></select></div>
      <div class="field" id="lg-bw-wrap" style="display:none;"><label for="lg-bw">每袋斤数</label><input id="lg-bw" type="number" step="any" min="1" value="50"></div>
      <div class="field" id="lg-amt-wrap"><label for="lg-amount">总金额（元）</label><input id="lg-amount" type="number" step="any" min="0" placeholder="如：1600"></div>
      <div class="field" style="grid-column:1 / -1;"><label for="lg-weather">当时天气（留空自动填当日天气）</label><input id="lg-weather" placeholder="如：迁西 · 晴 18℃"></div>
    </div>
    <div class="dlg-actions">
      <button type="button" id="lg-cancel">取消</button>
      <button type="submit" class="btn-primary">保存流水并同步库存</button>
    </div>
  </form>
</dialog>

<!-- Native Modal Dialog 7: 删除正式流水二次确认 -->
<dialog id="ledger-del-dlg" aria-labelledby="lg-del-title">
  <h1 id="lg-del-title" style="color:var(--rose);">确认删除该条流水？</h1>
  <p id="lg-del-msg" style="font-size:13.5px;color:var(--mid);margin-bottom:12px;"></p>
  <form method="dialog" class="dlg-actions">
    <button value="cancel" autofocus>取消保留</button>
    <button value="confirm" class="btn-danger">确认删除并回退库存</button>
  </form>
</dialog>

<div id="toast" class="toast" role="status" aria-live="polite"></div>

<script>
const BAG_COLORS = {
  "红袋":["#FEE2E2","#DC2626"],"蓝袋":["#DBEAFE","#2563EB"],"绿袋":["#DCFCE7","#16A34A"],
  "黄袋":["#FEF3C7","#CA8A04"],"橙袋":["#FFEDD5","#EA580C"],"紫袋":["#F3E8FF","#9333EA"],
  "白袋":["#F3F4F6","#6B7280"],"黑袋":["#E5E7EB","#1F2937"]
};
let state = { catalog: null, drafts: [], wake: null, staff: [], ledgerRows: [], currentView: 'overview' };

function todayISO(){
  const d = new Date();
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
}
const dateEl = document.getElementById('biz-date');
dateEl.value = todayISO();

function toast(msg){
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(toast._t);
  toast._t = setTimeout(()=>{ el.style.display = 'none'; }, 2800);
}
function esc(s){
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}
function bagPill(color){
  if (!color) return '<span style="color:var(--sub)">—</span>';
  const st = BAG_COLORS[color] || ['#F3F4F6','#44403C'];
  return `<span class="pill" style="background:${st[0]};color:${st[1]}"><span class="pill-dot" style="background:${st[1]}"></span>${esc(color)}</span>`;
}
async function api(url, opts={}){
  const resp = await fetch(url, opts);
  if (resp.status === 401){ location.replace('/?expired=1'); throw new Error('登录已过期，请重新认证'); }
  const data = await resp.json().catch(()=>({}));
  if (!resp.ok) throw new Error(data.error || ('请求失败 ' + resp.status));
  return data;
}
// 30 分钟前端闲置自动锁屏退出（与后端 30 分钟会话超时双重保障）
(function(){
  const IDLE_MS = 30 * 60 * 1000;
  let lastAct = Date.now();
  const mark = () => { lastAct = Date.now(); };
  ['pointerdown','keydown','input','scroll','touchstart'].forEach(ev => window.addEventListener(ev, mark, {passive:true}));
  setInterval(() => {
    if (Date.now() - lastAct >= IDLE_MS){ location.replace('/?expired=1'); }
  }, 30000);
})();

// Fallback for closedby="any" where unsupported (modern-web-guidance: dialog)
if (!('closedBy' in HTMLDialogElement.prototype)){
  const outside = (e, d) => {
    const r = d.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const d of document.querySelectorAll('dialog[closedby="any"]')){
    let downOut = false;
    d.addEventListener('pointerdown', e => { downOut = outside(e, d); });
    d.addEventListener('pointerup', e => { if (downOut && outside(e, d)) d.close(); });
  }
}

function switchView(name){
  state.currentView = name;
  document.querySelectorAll('nav.main-nav button').forEach(b => {
    if (b.dataset.view === name) b.setAttribute('aria-current','page');
    else b.removeAttribute('aria-current');
  });
  document.querySelectorAll('main > section.view').forEach(sec => {
    sec.hidden = (sec.id !== 'view-' + name);
  });
  const mImg = document.getElementById('mirror-img');
  if (name === 'device') mImg.src = '/mirror/stream.mjpg';
  else mImg.removeAttribute('src');
  loadCurrentView();
}
document.querySelectorAll('nav.main-nav button').forEach(b => b.addEventListener('click', () => switchView(b.dataset.view)));

// Sub-tabs inside logs
document.querySelectorAll('[role="tab"]').forEach(tab => {
  tab.addEventListener('click', () => {
    const isAtt = tab.id === 'tab-att';
    document.getElementById('tab-att').setAttribute('aria-selected', String(isAtt));
    document.getElementById('tab-pat').setAttribute('aria-selected', String(!isAtt));
    document.getElementById('panel-att').hidden = !isAtt;
    document.getElementById('panel-pat').hidden = isAtt;
  });
});

function shiftDateISO(daysDelta){
  const d = new Date();
  d.setDate(d.getDate() + daysDelta);
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
}
function buildLedgerQuery(){
  const df = document.getElementById('ledger-date-from')?.value || '';
  const dt = document.getElementById('ledger-date-to')?.value || '';
  const k = document.getElementById('ledger-kind')?.value || '';
  const r = document.getElementById('ledger-region')?.value || '';
  const v = document.getElementById('ledger-variety')?.value || '';
  const g = document.getElementById('ledger-grade')?.value || '';
  const q = (document.getElementById('ledger-q')?.value || '').trim();
  const p = new URLSearchParams();
  if (df) p.set('date_from', df);
  if (dt) p.set('date_to', dt);
  if (k) p.set('kind', k);
  if (r) p.set('region', r);
  if (v) p.set('variety', v);
  if (g) p.set('grade', g);
  if (q) p.set('q', q);
  return p.toString();
}
function updateExportLinks(){
  document.getElementById('export-csv-btn').href = '/api/export.csv?date=' + encodeURIComponent(dateEl.value);
  const qs = buildLedgerQuery();
  document.getElementById('ledger-export-btn').href = '/api/export.csv' + (qs ? ('?' + qs) : '');
}

async function loadOverview(){
  const d = await api('/api/overview?date=' + encodeURIComponent(dateEl.value));
  document.getElementById('kpi-sales').textContent = '¥' + Number(d.confirmed_sales_yuan).toFixed(2);
  document.getElementById('kpi-sales-sub').textContent = `已确认 ${d.confirmed_sale_orders} 条销售明细`;
  const sc = document.getElementById('kpi-stock-card');
  sc.classList.toggle('danger', d.shortage_count > 0);
  document.getElementById('kpi-shortage').textContent = d.shortage_count > 0 ? `欠库 ${d.shortage_count} 项` : `${d.stock_items.length} 项在库`;
  document.getElementById('kpi-io-sub').textContent = `今日取货 ${d.today_pickup_jin} 斤 · 售出 ${d.today_sold_jin} 斤`;
  document.getElementById('kpi-pending').textContent = `${d.pending_count} 笔`;
  document.getElementById('kpi-voice-sub').textContent = `设备语音：${d.voice_state}`;
  document.getElementById('kpi-staff').textContent = `${d.clocked_in} 人`;
  document.getElementById('kpi-patrol-sub').textContent = `最近巡检：${d.last_patrol}`;
  const wxPill = document.getElementById('store-weather-pill');
  if (d.weather && d.weather.configured){
    const wtxt = d.weather.has_weather
      ? `${d.weather.location} ${d.weather.summary}`
      : `${d.weather.location} · 待刷新`;
    wxPill.textContent = wtxt;
    wxPill.className = 'pill pill-sky';
    wxPill.title = '点击管理门店位置或手动刷新天气';
  } else {
    wxPill.textContent = '未设门店位置 · 点击设置';
    wxPill.className = 'pill pill-amber';
    wxPill.title = '尚未设置门店位置，点击去设置';
  }
  const batEl = document.getElementById('device-bat-pill');
  if (d.battery && d.battery.available && d.battery.percent !== null){
    batEl.hidden = false;
    const chg = d.battery.charging ? '充电中 ' : '电量 ';
    const vTxt = d.battery.voltage_v ? ` (${Number(d.battery.voltage_v).toFixed(2)}V)` : '';
    batEl.textContent = `${chg}${d.battery.percent}%`;
    batEl.title = `板载 CW2015 实时电量 ${d.battery.percent}%${vTxt}`;
    batEl.className = 'pill ' + (d.battery.low ? 'pill-rose' : (d.battery.charging ? 'pill-sky' : 'pill-green'));
  } else {
    batEl.hidden = true;
  }

  const tb = document.getElementById('stock-tbody');
  if (!d.stock_items.length){
    tb.innerHTML = '<tr><td colspan="7" class="empty">暂无库存记录，可在松果 CAM 语音说“从冻库取 8 袋 100 斤装迁西板栗大标”或点右上角登记取货</td></tr>';
    return;
  }
  tb.innerHTML = d.stock_items.map(it => {
    const gradeTag = it.grade ? ` <span class="pill pill-brand">${esc(it.grade)}</span>` : '';
    const status = it.shortage_warning
      ? `<span class="pill pill-rose">欠库 ${it.need_pickup} ${esc(it.base_unit)}</span> <button type="button" class="btn-sm btn-primary restock-btn" data-v="${esc(it.variety_name)}" data-g="${esc(it.grade||'')}" data-c="${esc(it.bag_color||'')}" data-q="${it.need_pickup}" data-u="${esc(it.base_unit)}">一键补录</button>`
      : `<span class="pill pill-green">现货充足</span>`;
    return `<tr class="${it.shortage_warning?'shortage-row':''}">
      <th scope="row">${esc(it.variety_name)}${gradeTag}</th>
      <td data-label="口袋颜色">${bagPill(it.bag_color)}</td>
      <td data-label="当前结存"><strong>${it.balance} ${esc(it.base_unit)}</strong></td>
      <td data-label="当日取货">${it.today_pickup} ${esc(it.base_unit)}</td>
      <td data-label="当日销量">${it.today_sold} ${esc(it.base_unit)}</td>
      <td data-label="当日销售额">¥${Number(it.today_sales_yuan).toFixed(2)}</td>
      <td data-label="状态与操作">${status}</td>
    </tr>`;
  }).join('');
  tb.querySelectorAll('.restock-btn').forEach(btn => btn.addEventListener('click', () => {
    switchView('drafts');
    document.getElementById('m-kind').value = 'pickup';
    syncManualKind();
    document.getElementById('m-variety').value = btn.dataset.v;
    document.getElementById('m-grade').value = btn.dataset.g;
    if (btn.dataset.c) document.getElementById('m-color').value = btn.dataset.c;
    document.getElementById('m-unit').value = btn.dataset.u || '斤';
    syncManualUnit();
    document.getElementById('m-qty').value = btn.dataset.q;
    toast(`已带入 ${btn.dataset.v} 补录 ${btn.dataset.q}${btn.dataset.u}，确认即可入库`);
  }));
}

let ledgerPage = 1, ledgerRequest = 0;
document.getElementById('ledger-prev').onclick = () => loadLedger(ledgerPage - 1);
document.getElementById('ledger-next').onclick = () => loadLedger(ledgerPage + 1);
async function loadLedger(page = 1){
  if (!Number.isInteger(page)) page = 1;
  const request = ++ledgerRequest;
  updateExportLinks();
  const qs = new URLSearchParams(buildLedgerQuery());
  qs.set('page',page);
  const res = await api('/api/ledger?' + qs);
  if (ledgerRequest !== request) return;
  ledgerPage = res.page;
  document.getElementById('ledger-prev').disabled = ledgerPage <= 1;
  document.getElementById('ledger-next').disabled = ledgerPage * 300 >= res.totals.count;
  state.ledgerRows = res.rows || [];

  // 动态同步地区下拉列表与自动补全
  const rSel = document.getElementById('ledger-region');
  const rDl = document.getElementById('lg-region-dl');
  const prevR = rSel ? rSel.value : '';
  const rArr = (res.regions || []).filter(Boolean);
  if (rSel){
    rSel.innerHTML = '<option value="">全部地区</option>' + rArr.map(rg => `<option value="${esc(rg)}">${esc(rg)}</option>`).join('') + '<option value="__NONE__">未填地区</option>';
    if (prevR && (prevR === '__NONE__' || rArr.includes(prevR))) rSel.value = prevR;
  }
  if (rDl) rDl.innerHTML = rArr.map(rg => `<option value="${esc(rg)}"></option>`).join('');

  // 动态同步品种下拉列表（词典预设 + 历史流水中出现过的品种）
  const vSel = document.getElementById('ledger-variety');
  const vDl = document.getElementById('lg-variety-dl');
  const prevV = vSel.value;
  const vSet = new Set(((state.catalog && state.catalog.varieties) || []).map(x => x.name));
  (res.varieties || []).forEach(v => { if (v) vSet.add(v); });
  const vArr = Array.from(vSet);
  vSel.innerHTML = '<option value="">全部品种</option>' + vArr.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
  if (prevV && vSet.has(prevV)) vSel.value = prevV;
  if (vDl) vDl.innerHTML = vArr.map(v => `<option value="${esc(v)}"></option>`).join('');

  const pill = document.getElementById('ledger-summary-pill');
  pill.textContent = '第 ' + ledgerPage + ' 页 · 共 ' + res.totals.count + ' 条 · 销售 ¥' + (res.totals.sales_cents/100).toFixed(2);

  const tb = document.getElementById('ledger-tbody');
  if (!state.ledgerRows.length){
    tb.innerHTML = '<tr><td colspan="11" class="empty">当前筛选条件下暂无流水记录</td></tr>';
    return;
  }
  const cmap = {voice_2step:'语音确认',touch:'触屏确认',web:'网页确认',cli:'命令行'};
  tb.innerHTML = state.ledgerRows.map(r => `<tr>
    <th scope="row">${esc(r.biz_date || (r.created_at||'').slice(0,10))} <small style="color:var(--sub)">${esc((r.created_at||'').slice(11,16))} #${r.move_id}</small></th>
    <td data-label="类型"><span class="pill ${r.kind==='pickup'?'pill-sky':'pill-green'}">${r.kind==='pickup'?'库房取货':'销售出货'}</span></td>
    <td data-label="地区">${r.region ? `<span class="pill pill-sky">${esc(r.region)}</span>` : '<span style="color:var(--sub)">—</span>'}</td>
    <td data-label="客户">${esc(r.customer||'—')}</td>
    <td data-label="品种规格">${esc(r.variety_name)}${r.grade?' ('+esc(r.grade)+')':''} ${bagPill(r.bag_color)}</td>
    <td data-label="包装换算">${esc(r.pack_desc)}</td>
    <td data-label="库存变动"><strong>${r.delta_base_qty>0?'+':''}${r.delta_base_qty}${esc(r.base_unit)}</strong></td>
    <td data-label="金额">¥${Number(r.amount_yuan).toFixed(2)}</td>
    <td data-label="当时天气">${r.weather_summary ? `<span class="pill pill-sky">${esc(r.weather_summary)}</span>` : '—'}</td>
    <td data-label="确认方式">${esc(cmap[r.confirmed_by]||r.confirmed_by)}</td>
    <td data-label="操作">
      <div class="draft-actions">
        <button type="button" class="btn-sm lg-edit-btn" data-id="${r.move_id}">编辑</button>
        <button type="button" class="btn-danger btn-sm lg-del-btn" data-id="${r.move_id}">删除</button>
      </div>
    </td>
  </tr>`).join('');
  tb.querySelectorAll('.lg-edit-btn').forEach(b => b.addEventListener('click', () => {
    const row = state.ledgerRows.find(x => String(x.move_id) === b.dataset.id);
    if (!row) return;
    document.getElementById('lg-dlg-title').textContent = `编辑流水 #${row.move_id}`;
    document.getElementById('lg-move-id').value = String(row.move_id);
    document.getElementById('lg-date').value = row.biz_date || todayISO();
    document.getElementById('lg-kind').value = row.kind || 'sale';
    document.getElementById('lg-region').value = row.region || '';
    document.getElementById('lg-customer').value = row.customer || '';
    document.getElementById('lg-variety').value = row.variety_name || '';
    document.getElementById('lg-grade').value = row.grade || '';
    document.getElementById('lg-color').value = row.bag_color || '';
    document.getElementById('lg-qty').value = String(Math.abs(Number(row.delta_base_qty || 0)));
    document.getElementById('lg-unit').value = row.base_unit || '斤';
    document.getElementById('lg-amount').value = row.kind === 'sale' ? String(Number(row.amount_yuan || 0)) : '';
    document.getElementById('lg-weather').value = row.weather_summary || '';
    syncLedgerDlgFields();
    document.getElementById('ledger-edit-dlg').showModal();
  }));
  tb.querySelectorAll('.lg-del-btn').forEach(b => b.addEventListener('click', () => {
    const row = state.ledgerRows.find(x => String(x.move_id) === b.dataset.id);
    if (!row) return;
    const dlg = document.getElementById('ledger-del-dlg');
    dlg.dataset.moveId = String(row.move_id);
    const kTxt = row.kind === 'pickup' ? '库房取货' : '销售出货';
    document.getElementById('lg-del-msg').textContent =
      `即将删除 #${row.move_id}（${row.biz_date} · ${kTxt} · ${row.variety_name}${row.grade?'('+row.grade+')':''} · ¥${Number(row.amount_yuan).toFixed(2)}），对应库存结存和销售额将同步回退。`;
    dlg.showModal();
  }));
}

async function loadDrafts(){
  const res = await api('/api/drafts');
  state.drafts = res.pending || [];
  document.getElementById('draft-count-pill').textContent = `${state.drafts.length} 笔待核`;
  const box = document.getElementById('drafts-list');
  if (!state.drafts.length){
    box.innerHTML = '<div class="empty">当前无待确认草稿（语音口述或松果 CAM 拍单后会自动出现在这里）</div>';
    return;
  }
  box.innerHTML = state.drafts.map(dr => {
    const dupNos = dr.duplicate_line_nos || [];
    const hasDup = dupNos.length > 0;
    const canDedup = hasDup && dupNos.length < (dr.lines || []).length;
    const warns = (dr.warnings||[]).length ? `<div class="draft-warn">异常/重复提示：${esc(dr.warnings.join('；'))}</div>` : '';
    const linesHtml = (dr.lines||[]).map((ln, idx) => {
      const dupBadge = ln.duplicate_hint ? ` <span class="pill pill-rose">重复 · ${esc(ln.duplicate_hint)}</span>` : '';
      return `<div style="font-size:13px;margin:4px 0;${ln.duplicate_hint ? 'background:var(--rose-soft);padding:4px 8px;border-radius:8px;' : ''}"><strong>#${ln.line_no || (idx+1)}</strong> ${ln.region ? `<span class="pill pill-brand">${esc(ln.region)}</span> ` : ''}${ln.customer ? `<span class="pill pill-sky">${esc(ln.customer)}</span> ` : ''}${esc(ln.variety_name)}${ln.grade?'('+esc(ln.grade)+')':''} ${bagPill(ln.bag_color)} — ${ln.pack_unit==='袋'&&ln.bag_weight_jin?`${ln.pack_qty}袋×${ln.bag_weight_jin}斤=${ln.base_qty}斤`:`${ln.base_qty}${esc(ln.base_unit)}`} ${dr.kind==='sale'?`· ¥${(ln.amount_cents/100).toFixed(2)}`:''}${dupBadge}</div>`;
    }).join('');
    const partyHead = [dr.region, dr.customer].filter(Boolean).join(' · ');
    const dupHeadPill = hasDup ? ` <span class="pill pill-rose">疑似今日重复 ×${dupNos.length}</span>` : '';
    const dedupBtn = canDedup ? `<button type="button" class="btn-primary btn-sm act-dedup" data-ver="${dr.version}" data-id="${dr.draft_id}">一键删重复条(${dupNos.length})</button>` : '';
    return `<div class="draft-card" style="${hasDup ? 'border-color:#FCA5A5;' : ''}">
      <div class="draft-head">
        <strong>#${dr.draft_id} · ${dr.kind==='pickup'?'库房取货草稿':'销售待核草稿'}${partyHead?'（'+esc(partyHead)+'）':''}${dupHeadPill}</strong>
        <span class="pill pill-amber">来源：${esc(dr.source)} · v${dr.version}</span>
      </div>
      ${linesHtml}
      ${warns}
      <div class="draft-actions">
        <button type="button" class="${hasDup ? 'btn-primary' : 'btn-green'} btn-sm act-confirm" data-id="${dr.draft_id}" data-ver="${dr.version}" data-dup="${hasDup ? '1' : '0'}">${hasDup ? '仍要确认入账' : '整单确认入账'}</button>
        ${dedupBtn}
        <button type="button" class="btn-sm act-edit" data-id="${dr.draft_id}">编辑改错</button>
        <button type="button" class="btn-danger btn-sm act-cancel" data-id="${dr.draft_id}">取消作废</button>
      </div>
    </div>`;
  }).join('');
  box.querySelectorAll('.act-confirm').forEach(b => b.addEventListener('click', async () => {
    try{
      const r = await api(`/api/drafts/${b.dataset.id}/confirm`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({version:Number(b.dataset.ver), allow_duplicates: b.dataset.dup === '1'})});
      toast(r.shortages && r.shortages.length ? '已确认入账（含 2A 欠库提醒）' : '已确认入账并同步设备');
      loadDrafts(); loadOverview();
    }catch(e){ toast(e.message); loadDrafts(); }
  }));
  box.querySelectorAll('.act-dedup').forEach(b => b.addEventListener('click', async () => {
    try{
      const r = await api(`/api/drafts/${b.dataset.id}/remove-duplicates`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({version:Number(b.dataset.ver)})});
      toast(`已一键剔除 ${r.removed_dup_count || 0} 条重复项，保留 ${(r.draft && r.draft.lines || []).length} 条新账`);
      loadDrafts(); loadOverview();
    }catch(e){ toast(e.message); }
  }));
  box.querySelectorAll('.act-cancel').forEach(b => b.addEventListener('click', async () => {
    try{
      await api(`/api/drafts/${b.dataset.id}/cancel`, {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
      toast('已取消草稿'); loadDrafts(); loadOverview();
    }catch(e){ toast(e.message); }
  }));
  box.querySelectorAll('.act-edit').forEach(b => b.addEventListener('click', () => {
    const dr = state.drafts.find(x => x.draft_id === Number(b.dataset.id));
    if (!dr || !dr.lines.length) return;
    const id = document.getElementById('ed-id');
    id.value = dr.draft_id;
    id.dataset.version = dr.version;
    const selector = document.getElementById('ed-index');
    selector.replaceChildren(...dr.lines.map(ln => new Option(
      '#' + ln.line_no + ' ' + (ln.customer || '') + ' ' + ln.variety_name, ln.line_no)));
    selector.onchange = () => {
      const ln = dr.lines[selector.selectedIndex];
      const values = {region:ln.region,customer:ln.customer,variety:ln.variety_name,grade:ln.grade,
        qty:ln.pack_qty,unit:ln.pack_unit,bw:ln.bag_weight_jin,price:ln.price_explicit ? ln.unit_price_yuan : '',
        basis:ln.price_explicit ? ln.price_basis : '',amount:ln.amount_cents ? ln.amount_cents/100 : ''};
      for (const [name,value] of Object.entries(values)) {
        const el = document.getElementById('ed-'+name);
        el.value = value ?? '';
        el.dataset.orig = el.value;
      }
    };
    selector.onchange();
    document.getElementById('edit-draft-dlg').showModal();
  }));
}

async function loadCatalog(){
  const res = await api('/api/catalog');
  state.catalog = res.catalog;
  const vSel = document.getElementById('m-variety');
  vSel.innerHTML = state.catalog.varieties.map(v => `<option value="${esc(v.name)}">${esc(v.name)}</option>`).join('');
  const cSel = document.getElementById('m-color');
  cSel.innerHTML = '<option value="">随品种默认</option>' + (state.catalog.bag_colors||[]).map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join('');

  document.getElementById('cat-weights').value = (state.catalog.common_bag_weights_jin||[30,50,100]).join(', ');
  document.getElementById('cat-grades').value = (state.catalog.grades||['大标','中标','小标']).join(', ');
  renderCatalogTable();
}

function renderCatalogTable(){
  const tb = document.getElementById('cat-tbody');
  const colors = state.catalog.bag_colors || ['红袋','蓝袋','绿袋','黄袋','白袋','橙袋','紫袋','黑袋'];
  tb.innerHTML = state.catalog.varieties.map((v, i) => `<tr>
    <th scope="row"><input class="c-name" data-i="${i}" value="${esc(v.name)}" style="width:130px"></th>
    <td data-label="别名"><input class="c-alias" data-i="${i}" value="${esc((v.aliases||[]).join(', '))}" style="width:100%"></td>
    <td data-label="默认袋色"><select class="c-col" data-i="${i}">${colors.map(c=>`<option value="${esc(c)}" ${c===v.default_bag_color?'selected':''}>${esc(c)}</option>`).join('')}</select></td>
    <td data-label="备注"><input class="c-note" data-i="${i}" value="${esc(v.notes||'')}" style="width:100%"></td>
    <td data-label="操作"><button type="button" class="btn-danger btn-sm del-var" data-i="${i}">删除</button></td>
  </tr>`).join('');
  tb.querySelectorAll('.del-var').forEach(b => b.addEventListener('click', () => {
    if (state.catalog.varieties.length <= 1) return toast('至少保留 1 个品种');
    state.catalog.varieties.splice(Number(b.dataset.i), 1);
    renderCatalogTable();
  }));
}

async function loadLogs(){
  const res = await api('/api/logs?date=' + encodeURIComponent(dateEl.value));
  const at = document.getElementById('att-tbody');
  at.innerHTML = res.attendance.length ? res.attendance.map(r => {
    const faceTag = r.confidence ? ` · 人脸 ${Math.round(Number(r.confidence)*100)}%` : '';
    return `<tr>
    <th scope="row"><code>${esc(r.staff_id)}</code></th>
    <td data-label="姓名"><strong>${esc(r.staff_name || '—')}</strong></td>
    <td data-label="日期">${esc(r.date)}</td>
    <td data-label="动作">${r.direction==='in'?'签到':'签退'}</td><td data-label="时刻">${esc(r.clock_time)}</td>
    <td data-label="状态"><span class="pill ${r.status==='normal'?'pill-green':'pill-amber'}">${esc(r.status)}${esc(faceTag)}</span></td>
  </tr>`;
  }).join('') : '<tr><td colspan="6" class="empty">当日暂无正式打卡记录</td></tr>';

  const reasonMap = {
    face_unregistered: '未录入人脸（禁止代打卡）',
    face_mismatch: '人脸与所选工号不符',
    outside_window: '非打卡时段',
    absent: '未检测到单人在场',
    unknown_staff: '未知工号',
    unconfirmed: '缺少本人确认',
    low_confidence: '人脸相似度偏低'
  };
  const tr = document.getElementById('att-try-tbody');
  tr.innerHTML = res.attendance_attempts.length ? res.attendance_attempts.map(r => `<tr>
    <th scope="row">${esc((r.date||'')+' '+(r.clock_time||''))}</th><td data-label="工号">${esc(r.staff_id||'未知')}</td>
    <td data-label="姓名">${esc(r.staff_name || '—')}</td>
    <td data-label="动作">${esc(r.direction||'—')}</td><td data-label="结果">${esc(r.status||'')}</td>
    <td data-label="原因">${esc(reasonMap[r.reason] || r.reason || '')}</td>
  </tr>`).join('') : '<tr><td colspan="6" class="empty">暂无打卡拦截记录</td></tr>';

  const pt = document.getElementById('pat-tbody');
  const fsMap = {sent:['pill-green','已推飞书'],failed:['pill-rose','推送失败'],running:['pill-amber','发送中'],off:['pill-sky','未开启'],pending:['pill-amber','待发送']};
  pt.innerHTML = res.patrol_checks.length ? res.patrol_checks.map(r => {
    const fm = fsMap[r.feishu] || ['pill-sky', r.feishu || '—'];
    const thumb = r.image_url
      ? `<button type="button" class="btn-sm ev-open-btn" data-url="${esc(r.image_url)}" data-title="告警 #${esc(r.alert_id||'')} · ${esc(r.ts||'')}" data-sub="${esc(r.detail||'')}" style="padding:2px;border-radius:8px;overflow:hidden;"><img src="${esc(r.image_url)}" alt="高清抓拍" style="width:68px;height:38px;object-fit:cover;display:block;border-radius:6px;"></button>`
      : '<span style="color:var(--sub)">—</span>';
    const stMap = {alert:['pill-rose','告警'],clear:['pill-green','正常'],disarmed:['pill-green','人脸解除'],disarm_denied:['pill-rose','刷脸拦截'],outside_window:['pill-sky','非闭店窗']};
    const sm = stMap[r.status] || ['pill-amber', r.status || ''];
    return `<tr>
    <th scope="row">${esc(r.ts||'')}</th>
    <td data-label="状态"><span class="pill ${sm[0]}">${esc(sm[1])}</span></td>
    <td data-label="判定摘要">${esc(r.detail||'')}</td>
    <td data-label="告警号">${r.alert_id?'#'+r.alert_id:'—'}</td>
    <td data-label="高清抓拍">${thumb}</td>
    <td data-label="飞书通知"><span class="pill ${fm[0]}">${esc(fm[1])}</span></td>
  </tr>`;
  }).join('') : '<tr><td colspan="6" class="empty">暂无闭店巡检记录</td></tr>';
  pt.querySelectorAll('.ev-open-btn').forEach(btn => btn.addEventListener('click', () => {
    document.getElementById('ev-dlg-title').textContent = btn.dataset.title || '告警高清现场抓拍';
    document.getElementById('ev-dlg-sub').textContent = btn.dataset.sub || '';
    document.getElementById('ev-dlg-img').src = btn.dataset.url;
    document.getElementById('ev-dlg-dl').href = btn.dataset.url;
    document.getElementById('evidence-dlg').showModal();
  }));

  const se = document.getElementById('sys-ev-tbody');
  if (se) {
    const pageMap = {attendance:'实时打卡', receipt:'拍单核账', patrol:'闭店值守', home:'主页'};
    const rsMap = {attendance_no_face_idle:'无人脸且语音已关', receipt_idle_timeout:'长时间未拍单'};
    const rows = res.system_events || [];
    se.innerHTML = rows.length ? rows.map(r => `<tr>
      <th scope="row">${esc(r.ts||'')}</th>
      <td data-label="页面"><span class="pill pill-sky">${esc(pageMap[r.page] || r.page || '')}</span></td>
      <td data-label="原因">${esc(rsMap[r.reason] || r.reason || '')}</td>
      <td data-label="详细说明">${esc(r.detail||'')}</td>
      <td data-label="语音播报"><span class="pill ${r.spoken?'pill-green':'pill-sky'}">${r.spoken?'已播报':'静默'}</span></td>
    </tr>`).join('') : '<tr><td colspan="5" class="empty">暂无自动返回主页日志</td></tr>';
  }
}

async function loadFeishuStatus(){
  try{
    const res = await api('/api/feishu');
    const st = res.feishu || {};
    const pill = document.getElementById('fs-status-pill');
    if (st.active){
      const imgTag = st.has_image_upload ? ' · 高清大图已启' : ' · 仅文字卡';
      pill.textContent = (st.has_secret ? '已启用(签名)' : '已启用') + imgTag;
      pill.className = 'pill pill-green';
    } else if (st.configured){
      pill.textContent = '已配置（已暂停）';
      pill.className = 'pill pill-amber';
    } else {
      pill.textContent = '未配置';
      pill.className = 'pill pill-amber';
    }
    document.getElementById('fs-masked').textContent = st.masked_url ? `当前：${st.masked_url}` : '';
    document.getElementById('fs-app-masked').textContent = st.masked_app_id ? `已配：${st.masked_app_id}` : '';
    document.getElementById('fs-enabled').checked = st.enabled !== false;
    document.getElementById('fs-alert').checked = st.notify_alert !== false;
    document.getElementById('fs-shortage').checked = st.notify_shortage !== false;
    document.getElementById('fs-failed-n').textContent = String(st.failed_alerts_count || 0);
  }catch(_e){}
}

function renderWakeTable(){
  const wk = state.wake || { enabled: true, idle_sleep_sec: 60, reply_text: '在呢，请说。', keywords: [] };
  const pill = document.getElementById('wk-status-pill');
  pill.textContent = wk.enabled ? `省流待唤醒 · ${wk.keywords.length} 个词` : '常开演示模式';
  pill.className = 'pill ' + (wk.enabled ? 'pill-green' : 'pill-amber');
  document.getElementById('wk-enabled').checked = wk.enabled !== false;
  document.getElementById('wk-reply').value = wk.reply_text || '在呢，请说。';
  const idleSel = document.getElementById('wk-idle');
  const iv = String(wk.idle_sleep_sec ?? 60);
  if (!Array.from(idleSel.options).some(o => o.value === iv)){
    const opt = document.createElement('option');
    opt.value = iv; opt.textContent = `静默 ${iv} 秒自动休眠`;
    idleSel.appendChild(opt);
  }
  idleSel.value = iv;

  const tb = document.getElementById('wk-tbody');
  tb.innerHTML = (wk.keywords || []).map((k, i) => `<tr>
    <th scope="row"><input class="wk-phrase" data-i="${i}" value="${esc(k.phrase)}" style="width:130px;"></th>
    <td data-label="NPU 识别拼音"><input class="wk-pinyin" data-i="${i}" value="${esc(k.pinyin)}" style="width:210px;font-family:monospace;"></td>
    <td data-label="触发门限"><input class="wk-gate" data-i="${i}" type="number" step="0.005" min="0.005" max="0.8" value="${esc(k.gate)}" style="width:88px;"></td>
    <td data-label="操作"><button type="button" class="btn-danger btn-sm wk-del" data-i="${i}">删除</button></td>
  </tr>`).join('');
  tb.querySelectorAll('.wk-del').forEach(b => b.addEventListener('click', () => {
    if ((state.wake.keywords || []).length <= 1) return toast('至少保留 1 个唤醒词');
    state.wake.keywords.splice(Number(b.dataset.i), 1);
    renderWakeTable();
  }));
}

async function loadWakeConfig(){
  try{
    const res = await api('/api/wake');
    state.wake = res.wake;
    renderWakeTable();
  }catch(_e){}
}

async function loadStaff(){
  const q = (document.getElementById('staff-q')?.value || '').trim();
  const res = await api('/api/staff?q=' + encodeURIComponent(q));
  state.staff = res.staff || [];
  const enrolled = new Set(res.enrolled_face_ids || []);
  const tb = document.getElementById('staff-tbody');
  if (!state.staff.length){
    tb.innerHTML = '<tr><td colspan="7" class="empty">暂无匹配的员工记录，可点右上角「+ 新增员工」或直接语音说“新增员工张三”</td></tr>';
    return;
  }
  tb.innerHTML = state.staff.map(s => {
    const facePill = enrolled.has(s.id)
      ? '<span class="pill pill-green">已录人脸</span>'
      : '<span class="pill pill-amber">未录人脸</span>';
    return `<tr>
      <th scope="row"><code>${esc(s.id)}</code></th>
      <td data-label="姓名"><strong>${esc(s.name)}</strong></td>
      <td data-label="岗位"><span class="pill pill-brand">${esc(s.role || '店员')}</span></td>
      <td data-label="联系电话">${esc(s.phone || '—')}</td>
      <td data-label="端侧人脸">${facePill}</td>
      <td data-label="备注">${esc(s.note || '—')}</td>
      <td data-label="操作">
        <div class="draft-actions">
          <button type="button" class="btn-sm sf-edit-btn" data-id="${esc(s.id)}">编辑</button>
          <button type="button" class="btn-danger btn-sm sf-del-btn" data-id="${esc(s.id)}" data-name="${esc(s.name)}">删除</button>
        </div>
      </td>
    </tr>`;
  }).join('');
  tb.querySelectorAll('.sf-edit-btn').forEach(b => b.addEventListener('click', () => {
    const s = state.staff.find(x => x.id === b.dataset.id);
    if (!s) return;
    document.getElementById('staff-dlg-title').textContent = `编辑员工 · ${s.id}`;
    document.getElementById('sf-mode').value = 'edit';
    const idEl = document.getElementById('sf-id');
    idEl.value = s.id;
    idEl.readOnly = true;
    document.getElementById('sf-name').value = s.name || '';
    document.getElementById('sf-role').value = s.role || '店员';
    document.getElementById('sf-phone').value = s.phone || '';
    document.getElementById('sf-note').value = s.note || '';
    document.getElementById('staff-edit-dlg').showModal();
  }));
  tb.querySelectorAll('.sf-del-btn').forEach(b => b.addEventListener('click', () => {
    const dlg = document.getElementById('staff-del-dlg');
    dlg.dataset.staffId = b.dataset.id;
    document.getElementById('staff-del-msg').textContent =
      `即将删除员工「${b.dataset.id} ${b.dataset.name}」，同时会清除其在松果 CAM 本地已录入的人脸特征（历史考勤记录会保留）。`;
    dlg.showModal();
  }));
}

function loadCurrentView(){
  updateExportLinks();
  if (state.currentView === 'overview') loadOverview();
  else if (state.currentView === 'ledger') loadLedger();
  else if (state.currentView === 'drafts') loadDrafts();
  else if (state.currentView === 'catalog') loadCatalog();
  else if (state.currentView === 'staff') loadStaff();
  else if (state.currentView === 'logs') loadLogs();
  else if (state.currentView === 'device'){ loadWeatherStatus(); loadWakeConfig(); loadFeishuStatus(); }
}

async function loadWeatherStatus(){
  try{
    const res = await api('/api/weather?date=' + encodeURIComponent(dateEl.value));
    const wx = res.weather || {};
    const pill = document.getElementById('wx-status-pill');
    const inp = document.getElementById('wx-location');
    const box = document.getElementById('wx-summary-box');
    if (wx.location && document.activeElement !== inp) inp.value = wx.location;
    if (wx.configured){
      pill.textContent = wx.display_name || wx.location;
      pill.className = 'pill pill-green';
      const slots = (wx.today_slots || []).map(s => ({morning:'早',noon:'中',evening:'晚'}[s]||s));
      const slotTxt = slots.length ? `今日已查：${slots.join('/')}` : '今日尚未拉取';
      box.textContent = wx.has_weather
        ? `${wx.summary} · ${slotTxt}${wx.fetched_at ? ' · ' + wx.fetched_at.slice(11,16) : ''}`
        : `已设位置「${wx.display_name || wx.location}」，点击下方立即刷新天气`;
    } else {
      pill.textContent = '未设位置';
      pill.className = 'pill pill-amber';
      box.textContent = '尚未设置门店位置（可在下方快捷点选或输入任意国内城市/区县）';
    }
  }catch(err){ /* ignore */ }
}

function syncManualKind(){
  const isSale = document.getElementById('m-kind').value === 'sale';
  document.getElementById('m-price-wrap').style.display = isSale ? '' : 'none';
  document.getElementById('m-amount-wrap').style.display = isSale ? '' : 'none';
}
function syncManualUnit(){
  document.getElementById('m-bw-wrap').style.display = document.getElementById('m-unit').value === '袋' ? '' : 'none';
}
document.getElementById('m-kind').addEventListener('change', syncManualKind);
document.getElementById('m-unit').addEventListener('change', syncManualUnit);
document.getElementById('quick-pickup-btn').addEventListener('click', () => {
  switchView('drafts'); document.getElementById('m-kind').value = 'pickup'; syncManualKind();
});
async function sendFeishuDailyReport(){
  try{
    const r = await api('/api/feishu/daily-report', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({date: dateEl.value})
    });
    toast(r.summary || '经营日报已推送到飞书群');
  }catch(err){ toast(err.message); }
}
document.getElementById('store-weather-pill').addEventListener('click', () => switchView('device'));
document.querySelectorAll('.wx-preset-btn').forEach(b => b.addEventListener('click', () => {
  document.getElementById('wx-location').value = b.dataset.loc;
}));
document.getElementById('weather-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const loc = document.getElementById('wx-location').value.trim();
  if (!loc) return toast('请先输入或点选门店所在城市');
  try{
    const r = await api('/api/weather/location', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({location: loc})
    });
    toast(r.message || `门店位置已设为「${loc}」`);
    loadWeatherStatus();
    loadOverview();
  }catch(err){ toast(err.message); }
});
document.getElementById('wx-refresh-btn').addEventListener('click', async () => {
  try{
    const r = await api('/api/weather/refresh', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
    toast(r.message || '天气已刷新');
    loadWeatherStatus();
    loadOverview();
  }catch(err){ toast(err.message); }
});
document.getElementById('quick-feishu-report-btn').addEventListener('click', sendFeishuDailyReport);
document.getElementById('fs-report-btn').addEventListener('click', sendFeishuDailyReport);
document.getElementById('feishu-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const body = {
    enabled: document.getElementById('fs-enabled').checked,
    notify_alert: document.getElementById('fs-alert').checked,
    notify_shortage: document.getElementById('fs-shortage').checked,
  };
  const urlVal = document.getElementById('fs-webhook').value.trim();
  const secVal = document.getElementById('fs-secret').value.trim();
  const appIdVal = document.getElementById('fs-app-id').value.trim();
  const appSecVal = document.getElementById('fs-app-secret').value.trim();
  if (urlVal) body.webhook_url = urlVal;
  if (secVal) body.secret = secVal;
  if (appIdVal) body.app_id = appIdVal;
  if (appSecVal) body.app_secret = appSecVal;
  try{
    await api('/api/feishu/config', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    document.getElementById('fs-webhook').value = '';
    document.getElementById('fs-secret').value = '';
    document.getElementById('fs-app-id').value = '';
    document.getElementById('fs-app-secret').value = '';
    toast('飞书推送配置已安全保存');
    loadFeishuStatus();
  }catch(err){ toast(err.message); }
});
document.getElementById('ev-dlg-close').addEventListener('click', () => document.getElementById('evidence-dlg').close());
document.getElementById('fs-test-btn').addEventListener('click', async () => {
  try{
    const r = await api('/api/feishu/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
    toast(r.message || '测试卡片已发送，请查看飞书群');
  }catch(err){ toast(err.message); }
});
document.getElementById('fs-retry-btn').addEventListener('click', async () => {
  try{
    const r = await api('/api/feishu/retry-alerts', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
    toast(`已尝试补发 ${r.attempted} 条：成功 ${r.sent}，失败 ${r.failed}`);
    loadFeishuStatus();
  }catch(err){ toast(err.message); }
});
document.getElementById('fs-clear-btn').addEventListener('click', async () => {
  try{
    await api('/api/feishu/config', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({clear:true})});
    document.getElementById('fs-webhook').value = '';
    document.getElementById('fs-secret').value = '';
    document.getElementById('fs-app-id').value = '';
    document.getElementById('fs-app-secret').value = '';
    toast('飞书配置已清除');
    loadFeishuStatus();
  }catch(err){ toast(err.message); }
});

document.getElementById('manual-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const autoConfirm = e.submitter && e.submitter.dataset.auto === '1';
  const kind = document.getElementById('m-kind').value;
  const unit = document.getElementById('m-unit').value;
  const line = {
    variety: document.getElementById('m-variety').value,
    grade: document.getElementById('m-grade').value || null,
    bag_color: document.getElementById('m-color').value || null,
    qty: Number(document.getElementById('m-qty').value),
    unit,
    bag_weight_jin: unit === '袋' ? Number(document.getElementById('m-bw').value || 0) || null : null,
    price_basis: document.getElementById('m-basis').value || null,
    unit_price: document.getElementById('m-price').value ? Number(document.getElementById('m-price').value) : null,
    amount: document.getElementById('m-amount').value ? Number(document.getElementById('m-amount').value) : null,
  };
  try{
    const res = await api('/api/drafts', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        kind,
        region: document.getElementById('m-region').value.trim() || null,
        customer: document.getElementById('m-customer').value.trim() || null,
        lines:[line],
        auto_confirm: autoConfirm
      })
    });
    toast(autoConfirm ? '已入账并同步松果 CAM！' : `草稿 #${res.draft.draft_id} 已生成`);
    document.getElementById('m-qty').value = '';
    document.getElementById('m-amount').value = '';
    loadDrafts(); loadOverview();
  }catch(err){ toast(err.message); loadDrafts(); }
});

document.getElementById('ed-cancel').addEventListener('click', () => document.getElementById('edit-draft-dlg').close());
document.getElementById('edit-draft-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const id = document.getElementById('ed-id').value;
  const changes = {line_no:Number(document.getElementById('ed-index').value),
                   version:Number(document.getElementById('ed-id').dataset.version)};
  for (const name of ['region','customer','variety','grade','qty','unit','bw','price','basis','amount']) {
    const el = document.getElementById('ed-'+name);
    if (el.value === el.dataset.orig) continue;
    const key = ({bw:'bag_weight_jin',price:'unit_price',basis:'price_basis'})[name] || name;
    if (el.type === 'number' && !el.value) {
      if (name === 'bw' && document.getElementById('ed-unit').value !== '袋') continue;
      return toast('请填入更正后的数字');
    }
    changes[key] = el.type === 'number' ? Number(el.value) : el.value.trim();
  }
  try{
    await api('/api/drafts/'+id+'/edit-line', {
      method:'POST', headers:{'Content-Type':'application/json'},body:JSON.stringify(changes)
    });
    document.getElementById('edit-draft-dlg').close();
    toast(`草稿 #${id} 已更新`);
    loadDrafts();
  }catch(err){ toast(err.message); }
});

document.getElementById('staff-q').addEventListener('input', () => { clearTimeout(loadStaff._t); loadStaff._t = setTimeout(loadStaff, 200); });
document.getElementById('add-staff-btn').addEventListener('click', () => {
  document.getElementById('staff-dlg-title').textContent = '新增员工';
  document.getElementById('sf-mode').value = 'add';
  const idEl = document.getElementById('sf-id');
  idEl.value = '';
  idEl.readOnly = false;
  document.getElementById('sf-name').value = '';
  document.getElementById('sf-role').value = '店员';
  document.getElementById('sf-phone').value = '';
  document.getElementById('sf-note').value = '';
  document.getElementById('staff-edit-dlg').showModal();
});
document.getElementById('sf-cancel').addEventListener('click', () => document.getElementById('staff-edit-dlg').close());
document.getElementById('staff-edit-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const mode = document.getElementById('sf-mode').value;
  const sid = document.getElementById('sf-id').value.trim();
  const payload = {
    name: document.getElementById('sf-name').value.trim(),
    role: document.getElementById('sf-role').value.trim() || '店员',
    phone: document.getElementById('sf-phone').value.trim(),
    note: document.getElementById('sf-note').value.trim(),
  };
  if (mode === 'add' && sid) payload.id = sid;
  try{
    if (mode === 'edit'){
      await api(`/api/staff/${encodeURIComponent(sid)}/update`, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
      });
      toast(`已更新员工「${sid} ${payload.name}」并同步设备`);
    } else {
      const r = await api('/api/staff', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
      });
      toast(`已新增员工「${r.staff.id} ${r.staff.name}」并同步设备`);
    }
    document.getElementById('staff-edit-dlg').close();
    loadStaff();
  }catch(err){ toast(err.message); }
});
const staffDelDlg = document.getElementById('staff-del-dlg');
staffDelDlg.addEventListener('close', async () => {
  const rv = staffDelDlg.returnValue;
  staffDelDlg.returnValue = '';
  const sid = staffDelDlg.dataset.staffId || '';
  if (rv === 'confirm' && sid){
    try{
      const r = await api(`/api/staff/${encodeURIComponent(sid)}/delete`, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm: true})
      });
      toast(r.message || `已删除员工 ${sid}`);
      loadStaff();
    }catch(err){ toast(err.message); }
  }
});
document.getElementById('add-var-btn').addEventListener('click', () => {
  state.catalog.varieties.push({id:'V'+(state.catalog.varieties.length+1), name:'新品种板栗', aliases:[], default_bag_color:'红袋', notes:''});
  renderCatalogTable();
});
document.getElementById('save-cat-btn').addEventListener('click', async () => {
  const names = document.querySelectorAll('.c-name');
  const aliases = document.querySelectorAll('.c-alias');
  const cols = document.querySelectorAll('.c-col');
  const notes = document.querySelectorAll('.c-note');
  const vars = Array.from(names).map((el, i) => ({
    id: (state.catalog.varieties[i] && state.catalog.varieties[i].id) || ('V'+(i+1)),
    name: el.value.trim(),
    aliases: aliases[i].value,
    default_bag_color: cols[i].value,
    notes: notes[i].value.trim(),
  }));
  const payload = {
    ...state.catalog,
    common_bag_weights_jin: document.getElementById('cat-weights').value.split(/[,，\s]+/).filter(Boolean).map(Number),
    grades: document.getElementById('cat-grades').value.split(/[,，\s]+/).filter(Boolean),
    varieties: vars,
  };
  try{
    await api('/api/catalog', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({catalog: payload})});
    toast('板栗品种词典已保存并同步！');
    loadCatalog();
  }catch(err){ toast(err.message); }
});

document.getElementById('wk-add-btn').addEventListener('click', async () => {
  const inp = document.getElementById('wk-new-phrase');
  const phrase = inp.value.trim();
  if (!phrase) return toast('请先输入自定义唤醒词');
  if (!state.wake) state.wake = { enabled: true, idle_sleep_sec: 60, reply_text: '在呢，请说。', keywords: [] };
  if (state.wake.keywords.length >= 6) return toast('最多支持 6 个自定义唤醒词');
  try{
    const res = await api('/api/wake/pinyin', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({phrase})});
    state.wake.keywords.push({ phrase, pinyin: res.pinyin, gate: res.default_gate });
    inp.value = '';
    renderWakeTable();
    toast(`已转拼音「${res.pinyin}」，请点保存生效`);
  }catch(err){ toast(err.message); }
});
document.getElementById('wk-save-btn').addEventListener('click', async () => {
  const phrases = document.querySelectorAll('.wk-phrase');
  const pinyins = document.querySelectorAll('.wk-pinyin');
  const gates = document.querySelectorAll('.wk-gate');
  const keywords = Array.from(phrases).map((el, i) => ({
    phrase: el.value.trim(),
    pinyin: pinyins[i].value.trim(),
    gate: Number(gates[i].value),
  }));
  const payload = {
    enabled: document.getElementById('wk-enabled').checked,
    idle_sleep_sec: Number(document.getElementById('wk-idle').value),
    reply_text: document.getElementById('wk-reply').value.trim() || '在呢，请说。',
    keywords,
  };
  try{
    const res = await api('/api/wake', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
    state.wake = res.wake;
    renderWakeTable();
    toast('离线唤醒词已保存并在松果 CAM 热生效！');
  }catch(err){ toast(err.message); }
});
document.getElementById('wk-reset-btn').addEventListener('click', async () => {
  try{
    const res = await api('/api/wake', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({reset: true})});
    state.wake = res.wake;
    renderWakeTable();
    toast('已恢复默认唤醒词（你好松果 / 松果掌柜）');
  }catch(err){ toast(err.message); }
});

// Reset demo modal (modern-web-guidance: dialog returnValue + reset)
const resetDlg = document.getElementById('reset-dlg');
const resetIn = document.getElementById('reset-confirm-input');
const resetDo = document.getElementById('reset-do-btn');
document.getElementById('open-reset-btn')?.addEventListener('click', () => {
  resetIn.value = ''; resetDo.disabled = true; resetDlg.showModal();
});
resetIn.addEventListener('input', () => { resetDo.disabled = (resetIn.value.trim() !== '清空演示数据'); });
resetDlg.addEventListener('close', async () => {
  const rv = resetDlg.returnValue;
  resetDlg.returnValue = '';
  if (rv === 'confirm'){
    try{
      await api('/api/demo/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm_text:'清空演示数据'})});
      toast('演示数据已全部清空，设备已同步归零');
      loadOverview();
    }catch(err){ toast(err.message); }
  }
});

function syncLedgerDlgFields(){
  const isSale = document.getElementById('lg-kind').value === 'sale';
  const isBag = document.getElementById('lg-unit').value === '袋';
  document.getElementById('lg-amt-wrap').style.display = isSale ? '' : 'none';
  document.getElementById('lg-bw-wrap').style.display = isBag ? '' : 'none';
}
document.getElementById('lg-kind').addEventListener('change', syncLedgerDlgFields);
document.getElementById('lg-unit').addEventListener('change', syncLedgerDlgFields);
document.getElementById('add-ledger-btn').addEventListener('click', () => {
  document.getElementById('lg-dlg-title').textContent = '新增流水记录';
  document.getElementById('lg-move-id').value = '';
  document.getElementById('lg-date').value = document.getElementById('ledger-date-to').value || dateEl.value || todayISO();
  document.getElementById('lg-kind').value = 'sale';
  document.getElementById('lg-region').value = '';
  document.getElementById('lg-customer').value = '';
  document.getElementById('lg-variety').value = '';
  document.getElementById('lg-grade').value = '';
  document.getElementById('lg-color').value = '';
  document.getElementById('lg-qty').value = '';
  document.getElementById('lg-unit').value = '斤';
  document.getElementById('lg-bw').value = '50';
  document.getElementById('lg-amount').value = '';
  document.getElementById('lg-weather').value = '';
  syncLedgerDlgFields();
  document.getElementById('ledger-edit-dlg').showModal();
});
document.getElementById('lg-cancel').addEventListener('click', () => document.getElementById('ledger-edit-dlg').close());
document.getElementById('ledger-edit-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const mid = document.getElementById('lg-move-id').value.trim();
  const unit = document.getElementById('lg-unit').value;
  const kind = document.getElementById('lg-kind').value;
  const payload = {
    biz_date: document.getElementById('lg-date').value,
    kind,
    region: document.getElementById('lg-region').value.trim(),
    customer: document.getElementById('lg-customer').value.trim(),
    variety: document.getElementById('lg-variety').value.trim(),
    grade: document.getElementById('lg-grade').value,
    bag_color: document.getElementById('lg-color').value,
    qty: Number(document.getElementById('lg-qty').value),
    unit,
    bag_weight_jin: unit === '袋' ? Number(document.getElementById('lg-bw').value || 50) : null,
    amount: kind === 'sale' && document.getElementById('lg-amount').value !== '' ? Number(document.getElementById('lg-amount').value) : null,
    weather_summary: document.getElementById('lg-weather').value.trim(),
  };
  try{
    if (mid){
      await api(`/api/ledger/${encodeURIComponent(mid)}/update`, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
      });
      toast(`已更新流水 #${mid} 并同步库存与销售额`);
    } else {
      await api('/api/ledger', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
      });
      toast('已新增流水记录并同步松果 CAM');
    }
    document.getElementById('ledger-edit-dlg').close();
    loadLedger();
    loadOverview();
  }catch(err){ toast(err.message); }
});
const ledgerDelDlg = document.getElementById('ledger-del-dlg');
ledgerDelDlg.addEventListener('close', async () => {
  const rv = ledgerDelDlg.returnValue;
  ledgerDelDlg.returnValue = '';
  const mid = ledgerDelDlg.dataset.moveId || '';
  if (rv === 'confirm' && mid){
    try{
      await api(`/api/ledger/${encodeURIComponent(mid)}/delete`, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm: true})
      });
      toast(`已删除流水 #${mid} 并回退库存`);
      loadLedger();
      loadOverview();
    }catch(err){ toast(err.message); }
  }
});

// 流水账本快捷日期按钮与筛选联动
document.getElementById('ledger-date-from').value = todayISO();
document.getElementById('ledger-date-to').value = todayISO();
document.querySelectorAll('.l-date-preset').forEach(btn => btn.addEventListener('click', () => {
  const r = btn.dataset.range;
  const f = document.getElementById('ledger-date-from');
  const t = document.getElementById('ledger-date-to');
  if (r === 'today'){ f.value = todayISO(); t.value = todayISO(); }
  else if (r === 'yesterday'){ const y = shiftDateISO(-1); f.value = y; t.value = y; }
  else if (r === '7d'){ f.value = shiftDateISO(-6); t.value = todayISO(); }
  else if (r === 'month'){ f.value = todayISO().slice(0, 8) + '01'; t.value = todayISO(); }
  else { f.value = ''; t.value = ''; }
  loadLedger();
}));
document.getElementById('ledger-reset-filter-btn').addEventListener('click', () => {
  document.getElementById('ledger-date-from').value = todayISO();
  document.getElementById('ledger-date-to').value = todayISO();
  document.getElementById('ledger-kind').value = '';
  document.getElementById('ledger-region').value = '';
  document.getElementById('ledger-variety').value = '';
  document.getElementById('ledger-grade').value = '';
  document.getElementById('ledger-q').value = '';
  loadLedger();
});

dateEl.addEventListener('change', () => {
  document.getElementById('ledger-date-from').value = dateEl.value;
  document.getElementById('ledger-date-to').value = dateEl.value;
  loadCurrentView();
});
document.getElementById('ledger-date-from').addEventListener('change', loadLedger);
document.getElementById('ledger-date-to').addEventListener('change', loadLedger);
document.getElementById('ledger-kind').addEventListener('change', loadLedger);
document.getElementById('ledger-region').addEventListener('change', loadLedger);
document.getElementById('ledger-variety').addEventListener('change', loadLedger);
document.getElementById('ledger-grade').addEventListener('change', loadLedger);
document.getElementById('ledger-q').addEventListener('input', () => { clearTimeout(loadLedger._t); loadLedger._t = setTimeout(loadLedger, 220); });
document.getElementById('refresh-btn').addEventListener('click', () => { loadCurrentView(); toast('已刷新最新数据'); });
document.getElementById('logout-btn').addEventListener('click', async () => {
  await fetch('/api/logout', {method:'POST'}).catch(()=>{});
  location.replace('/');
});

(async () => {
  await loadCatalog();
  syncManualKind();
  syncManualUnit();
  await loadOverview();
})();
</script>
</body>
</html>
"""

_MIRROR_CLEAN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>松果掌柜 · 实时屏幕镜像</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;}
  body{background:#141210;color:#F5F2EC;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;min-height:100svh;display:grid;place-items:center;padding:16px;}
  body.clean{background:#000;padding:0;}
  .frame{width:min(640px,100%);aspect-ratio:4/3;border-radius:16px;overflow:hidden;background:#F5F2EC;}
  body.clean .frame{border-radius:0;}
  img{display:block;width:100%;height:100%;object-fit:contain;}
</style>
</head>
<body>
  <div class="frame"><img src="/mirror/stream.mjpg" alt="松果掌柜实时画面"></div>
  <script>if(new URLSearchParams(location.search).get('clean')==='1')document.body.classList.add('clean');</script>
</body>
</html>
"""


def make_web_console_server(
    db_path: Path,
    *,
    auth: WebAuthManager,
    mirror_buf=None,
    host: str = "0.0.0.0",
    port: int = DEFAULT_WEB_PORT,
    catalog_path: Optional[Path] = None,
    get_voice_state: Optional[Callable[[], str]] = None,
    get_device_status: Optional[Callable[[], dict]] = None,
    on_data_change: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None,
) -> ThreadingHTTPServer:
    """构建设备受控的响应式网页工作台服务器。"""

    from src import store_data
    demo = store_data.is_demo(db_path)

    page_html = _APP_HTML
    if not demo:
        start = page_html.index('<div class="card" id="demo-reset-card"')
        end = page_html.index("</section>", start)
        page_html = page_html[:start] + page_html[end:]

    class _WebHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    class WebHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _session_id(self) -> Optional[str]:
            raw = self.headers.get("Cookie", "")
            if not raw:
                return None
            jar = cookies.SimpleCookie()
            try:
                jar.load(raw)
            except cookies.CookieError:
                return None
            m = jar.get(WebAuthManager.COOKIE_NAME)
            return m.value if m else None

        def _is_authed(self, *, touch: bool = True) -> bool:
            return auth.is_valid_session(self._session_id(), touch=touch)

        def _clear_cookie_header(self) -> dict[str, str]:
            return {
                "Set-Cookie": f"{WebAuthManager.COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
            }

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, data: dict, extra_headers: Optional[dict[str, str]] = None) -> None:
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers)

        def _read_json(self) -> dict:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 262_144:
                raise ValueError("请求体过大")
            if size == 0:
                return {}
            obj = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("请求体须为 JSON 对象")
            return obj

        def _set_cookie_header(self, sid: str) -> dict[str, str]:
            return {
                "Set-Cookie": f"{WebAuthManager.COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Strict"
            }

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            # 1. 手机扫码免输口令自动登录：GET /?token=<qr_token> -> Set-Cookie + 302 /
            if path in ("/", "/login") and "token" in qs:
                tok = qs["token"][0]
                sid = auth.login_with_token(tok)
                if sid:
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header(
                        "Set-Cookie",
                        f"{WebAuthManager.COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Strict",
                    )
                    self.end_headers()
                    return
                self._send_bytes(401, _LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return

            # 2. 主页（未登录展示 6 位口令登录页，已登录展示工作台）
            if path == "/":
                if self._is_authed():
                    self._send_bytes(200, page_html.encode("utf-8"), "text/html; charset=utf-8")
                else:
                    extra = self._clear_cookie_header() if self._session_id() else None
                    self._send_bytes(200, _LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8", extra)
                return

            if path == "/api/auth":
                self._send_json(200, {"authenticated": self._is_authed(touch=False)})
                return

            # 以下全部需要鉴权（/mirror/frame.jpg 不续期闲置计时，防止自动轮询永不过期）
            need_touch = path not in ("/mirror/frame.jpg", "/mirror/stream.mjpg")
            if not self._is_authed(touch=need_touch):
                had_cookie = bool(self._session_id())
                if path.startswith("/api/"):
                    msg = (
                        "登录已超过 30 分钟未使用或口令已失效，请重新获取新口令登录"
                        if had_cookie
                        else "请先扫码或输入松果 CAM 屏幕 6 位口令登录"
                    )
                    self._send_json(401, {"ok": False, "expired": had_cookie, "error": msg}, self._clear_cookie_header() if had_cookie else None)
                else:
                    self.send_response(302)
                    self.send_header("Location", "/?expired=1" if had_cookie else "/")
                    if had_cookie:
                        self.send_header("Set-Cookie", self._clear_cookie_header()["Set-Cookie"])
                    self.end_headers()
                return

            if path == "/api/overview":
                day = (qs.get("date") or [None])[0] or None
                vs = get_voice_state() if get_voice_state else "off"
                ds = get_device_status() if get_device_status else None
                self._send_json(
                    200,
                    query_overview(db_path, biz_date=day, voice_state=vs, catalog_path=catalog_path, device_status=ds),
                )
                return

            if path == "/api/ledger":
                day = (qs.get("date") or [None])[0] or None
                d_from = (qs.get("date_from") or [None])[0] or None
                d_to = (qs.get("date_to") or [None])[0] or None
                kind = (qs.get("kind") or [None])[0] or None
                variety = (qs.get("variety") or [None])[0] or None
                grade = (qs.get("grade") or [None])[0] or None
                region = (qs.get("region") or [None])[0] or None
                q = (qs.get("q") or [None])[0] or None
                totals = {}
                page_arg = qs.get("page", ["1"])[0]
                page = max(1, int(page_arg)) if page_arg.isascii() and page_arg.isdigit() and len(page_arg) <= 8 else 1
                rows = query_ledger_rows(
                    db_path,
                    offset=(page - 1) * 300,
                    totals=totals,
                    biz_date=day,
                    date_from=d_from,
                    date_to=d_to,
                    kind=kind,
                    variety=variety,
                    grade=grade,
                    region=region,
                    q=q,
                )
                v_list, r_list = query_ledger_filter_options(db_path)
                self._send_json(200, {"ok": True, "rows": rows, "page": page, "totals": totals, "varieties": v_list, "regions": r_list})
                return

            if path == "/api/export.csv":
                day = (qs.get("date") or [None])[0] or None
                d_from = (qs.get("date_from") or [None])[0] or None
                d_to = (qs.get("date_to") or [None])[0] or None
                kind = (qs.get("kind") or [None])[0] or None
                variety = (qs.get("variety") or [None])[0] or None
                grade = (qs.get("grade") or [None])[0] or None
                region = (qs.get("region") or [None])[0] or None
                q = (qs.get("q") or [None])[0] or None
                batches = _ledger_batches(
                    db_path,
                    biz_date=day,
                    date_from=d_from,
                    date_to=d_to,
                    kind=kind,
                    variety=variety,
                    grade=grade,
                    region=region,
                    q=q,
                    limit=None,
                )
                tag = "".join(ch for ch in (day or f"{d_from or ''}_{d_to or ''}") if ch in "0123456789-_")
                with closing(batches):
                    first = next(batches, [])
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.send_header("Content-Disposition", f'attachment; filename="pineakeeper_{tag}.csv"')
                    self.end_headers()
                    self.close_connection = True
                    self.wfile.write(build_ledger_csv(first))
                    for batch in batches:
                        self.wfile.write(build_ledger_csv(batch, header=False))
                return

            if path == "/api/drafts":
                pending = chestnut_ops.list_pending_drafts(db_path)
                self._send_json(200, {"ok": True, "pending": pending})
                return

            if path == "/api/catalog":
                cat = chestnut_ops.load_catalog(catalog_path)
                self._send_json(200, {"ok": True, "catalog": cat})
                return

            if path == "/api/logs":
                day = (qs.get("date") or [None])[0] or None
                self._send_json(200, {"ok": True, **query_readonly_logs(db_path, biz_date=day)})
                return

            if path == "/api/feishu":
                self._send_json(200, {"ok": True, "feishu": feishu_notify.public_config_status(db_path)})
                return

            if path == "/api/wake":
                self._send_json(200, {"ok": True, "wake": wake_word.load_config(db_path)})
                return

            if path == "/api/weather":
                day = (qs.get("date") or [None])[0] or None
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "weather": weather_store.get_latest_weather(db_path, biz_date=day),
                        "presets": weather_store.PRESET_LOCATIONS,
                    },
                )
                return

            if path == "/api/staff":
                q_s = (qs.get("q") or [None])[0] or None
                dev = get_device_status() if get_device_status else {}
                enrolled_set = {str(x) for x in (dev.get("enrolled_staff_ids") or [])}
                enrolled_set |= face_id.read_enrolled_ids_from_file(face_id.faces_path_for_db(db_path))
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "staff": staff_store.list_staff(db_path, q=q_s),
                        "next_id": staff_store.next_staff_id(db_path),
                        "enrolled_face_ids": sorted(enrolled_set),
                    },
                )
                return

            if path.startswith("/api/evidence/"):
                fname = path[len("/api/evidence/"):]
                ev = feishu_notify.safe_evidence_path(db_path, fname)
                if ev is None:
                    self._send_json(404, {"ok": False, "error": "取证抓拍不存在"})
                    return
                self._send_bytes(200, ev.read_bytes(), "image/jpeg")
                return

            if path == "/mirror":
                self._send_bytes(200, _MIRROR_CLEAN_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/mirror/frame.jpg":
                if mirror_buf is None:
                    self._send_json(503, {"ok": False, "error": "画面镜像暂不可用"})
                    return
                _, jpg = mirror_buf.get_jpeg()
                if not jpg:
                    self._send_json(503, {"ok": False, "error": "尚无渲染画面"})
                    return
                self._send_bytes(200, jpg, "image/jpeg")
                return

            if path == "/mirror/stream.mjpg":
                if mirror_buf is None:
                    self._send_json(503, {"ok": False, "error": "画面镜像暂不可用"})
                    return
                stream_sid = self._session_id()
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                last_seq = -1
                last_sent_at = 0.0
                try:
                    self.wfile.write(b"--frame\r\n")
                    while stop_event is None or not stop_event.is_set():
                        if not auth.is_valid_session(stream_sid, touch=False):
                            break
                        seq, data = mirror_buf.get_jpeg()
                        now_t = time.monotonic()
                        # 首帧与画面变更立即推，静止画面降低保活重传频率（2s）以节省 Wi-Fi 带宽与 CPU
                        if data and (seq != last_seq or now_t - last_sent_at >= 2.0):
                            header = (
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                            )
                            self.wfile.write(header)
                            self.wfile.write(data)
                            self.wfile.write(b"\r\n--frame\r\n")
                            self.wfile.flush()
                            last_seq = seq
                            last_sent_at = now_t
                        time.sleep(0.08)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            self._send_json(404, {"ok": False, "error": "接口不存在"})

        def do_POST(self):
            path = urlparse(self.path).path

            if path == "/api/login":
                try:
                    body = self._read_json()
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                ok, res = auth.login_with_pin(body.get("pin", ""))
                if ok:
                    self._send_json(200, {"ok": True}, self._set_cookie_header(res))
                else:
                    self._send_json(401, {"ok": False, "error": res})
                return

            if path == "/api/logout":
                auth.logout(self._session_id())
                self._send_json(
                    200,
                    {"ok": True},
                    {"Set-Cookie": f"{WebAuthManager.COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"},
                )
                return

            if not self._is_authed():
                had_cookie = bool(self._session_id())
                self._send_json(
                    401,
                    {
                        "ok": False,
                        "expired": had_cookie,
                        "error": "登录已超过 30 分钟未使用或口令已失效，请重新获取新口令登录",
                    },
                    self._clear_cookie_header() if had_cookie else None,
                )
                return

            try:
                body = self._read_json()
                cat = chestnut_ops.load_catalog(catalog_path)

                if path == "/api/drafts":
                    kind = body.get("kind", "sale")
                    draft = chestnut_ops.create_draft(
                        db_path,
                        kind=kind,
                        lines=body.get("lines") or [],
                        source="touch",
                        customer=body.get("customer"),
                        region=body.get("region"),
                        doc_no=body.get("doc_no"),
                        catalog=cat,
                    )
                    if body.get("auto_confirm"):
                        res = chestnut_ops.confirm_draft(
                            db_path, draft["draft_id"], version=draft["version"], confirmed_by="web"
                        )
                        _invalidate_ledger_options_cache(db_path)
                        if res.get("shortages") and not res.get("idempotent"):
                            feishu_notify.push_shortage_alert_async(
                                db_path, res["shortages"], draft_summary=res["draft"].get("summary", "")
                            )
                        if on_data_change:
                            on_data_change("web_confirm")
                        self._send_json(200, res)
                        return
                    if on_data_change:
                        on_data_change("web_draft")
                    self._send_json(200, {"ok": True, "draft": draft})
                    return

                if path == "/api/ledger":
                    res = chestnut_ops.add_ledger_entry(
                        db_path,
                        kind=body.get("kind", "sale"),
                        biz_date=body.get("biz_date") or body.get("date") or None,
                        variety=body.get("variety") or body.get("variety_name") or "",
                        grade=body.get("grade"),
                        bag_color=body.get("bag_color"),
                        qty=body.get("qty"),
                        unit=body.get("unit") or "斤",
                        bag_weight_jin=body.get("bag_weight_jin"),
                        unit_price=body.get("unit_price"),
                        price_basis=body.get("price_basis"),
                        amount=body.get("amount"),
                        customer=body.get("customer"),
                        region=body.get("region"),
                        weather_summary=body.get("weather_summary") if body.get("weather_summary") else None,
                        confirmed_by="web",
                        catalog=cat,
                    )
                    _invalidate_ledger_options_cache(db_path)
                    if res.get("shortages"):
                        feishu_notify.push_shortage_alert_async(
                            db_path, res["shortages"], draft_summary=f"网页新增流水：{res['entry'].get('variety_name', '')}"
                        )
                    if on_data_change:
                        on_data_change("ledger_updated")
                    self._send_json(200, res)
                    return

                if path.startswith("/api/ledger/") and path.endswith("/update"):
                    mid = int(path.split("/")[3])
                    res = chestnut_ops.update_ledger_entry(
                        db_path,
                        mid,
                        kind=body["kind"] if "kind" in body else None,
                        biz_date=body["biz_date"] if "biz_date" in body else None,
                        variety=body["variety"] if "variety" in body else None,
                        grade=body["grade"] if "grade" in body else None,
                        bag_color=body["bag_color"] if "bag_color" in body else None,
                        qty=body["qty"] if "qty" in body else None,
                        unit=body["unit"] if "unit" in body else None,
                        bag_weight_jin=body["bag_weight_jin"] if "bag_weight_jin" in body else None,
                        unit_price=body["unit_price"] if "unit_price" in body else None,
                        price_basis=body.get("price_basis"),
                        amount=body["amount"] if "amount" in body else None,
                        customer=body["customer"] if "customer" in body else None,
                        region=body["region"] if "region" in body else None,
                        weather_summary=body["weather_summary"] if "weather_summary" in body else None,
                        catalog=cat,
                    )
                    _invalidate_ledger_options_cache(db_path)
                    if on_data_change:
                        on_data_change("ledger_updated")
                    self._send_json(200, res)
                    return

                if path.startswith("/api/ledger/") and path.endswith("/delete"):
                    mid = int(path.split("/")[3])
                    res = chestnut_ops.delete_ledger_entry(db_path, mid)
                    _invalidate_ledger_options_cache(db_path)
                    if on_data_change:
                        on_data_change("ledger_updated")
                    self._send_json(200, res)
                    return

                if path.startswith("/api/drafts/") and path.endswith("/edit-line"):
                    if type(body.get("version")) is not int:
                        raise ValueError("请提供待核草稿的版本号")
                    fields = ("line_no", "region", "customer", "variety", "grade", "qty", "unit",
                              "bag_weight_jin", "unit_price", "amount", "price_basis")
                    updated = chestnut_ops.edit_draft_line(
                        db_path, int(path.split("/")[3]), expected_version=body["version"],
                        catalog=cat, **{k: body[k] for k in fields if k in body}
                    )
                    if on_data_change:
                        on_data_change("web_update")
                    self._send_json(200, {"ok": True, "draft": updated})
                    return

                if path.startswith("/api/drafts/") and path.endswith("/update"):
                    did = int(path.split("/")[3])
                    draft = chestnut_ops.update_draft(
                        db_path,
                        did,
                        expected_version=body.get("version"),
                        lines=body.get("lines") or [],
                        customer=body.get("customer"),
                        region=body.get("region"),
                        doc_no=body.get("doc_no"),
                        catalog=cat,
                    )
                    if on_data_change:
                        on_data_change("web_update")
                    self._send_json(200, {"ok": True, "draft": draft})
                    return

                if path.startswith("/api/drafts/") and path.endswith("/remove-duplicates"):
                    did = int(path.split("/")[3])
                    if type(body.get("version")) is not int:
                        raise ValueError("请提供待核草稿的版本号")
                    updated = chestnut_ops.edit_draft_line(
                        db_path, did, action="remove_duplicates", expected_version=body["version"], catalog=cat
                    )
                    if on_data_change:
                        on_data_change("web_update")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "draft": updated,
                            "removed_dup_count": updated.get("removed_dup_count", 0),
                        },
                    )
                    return

                if path.startswith("/api/drafts/") and path.endswith("/confirm"):
                    did = int(path.split("/")[3])
                    allow_dup = body.get("allow_duplicates")
                    res = chestnut_ops.confirm_draft(
                        db_path,
                        did,
                        version=body.get("version"),
                        confirmed_by="web",
                        allow_duplicates=allow_dup is True,
                    )
                    _invalidate_ledger_options_cache(db_path)
                    if res.get("shortages") and not res.get("idempotent"):
                        feishu_notify.push_shortage_alert_async(
                            db_path, res["shortages"], draft_summary=res["draft"].get("summary", "")
                        )
                    if on_data_change:
                        on_data_change("web_confirm")
                    self._send_json(200, res)
                    return

                if path.startswith("/api/drafts/") and path.endswith("/cancel"):
                    did = int(path.split("/")[3])
                    res = chestnut_ops.cancel_draft(db_path, did)
                    if on_data_change:
                        on_data_change("web_cancel")
                    self._send_json(200, res)
                    return

                if path == "/api/catalog":
                    saved = chestnut_ops.save_catalog(body.get("catalog"), path=catalog_path)
                    if on_data_change:
                        on_data_change("catalog_updated")
                    self._send_json(200, {"ok": True, "catalog": saved})
                    return

                if path == "/api/staff":
                    created = staff_store.add_staff(
                        db_path,
                        name=body.get("name", ""),
                        staff_id=body.get("id") or body.get("staff_id"),
                        role=body.get("role"),
                        phone=body.get("phone"),
                        note=body.get("note"),
                    )
                    if on_data_change:
                        on_data_change("staff_updated")
                    self._send_json(200, {"ok": True, "staff": created})
                    return

                if path.startswith("/api/staff/") and path.endswith("/update"):
                    sid = unquote(path.split("/")[3])
                    updated = staff_store.update_staff(
                        db_path,
                        sid,
                        name=body["name"] if "name" in body else None,
                        role=body["role"] if "role" in body else None,
                        phone=body["phone"] if "phone" in body else None,
                        note=body["note"] if "note" in body else None,
                    )
                    if on_data_change:
                        on_data_change("staff_updated")
                    self._send_json(200, {"ok": True, "staff": updated})
                    return

                if path.startswith("/api/staff/") and path.endswith("/delete"):
                    sid = unquote(path.split("/")[3])
                    deleted = staff_store.delete_staff(db_path, sid)
                    if on_data_change:
                        on_data_change(f"staff_deleted:{deleted['id']}")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "deleted": deleted,
                            "message": f"已删除员工 {deleted['id']} {deleted['name']}（已同步设备）",
                        },
                    )
                    return

                if path == "/api/wake":
                    raw_cfg = wake_word.DEFAULT_CONFIG if body.get("reset") else body
                    saved_wk = wake_word.save_config(db_path, raw_cfg)
                    if on_data_change:
                        on_data_change("wake_config_updated")
                    self._send_json(200, {"ok": True, "wake": saved_wk})
                    return

                if path == "/api/wake/pinyin":
                    phrase = str(body.get("phrase") or "").strip()
                    py = wake_word.chinese_to_pinyin(phrase)
                    gate = wake_word._default_gate_for_phrase(phrase, len(py.split()))
                    self._send_json(200, {"ok": True, "phrase": phrase, "pinyin": py, "default_gate": gate})
                    return

                if path == "/api/weather/location":
                    loc = str(body.get("location") or "").strip()
                    prof = weather_store.save_store_location(
                        db_path,
                        loc,
                        store_name=body.get("store_name"),
                    )
                    wx_err = ""
                    if body.get("fetch_weather", True):
                        try:
                            weather_store.refresh_store_weather(db_path)
                        except Exception as exc:
                            wx_err = str(exc)
                    if on_data_change:
                        on_data_change("weather_updated")
                    latest = weather_store.get_latest_weather(db_path)
                    msg = f"门店位置已设为「{prof['display_name']}」"
                    if latest.get("has_weather"):
                        msg += f"，当前 {latest['summary']}"
                    elif wx_err:
                        msg += "（位置已存，天气稍后自动重试）"
                    self._send_json(200, {"ok": True, "profile": prof, "weather": latest, "message": msg})
                    return

                if path == "/api/weather/refresh":
                    prof = weather_store.load_store_profile(db_path)
                    if not prof.get("location"):
                        self._send_json(400, {"ok": False, "need_location": True, "error": "尚未设置门店位置，请先设置所在城市"})
                        return
                    wx = weather_store.refresh_store_weather(db_path)
                    if on_data_change:
                        on_data_change("weather_updated")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "weather": weather_store.get_latest_weather(db_path),
                            "message": f"{wx['location']}天气已更新：{wx['summary']}",
                        },
                    )
                    return

                if path == "/api/feishu/config":
                    feishu_notify.save_config(
                        db_path,
                        webhook_url=body.get("webhook_url"),
                        secret=body.get("secret"),
                        app_id=body.get("app_id"),
                        app_secret=body.get("app_secret"),
                        enabled=body.get("enabled"),
                        notify_alert=body.get("notify_alert"),
                        notify_shortage=body.get("notify_shortage"),
                        clear=bool(body.get("clear", False)),
                    )
                    self._send_json(200, {"ok": True, "feishu": feishu_notify.public_config_status(db_path)})
                    return

                if path == "/api/feishu/test":
                    res = feishu_notify.send_test_card(db_path)
                    self._send_json(200, res)
                    return

                if path == "/api/feishu/daily-report":
                    res = feishu_notify.push_daily_report(db_path, biz_date=body.get("date") or None)
                    self._send_json(200, res)
                    return

                if path == "/api/feishu/retry-alerts":
                    res = feishu_notify.retry_failed_alerts(db_path)
                    self._send_json(200, res)
                    return

                if path == "/api/demo/reset":
                    if not demo:
                        self._send_json(404, {"ok": False, "error": "正式库不提供演示重置"})
                        return
                    if str(body.get("confirm_text") or "").strip() != "清空演示数据":
                        self._send_json(400, {"ok": False, "error": "确认口令不匹配，拒绝清空"})
                        return
                    res = chestnut_ops.reset_demo_data(db_path)
                    _invalidate_ledger_options_cache(db_path)
                    if on_data_change:
                        on_data_change("demo_reset")
                    self._send_json(200, res)
                    return

                self._send_json(404, {"ok": False, "error": "未知接口"})
            except (chestnut_ops.StallOpError, ValueError, RuntimeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"操作失败：{exc}"})

    return _WebHTTPServer((host, int(port)), WebHandler)


class WebConsoleController:
    """由松果 CAM 设备端触屏直接控制的网页工作台启停控制器（默认关闭，开启即生成二维码+6位口令）。"""

    def __init__(
        self,
        db_path: Path,
        *,
        port: int = DEFAULT_WEB_PORT,
        mirror_buf=None,
        catalog_path: Optional[Path] = None,
        get_voice_state: Optional[Callable[[], str]] = None,
        get_device_status: Optional[Callable[[], dict]] = None,
        on_data_change: Optional[Callable[[str], None]] = None,
    ):
        self.db_path = Path(db_path)
        self.port = int(port)
        self.mirror_buf = mirror_buf
        self.catalog_path = catalog_path
        self.get_voice_state = get_voice_state
        self.get_device_status = get_device_status
        self.on_data_change = on_data_change
        self.auth = WebAuthManager()
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_ev = threading.Event()
        self.host_ip: str = detect_lan_ip()

    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None

    def start(self) -> dict:
        with self._lock:
            if self._server is not None:
                return self.status()
            if self.port < 0:
                raise RuntimeError("网页端口已禁用（--web-port 0）")
            self.host_ip = detect_lan_ip()
            self.auth.rotate()
            self._stop_ev = threading.Event()
            srv = make_web_console_server(
                self.db_path,
                auth=self.auth,
                mirror_buf=self.mirror_buf,
                host="0.0.0.0",
                port=self.port,
                catalog_path=self.catalog_path,
                get_voice_state=self.get_voice_state,
                get_device_status=self.get_device_status,
                on_data_change=self.on_data_change,
                stop_event=self._stop_ev,
            )
            self.port = int(srv.server_address[1])
            t = threading.Thread(target=srv.serve_forever, name="pineakeeper-web", daemon=True)
            t.start()
            self._server = srv
            self._thread = t
            return self.status()

    def stop(self) -> dict:
        with self._lock:
            self._stop_ev.set()
            srv = self._server
            t = self._thread
            self._server = None
            self._thread = None
            self.auth.clear_sessions()
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        if t is not None:
            t.join(timeout=1.5)
        return self.status()

    def toggle(self) -> dict:
        if self.is_running():
            return self.stop()
        return self.start()

    def rotate_credentials(self) -> dict:
        self.auth.rotate()
        return self.status()

    def status(self) -> dict:
        running = self._server is not None
        base_url = f"http://{self.host_ip}:{self.port}"
        ps = self.auth.pin_status() if running else {
            "pin_state": "off",
            "pin_used": False,
            "pin_remaining_sec": 0,
            "pin_ttl_sec": int(self.auth.PIN_TTL_SECONDS),
        }
        return {
            "running": running,
            "host_ip": self.host_ip,
            "port": self.port,
            "url": base_url,
            "qr_url": f"{base_url}/?token={self.auth.qr_token}" if running and self.auth.qr_active() else "",
            "pin": self.auth.pin if running else "",
            "active_sessions": self.auth.active_sessions(),
            "session_idle_timeout_sec": int(self.auth.session_idle_timeout),
            **ps,
        }
