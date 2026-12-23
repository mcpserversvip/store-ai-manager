#!/usr/bin/env python3
"""X06：本地触屏替代复核命令（独占显示的本地单页，离线界面与触摸交互状态机）。

契约（X06 卡 + J01 确认约束）：
- 独立独占显示单页，不假定原生 UI 可任意嵌页；屏幕由原厂占用时绝不抢占（返回 yielded）。
- 复用 J01（scripts/review_order.py）业务层读取、确认与取消，绝不向模型暴露写接口。
- 页面展示：授权状态、单号、版本、SKU/数量/单位/渠道/交付方式/风险提示，以及确认/重拍/取消三按钮。
- 失去前台（focus lost / 窗口切换）立即停用确认按钮并给出本机 CLI 复核回退命令。
- 防护：连点防抖与幂等防二次写入、严格触点矩形边界判定、过期卡片/超时/旧版拒绝写入、
  确认后必重读数据库刷新、未确认超时不变正式记录。
- 仅报告离线界面；真实触屏点按验证留待 X07。
"""
from __future__ import annotations

import html
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts import review_order


class ScreenOccupiedError(RuntimeError):
    """屏幕正由原厂应用占用，拒绝抢占显示。"""


@dataclass(frozen=True)
class Rect:
    """触控热区矩形（左闭右开：[x, x+w) x [y, y+h)）。"""
    x: int
    y: int
    w: int
    h: int

    def contains(self, px: int, py: int) -> bool:
        if type(px) is bool or type(py) is bool:
            return False
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


# 固定 552x368 独占单页触控布局（适配 MaixCAM2 常见横屏比例，离线坐标确定可测）
SCREEN_WIDTH = 552
SCREEN_HEIGHT = 368
BUTTONS = {
    "confirm": Rect(24, 286, 156, 58),
    "recapture": Rect(198, 286, 156, 58),
    "cancel": Rect(372, 286, 156, 58),
}


def _open_explicit_db(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"持久实验库不存在，拒绝回落默认库：{path}")
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class ReviewView:
    """本地独占单页订单复核界面（离线可测状态机 + SVG 渲染器）。"""

    def __init__(
        self,
        db_path: Path,
        order_ref: str,
        *,
        operator: str,
        auth_active: bool = True,
        native_screen_occupied: Optional[Callable[[], bool]] = None,
        on_recapture: Optional[Callable[[str], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        debounce_sec: float = 0.6,
        card_timeout_sec: float = 60.0,
    ):
        if not operator or not isinstance(operator, str) or not operator.strip():
            raise ValueError("必须提供可信本机操作员标识")
        self.db_path = Path(db_path)
        self.order_ref = order_ref
        self.operator = operator.strip()
        self.auth_active = bool(auth_active)
        self._native_occupied = native_screen_occupied or (lambda: False)
        self._on_recapture = on_recapture
        self._clock = clock or time.monotonic
        self.debounce_sec = float(debounce_sec)
        self.card_timeout_sec = float(card_timeout_sec)

        self.has_focus = False
        self.screen_claimed = False
        self.card: Optional[dict] = None
        self.card_loaded_at: float = 0.0
        self.card_invalidated_reason: Optional[str] = None
        self._last_tap_at: Optional[float] = None
        self._last_tap_btn: Optional[str] = None
        self.banner: str = "未进入前台"
        self.events: list = []

    def fallback_cli_command(self) -> str:
        """失去前台或原厂占屏时回到本机 CLI 复核流程的明确命令。"""
        version = self.card["version"] if self.card else "<version>"
        return (
            f"python3 scripts/review_order.py --db {self.db_path} "
            f"confirm {self.order_ref} --version {version} --operator {self.operator}"
        )

    def _log(self, kind: str, **extra) -> dict:
        entry = {"t": round(self._clock(), 3), "event": kind, **extra}
        self.events.append(entry)
        return entry

    def _refresh_from_db(self) -> dict:
        conn = _open_explicit_db(self.db_path)
        try:
            self.card = review_order.show_order(conn, self.order_ref)["reservation"]
        finally:
            conn.close()
        self.card_loaded_at = self._clock()
        self.card_invalidated_reason = None
        return dict(self.card)

    def acquire_foreground(self) -> dict:
        """申请独占显示前景：若原厂应用正占屏则绝不抢占，返回 yielded。"""
        if self._native_occupied():
            self.has_focus = False
            self.screen_claimed = False
            self.banner = "原厂应用占屏中，已让出显示，请改用本机 CLI 复核"
            return self._log("acquire_yielded", reason="native_screen_occupied",
                             fallback_cli=self.fallback_cli_command())
        self.screen_claimed = True
        self.has_focus = True
        card = self._refresh_from_db()
        self.banner = f"待核对：{card['order_ref']} v{card['version']}（{card['risk']}）"
        return self._log("acquire_foreground", order_ref=card["order_ref"],
                         version=card["version"], state=card["state"])

    def on_focus_lost(self, reason: str = "window_switched") -> dict:
        """窗口切换/失去前台：立即停用确认并提示回退本机复核流程。"""
        self.has_focus = False
        self.screen_claimed = False
        self.card_invalidated_reason = f"focus_lost:{reason}"
        self.banner = "已失去前台，确认按钮已停用，请改用本机 CLI 复核"
        return self._log("focus_lost", reason=reason, fallback_cli=self.fallback_cli_command())

    def is_expired(self) -> bool:
        if self.card is None:
            return True
        if self.card_invalidated_reason is not None:
            return True
        return (self._clock() - self.card_loaded_at) >= self.card_timeout_sec

    def button_states(self) -> dict:
        """计算当前各按钮是否可用（失去前台、未授权、超时或非草稿时停用确认）。"""
        active_page = self.has_focus and self.screen_claimed and self.card is not None
        expired = self.is_expired()
        is_draft = bool(self.card and self.card["state"] == "draft")
        can_cancel = bool(self.card and self.card["state"] in ("draft", "confirmed"))
        return {
            "confirm": bool(active_page and self.auth_active and not expired and is_draft),
            "recapture": bool(active_page and self.auth_active),
            "cancel": bool(active_page and self.auth_active and not expired and can_cancel),
        }

    def hit_test(self, x: int, y: int) -> Optional[str]:
        """根据触点坐标判定命中按钮；越界或空白返回 None。"""
        if not (0 <= x < SCREEN_WIDTH and 0 <= y < SCREEN_HEIGHT):
            return None
        for name, rect in BUTTONS.items():
            if rect.contains(x, y):
                return name
        return None

    def handle_touch(self, x: int, y: int) -> dict:
        """处理一次触摸点击：校验边界、前台、原厂占屏、授权、超时、连点防抖，再委托 J01。"""
        now = self._clock()
        if self._native_occupied():
            self.on_focus_lost("native_reclaimed")
            return self._log("touch_rejected", x=x, y=y, reason="native_screen_occupied",
                             fallback_cli=self.fallback_cli_command())

        btn = self.hit_test(x, y)
        if btn is None:
            return self._log("touch_ignored", x=x, y=y, reason="outside_button")

        if not (self.has_focus and self.screen_claimed):
            return self._log("touch_rejected", button=btn, x=x, y=y, reason="no_foreground_focus",
                             fallback_cli=self.fallback_cli_command())

        if not self.auth_active:
            return self._log("touch_rejected", button=btn, x=x, y=y, reason="unauthorized")

        # 连点防抖：短时间内重复点同一按钮直接忽略，绝不二次写入
        if (self._last_tap_at is not None and self._last_tap_btn == btn
                and (now - self._last_tap_at) < self.debounce_sec):
            return self._log("touch_debounced", button=btn, x=x, y=y,
                             dt=round(now - self._last_tap_at, 3))

        if btn == "recapture":
            self._last_tap_at, self._last_tap_btn = now, btn
            self.card_invalidated_reason = "recapture_requested"
            self.banner = "已请求重拍，旧卡片作废，重拍后请重新核对"
            if self._on_recapture is not None:
                self._on_recapture(self.order_ref)
            return self._log("recapture", order_ref=self.order_ref,
                             old_version=self.card["version"] if self.card else None)

        # 确认/取消均要求卡片未超时且未失效
        if self.is_expired():
            reason = self.card_invalidated_reason or "card_timeout"
            self.banner = f"卡片已失效（{reason}），未写入，请刷新或使用本机 CLI"
            return self._log("touch_rejected", button=btn, x=x, y=y, reason=reason,
                             fallback_cli=self.fallback_cli_command())

        if not self.button_states()[btn]:
            return self._log("touch_rejected", button=btn, x=x, y=y, reason="button_disabled",
                             state=self.card["state"] if self.card else None)

        self._last_tap_at, self._last_tap_btn = now, btn

        conn = _open_explicit_db(self.db_path)
        try:
            if btn == "confirm":
                target_version = self.card["version"]
                try:
                    result = review_order.confirm_order(
                        conn, self.order_ref, version=target_version, operator=self.operator)
                except (review_order.OrderError, ValueError) as exc:
                    # 过期版本/状态冲突/可售不足：拒绝写入并从库刷新最新卡片
                    latest = review_order.show_order(conn, self.order_ref)["reservation"]
                    self.card = latest
                    self.card_loaded_at = now
                    self.banner = f"确认被拒：{exc}"
                    return self._log("confirm_rejected", reason=str(exc),
                                     attempted_version=target_version,
                                     refreshed_version=latest["version"],
                                     refreshed_state=latest["state"])
                # 确认成功后强制重读数据库刷新展示
                latest = review_order.show_order(conn, self.order_ref)["reservation"]
                self.card = latest
                self.card_loaded_at = now
                self.banner = f"已确认：{latest['order_ref']} v{latest['version']}（{latest['risk']}）"
                return self._log("confirmed", order_ref=latest["order_ref"],
                                 version=latest["version"], state=latest["state"],
                                 idempotent=bool(result.get("idempotent", False)))

            if btn == "cancel":
                try:
                    result = review_order.cancel_order(
                        conn, self.order_ref, operator=self.operator, returned_to_shelf=False)
                except (review_order.OrderError, ValueError) as exc:
                    self.banner = f"取消被拒：{exc}"
                    return self._log("cancel_rejected", reason=str(exc))
                latest = review_order.show_order(conn, self.order_ref)["reservation"]
                self.card = latest
                self.card_loaded_at = now
                self.banner = f"已取消：{latest['order_ref']}（{latest['risk']}）"
                return self._log("cancelled", order_ref=latest["order_ref"],
                                 state=latest["state"],
                                 idempotent=bool(result.get("idempotent", False)))
        finally:
            conn.close()
        return self._log("touch_ignored", button=btn, reason="unknown_action")

    def render_svg(self) -> str:
        """渲染当前独占单页的离线 SVG 截图（无外部 GUI 依赖，便于人工与复核检视）。"""
        states = self.button_states()
        auth_text = f"本地授权：有效（{self.operator}）" if self.auth_active else "本地授权：未授权"
        focus_text = "前台独占" if (self.has_focus and self.screen_claimed) else "非前台（已停用确认）"
        c = self.card or {}
        esc = html.escape

        def _btn(name: str, label: str, active_fill: str) -> str:
            r = BUTTONS[name]
            enabled = states[name]
            fill = active_fill if enabled else "#9ca3af"
            opacity = "1.0" if enabled else "0.55"
            cx, cy = r.x + r.w // 2, r.y + r.h // 2 + 6
            return (
                f'<rect x="{r.x}" y="{r.y}" width="{r.w}" height="{r.h}" rx="10" '
                f'fill="{fill}" fill-opacity="{opacity}" stroke="#1f2937" stroke-width="2"/>'
                f'<text x="{cx}" y="{cy}" text-anchor="middle" fill="#ffffff" '
                f'font-size="20" font-weight="bold">{esc(label)}</text>'
            )

        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{SCREEN_WIDTH}" height="{SCREEN_HEIGHT}" '
            f'viewBox="0 0 {SCREEN_WIDTH} {SCREEN_HEIGHT}">',
            f'<rect width="{SCREEN_WIDTH}" height="{SCREEN_HEIGHT}" fill="#0f172a"/>',
            f'<rect x="16" y="14" width="{SCREEN_WIDTH - 32}" height="44" rx="8" fill="#1e293b"/>',
            f'<text x="28" y="42" fill="#e2e8f0" font-size="16">{esc(auth_text)} ｜ {esc(focus_text)}</text>',
            f'<rect x="16" y="70" width="{SCREEN_WIDTH - 32}" height="156" rx="10" fill="#1e293b" stroke="#334155"/>',
            f'<text x="32" y="102" fill="#f8fafc" font-size="22" font-weight="bold">'
            f'单号：{esc(str(c.get("order_ref", self.order_ref)))}   版本：v{esc(str(c.get("version", "-")))}'
            f'   状态：{esc(str(c.get("state", "-")))}</text>',
            f'<text x="32" y="138" fill="#cbd5e1" font-size="18">'
            f'商品：{esc(str(c.get("sku", "-")))}   数量：{esc(str(c.get("qty", "-")))}'
            f'{esc(str(c.get("unit", "")))}   渠道：{esc(str(c.get("channel", "-")))}</text>',
            f'<text x="32" y="172" fill="#cbd5e1" font-size="16">'
            f'交付：{esc(str(c.get("delivery", "-")))}   已拣：{esc(str(c.get("picked_qty", 0)))}</text>',
            f'<text x="32" y="206" fill="#fbbf24" font-size="16">提示：{esc(str(c.get("risk", "")))}</text>',
            f'<rect x="16" y="236" width="{SCREEN_WIDTH - 32}" height="38" rx="6" fill="#172554"/>',
            f'<text x="28" y="261" fill="#93c5fd" font-size="14">{esc(self.banner)}</text>',
            _btn("confirm", "确认预留", "#16a34a"),
            _btn("recapture", "重拍核对", "#d97706"),
            _btn("cancel", "取消订单", "#dc2626"),
            '</svg>',
        ]
        return "\n".join(lines) + "\n"

    def save_screenshot(self, path: Path) -> Path:
        """保存当前界面离线 SVG 截图到指定私有路径。"""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.render_svg(), encoding="utf-8")
        return out
