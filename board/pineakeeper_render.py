#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）现代温暖极简 UI 渲染引擎（Pillow 抗锯齿圆角卡片 + 矢量图标 + 丝滑触控水波纹）。

设计语言：「栗金暖白 · 现代消费级智能硬件风（Warm Artisan Modern）」
- 柔和暖米白画布 (#F5F2EC) + 纯白圆角悬浮卡片 (radius=18) + 柔和底部微投影；
- 精致几何矢量图标（彻底告别缺字/emoji 方框）+ 多档预缓存抗锯齿中文字体；
- 真实色彩口袋胶囊标签（红/蓝/绿/黄/橙/紫/白/黑袋）与大/中/小标规格胶囊；
- 小屏友好声光触控反馈：按压瞬间色晕高亮＋微下沉＋两层半透明水波纹＋顶部灵动胶囊提示。
"""
from __future__ import annotations

from collections import OrderedDict
import math
import re
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

from board.pineakeeper_ui import Button, PineaKeeperState, SCREEN_H, SCREEN_W
from src import chestnut_ops

# ── 现代温暖极简色板 ───────────────────────────────────────────
BG = (245, 242, 236)            # #F5F2EC 暖米白画布
SURFACE = (255, 255, 255)       # #FFFFFF 纯净白卡片
SURFACE_ALT = (250, 248, 244)   # #FAF8F4 暖浅次表面
BORDER = (231, 226, 216)        # #E7E2D8 温润细边框
INK = (28, 25, 23)              # #1C1917 炭黑主文字
INK_MID = (68, 64, 60)          # #44403C 次主文字
INK_SUB = (120, 113, 108)       # #78716C 暖灰辅助文字
INK_FAINT = (168, 162, 158)     # #A8A29E 淡提示文字

CHESTNUT = (194, 109, 45)       # #C26D2D 松果栗金品牌色
CHESTNUT_SOFT = (254, 243, 232) # #FEF3E8
EMERALD = (22, 163, 74)         # #16A34A 翡翠确认/语音在线
EMERALD_DARK = (16, 128, 58)
EMERALD_SOFT = (236, 253, 245)  # #ECFDF5
SKY = (37, 99, 235)             # #2563EB 晴空蓝
SKY_DARK = (29, 78, 216)
SKY_SOFT = (239, 246, 255)      # #EFF6FF
AMBER = (217, 119, 6)           # #D97706 暖琥珀
AMBER_SOFT = (255, 251, 235)    # #FFFBEB
VIOLET = (109, 40, 217)         # #6D28D9 柔暮紫
VIOLET_SOFT = (245, 243, 255)   # #F5F3FF
ROSE = (220, 38, 38)            # #DC2626 柔警示红
ROSE_DARK = (185, 28, 28)
ROSE_SOFT = (254, 242, 242)     # #FEF2F2
SLATE = (100, 116, 139)         # #64748B 中性灰蓝
SLATE_SOFT = (241, 245, 249)    # #F1F5F9
DARK_GLASS = (32, 29, 26)       # 顶栏/取景胶囊深炭色（原生 RGB 快速渲染，避免全帧 RGBA 软合成开销）
SHADOW_OUTER = (233, 230, 224)  # 暖米白画布上的预混微投影外层
SHADOW_INNER = (237, 234, 228)  # 暖米白画布上的预混微投影内层
SUB_ON_SOLID = (236, 244, 248)  # 实心按钮上的柔和浅白副标题

# 口袋颜色真实视觉映射：(浅胶囊背景, 圆点/文字强调色)
BAG_COLOR_STYLES = {
    "红袋": ((254, 226, 226), (220, 38, 38)),
    "蓝袋": ((219, 234, 254), (37, 99, 235)),
    "绿袋": ((220, 252, 231), (22, 163, 74)),
    "黄袋": ((254, 243, 199), (202, 138, 4)),
    "橙袋": ((255, 237, 213), (234, 88, 12)),
    "紫袋": ((243, 232, 255), (147, 51, 234)),
    "白袋": ((243, 244, 246), (107, 114, 128)),
    "黑袋": ((229, 231, 235), (31, 41, 55)),
}

# 按钮主题映射：tile（纯白卡片+柔色图标）或 solid（精致实心胶囊主操作）
BUTTON_THEMES = {
    "go_attendance": ("tile", SKY, SKY_SOFT, "attendance"),
    "go_receipt": ("tile", EMERALD, EMERALD_SOFT, "receipt"),
    "go_stock": ("tile", CHESTNUT, CHESTNUT_SOFT, "stock"),
    "go_patrol": ("tile", VIOLET, VIOLET_SOFT, "patrol"),
    "att_punch_in": ("solid", EMERALD, EMERALD_SOFT, "check"),
    "att_punch_out": ("solid", SKY, SKY_SOFT, "check"),
    "att_next_staff": ("card", CHESTNUT, CHESTNUT_SOFT, "attendance"),
    "att_toggle_sim": ("card", AMBER, AMBER_SOFT, "clock"),
    "rcp_capture": ("solid", SKY, SKY_SOFT, "camera"),
    "rcp_confirm": ("solid", EMERALD, EMERALD_SOFT, "check"),
    "rcp_cancel": ("soft", ROSE, ROSE_SOFT, "close"),
    "rcp_next": ("card", CHESTNUT, CHESTNUT_SOFT, "swap"),
    "pat_once": ("solid", SKY, SKY_SOFT, "camera"),
    "pat_toggle_auto": ("solid", VIOLET, VIOLET_SOFT, "patrol"),
    "pat_toggle_sim": ("card", AMBER, AMBER_SOFT, "clock"),
    "pat_confirm_disarm": ("solid", EMERALD, EMERALD_SOFT, "check"),
    "pat_cancel_verify": ("card", SLATE, SLATE_SOFT, "close"),
    "go_catalog": ("card", VIOLET, VIOLET_SOFT, "catalog"),
    "stk_count": ("solid", SKY, SKY_SOFT, "camera"),
    "stk_restock_shortage": ("solid", EMERALD, EMERALD_SOFT, "check"),
    "stk_next": ("card", SLATE, SLATE_SOFT, "swap"),
    "stk_refresh": ("solid", CHESTNUT, CHESTNUT_SOFT, "refresh"),
    "cat_next": ("solid", SKY, SKY_SOFT, "swap"),
    "go_stock": ("tile", CHESTNUT, CHESTNUT_SOFT, "stock"),
    "web_toggle": ("solid", EMERALD, EMERALD_SOFT, "globe"),
    "web_rotate": ("card", AMBER, AMBER_SOFT, "refresh"),
    "web_refresh": ("card", SKY, SKY_SOFT, "swap"),
    "loc_next_page": ("card", SLATE, SLATE_SOFT, "swap"),
    "loc_refresh_now": ("solid", SKY, SKY_SOFT, "refresh"),
    "loc_open_web": ("card", AMBER, AMBER_SOFT, "globe"),
}

_FONT_CANDIDATES = (
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


_SENSITIVE_TEXT_RE = re.compile(r"(?:https?://|^\d{3}\s\d{3}$|^\d{6,}$)")


class _GlyphCache:
    """渲染器内部有界字宽与字形缓存（限条目数与总字节，避开口令、网址与长转写文本）。"""

    def __init__(
        self,
        *,
        max_length_entries: int = 512,
        max_bbox_entries: int = 256,
        max_mask_entries: int = 256,
        max_mask_bytes: int = 2 * 1024 * 1024,
        max_text_len: int = 32,
    ) -> None:
        self.max_length_entries = max(16, int(max_length_entries))
        self.max_bbox_entries = max(16, int(max_bbox_entries))
        self.max_mask_entries = max(16, int(max_mask_entries))
        self.max_mask_bytes = max(64 * 1024, int(max_mask_bytes))
        self.max_text_len = max(4, int(max_text_len))
        self._lengths: OrderedDict[tuple, float] = OrderedDict()
        self._bboxes: OrderedDict[tuple, tuple] = OrderedDict()
        self._masks: OrderedDict[tuple, tuple[Any, tuple[int, int], int]] = OrderedDict()
        self._mask_bytes: int = 0
        self.length_hits: int = 0
        self.length_misses: int = 0
        self.bbox_hits: int = 0
        self.bbox_misses: int = 0
        self.mask_hits: int = 0
        self.mask_misses: int = 0

    def should_cache(self, text: Any) -> bool:
        if not isinstance(text, str):
            return False
        if not text or len(text) > self.max_text_len:
            return False
        return _SENSITIVE_TEXT_RE.search(text) is None

    def get_length(self, key: tuple) -> Optional[float]:
        val = self._lengths.get(key)
        if val is None:
            self.length_misses += 1
            return None
        self.length_hits += 1
        self._lengths.move_to_end(key)
        return val

    def put_length(self, key: tuple, val: float) -> None:
        self._lengths[key] = val
        self._lengths.move_to_end(key)
        while len(self._lengths) > self.max_length_entries:
            self._lengths.popitem(last=False)

    def get_bbox(self, key: tuple) -> Optional[tuple]:
        val = self._bboxes.get(key)
        if val is None:
            self.bbox_misses += 1
            return None
        self.bbox_hits += 1
        self._bboxes.move_to_end(key)
        return val

    def put_bbox(self, key: tuple, val: tuple) -> None:
        self._bboxes[key] = val
        self._bboxes.move_to_end(key)
        while len(self._bboxes) > self.max_bbox_entries:
            self._bboxes.popitem(last=False)

    def get_mask(self, key: tuple) -> Optional[tuple[Any, tuple[int, int]]]:
        entry = self._masks.get(key)
        if entry is None:
            self.mask_misses += 1
            return None
        self.mask_hits += 1
        self._masks.move_to_end(key)
        return entry[0], entry[1]

    def put_mask(self, key: tuple, mask: Any, offset: tuple[int, int]) -> None:
        size = getattr(mask, "size", (0, 0))
        bpp = 4 if getattr(mask, "mode", "L") == "RGBA" else 1
        nbytes = max(1, int(size[0]) * int(size[1]) * bpp)
        if nbytes > self.max_mask_bytes // 4:
            return
        old = self._masks.pop(key, None)
        if old is not None:
            self._mask_bytes -= old[2]
        while self._masks and (
            len(self._masks) >= self.max_mask_entries
            or self._mask_bytes + nbytes > self.max_mask_bytes
        ):
            _, (_, _, evicted_bytes) = self._masks.popitem(last=False)
            self._mask_bytes -= evicted_bytes
        self._masks[key] = (mask, offset, nbytes)
        self._mask_bytes += nbytes

    def clear(self) -> None:
        self._lengths.clear()
        self._bboxes.clear()
        self._masks.clear()
        self._mask_bytes = 0

    def stats(self) -> dict[str, int]:
        return {
            "length_entries": len(self._lengths),
            "length_hits": self.length_hits,
            "length_misses": self.length_misses,
            "bbox_entries": len(self._bboxes),
            "bbox_hits": self.bbox_hits,
            "bbox_misses": self.bbox_misses,
            "mask_entries": len(self._masks),
            "mask_bytes": self._mask_bytes,
            "mask_hits": self.mask_hits,
            "mask_misses": self.mask_misses,
        }


class _CachedFont:
    """绑定到单个 FontKit 实例的字体代理，不修改 Pillow 全局类方法。"""

    __slots__ = ("_base", "_cache", "_font_key")

    def __init__(self, base, cache: _GlyphCache) -> None:
        self._base = base
        self._cache = cache
        self._font_key = (id(base), getattr(base, "size", 0))

    def __getattr__(self, name: str):
        return getattr(self._base, name)

    def getlength(
        self,
        text,
        mode: str = "",
        direction=None,
        features=None,
        language=None,
    ) -> float:
        if not self._cache.should_cache(text):
            return self._base.getlength(text, mode, direction, features, language)
        feat_key = tuple(features) if features is not None else None
        key = (self._font_key, text, mode, direction, feat_key, language)
        cached = self._cache.get_length(key)
        if cached is not None:
            return cached
        val = self._base.getlength(text, mode, direction, features, language)
        self._cache.put_length(key, val)
        return val

    def getbbox(
        self,
        text,
        mode: str = "",
        direction=None,
        features=None,
        language=None,
        stroke_width: float = 0,
        anchor=None,
    ):
        if not self._cache.should_cache(text):
            return self._base.getbbox(
                text, mode, direction, features, language, stroke_width, anchor
            )
        feat_key = tuple(features) if features is not None else None
        key = (self._font_key, text, mode, direction, feat_key, language, stroke_width, anchor)
        cached = self._cache.get_bbox(key)
        if cached is not None:
            return cached
        val = self._base.getbbox(
            text, mode, direction, features, language, stroke_width, anchor
        )
        self._cache.put_bbox(key, val)
        return val

    def getmask2(
        self,
        text,
        mode: str = "",
        direction=None,
        features=None,
        language=None,
        stroke_width: float = 0,
        anchor=None,
        ink: int = 0,
        start=None,
        *args,
        **kwargs,
    ):
        if (
            mode == "RGBA"
            or args
            or (kwargs and not set(kwargs.keys()).issubset({"stroke_filled"}))
            or not self._cache.should_cache(text)
        ):
            return self._base.getmask2(
                text, mode, direction, features, language, stroke_width, anchor, ink, start, *args, **kwargs
            )
        feat_key = tuple(features) if features is not None else None
        stroke_filled = bool(kwargs.get("stroke_filled", False))
        start_key = (0, 0) if start is None else tuple(start)
        key = (
            self._font_key,
            text,
            mode,
            direction,
            feat_key,
            language,
            stroke_width,
            stroke_filled,
            anchor,
            start_key,
        )
        cached = self._cache.get_mask(key)
        if cached is not None:
            return cached
        mask, offset = self._base.getmask2(
            text, mode, direction, features, language, stroke_width, anchor, ink, start, *args, **kwargs
        )
        self._cache.put_mask(key, mask, offset)
        return mask, offset


class FontKit:
    """启动时一次性加载并缓存全部字号，并内置有界短文字字形缓存。"""

    def __init__(self, font_path: Optional[str] = None, *, enable_glyph_cache: bool = True):
        chosen = None
        if font_path and Path(font_path).is_file():
            chosen = font_path
        else:
            for cand in _FONT_CANDIDATES:
                if Path(cand).is_file():
                    chosen = cand
                    break
        self.path = chosen
        self.glyph_cache = _GlyphCache()
        self._enable_glyph_cache = bool(enable_glyph_cache)
        self._raw_cache: dict[int, Any] = {}
        self._cache: dict[int, Any] = {}
        for sz in (12, 13, 14, 15, 16, 18, 20, 22, 26, 28):
            self._load_pair(sz)

    def _load(self, size: int):
        if self.path:
            try:
                return ImageFont.truetype(self.path, size)
            except OSError:
                pass
        return ImageFont.load_default()

    def _load_pair(self, size: int) -> None:
        raw = self._load(size)
        self._raw_cache[size] = raw
        if self._enable_glyph_cache and hasattr(raw, "getmask2") and hasattr(raw, "getlength"):
            self._cache[size] = _CachedFont(raw, self.glyph_cache)
        else:
            self._cache[size] = raw

    def get(self, size: int, *, cache: bool = True):
        if size not in self._raw_cache:
            self._load_pair(size)
        return self._cache[size] if cache else self._raw_cache[size]


def _truncate(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + ell, font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_w: int, *, max_lines: int = 8) -> list[str]:
    """按实际像素宽度将中英文文本优雅折行（含中文避头标点），末行超长时自动省略。"""
    s = " ".join(str(text or "").split()).strip()
    if not s:
        return []
    no_head = "，。！？；：、）》】」,.!?;:)"
    lines: list[str] = []
    cur = ""
    for ch in s:
        cand = cur + ch
        if draw.textlength(cand, font=font) <= max_w or not cur:
            cur = cand
        elif ch in no_head and draw.textlength(cand, font=font) <= max_w + 18:
            # 避头标点优先留在上一行末尾
            cur = cand
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and len(lines) == max_lines:
        lines[-1] = _truncate(draw, lines[-1] + cur, font, max_w)
    return lines


def compute_single_marquee_offset(
    text_w: float,
    viewport_w: float,
    elapsed: float,
    *,
    lead_pause: float = 0.7,
    speed_px_per_sec: float = 68.0,
    tail_pause: float = 1.5,
) -> tuple[float, bool]:
    """计算超长字幕单次平滑滚动的水平偏移量 (offset_px, is_scrolling)。

    流程：停留 lead_pause 秒看清开头 -> 匀速向左滚到完整露出句尾 -> 停留 tail_pause 秒 -> 回到开头静止。
    """
    overflow = float(text_w) - float(viewport_w)
    if overflow <= 2.0 or elapsed < 0.0:
        return 0.0, False
    total_dist = overflow + 14.0
    scroll_dur = total_dist / max(20.0, float(speed_px_per_sec))
    if elapsed < lead_pause:
        return 0.0, True
    t_move = elapsed - lead_pause
    if t_move < scroll_dur:
        return t_move * speed_px_per_sec, True
    if t_move < scroll_dur + tail_pause:
        return total_dist, True
    return 0.0, False


def _draw_shadow_card(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    radius: int = 18,
    fill=SURFACE,
    outline=BORDER,
    outline_w: int = 1,
    shadow: bool = True,
) -> None:
    x1, y1, x2, y2 = box
    if shadow:
        draw.rounded_rectangle((x1, y1 + 4, x2, y2 + 5), radius=radius, fill=SHADOW_OUTER)
        draw.rounded_rectangle((x1 + 1, y1 + 2, x2 - 1, y2 + 2), radius=radius, fill=SHADOW_INNER)
    draw.rounded_rectangle((x1, y1, x2, y2), radius=radius, fill=fill, outline=outline, width=outline_w)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    bg,
    fg,
    dot_color=None,
    pad_x: int = 9,
    h: int = 24,
) -> int:
    tw = int(draw.textlength(text, font=font))
    extra = 12 if dot_color is not None else 0
    w = tw + pad_x * 2 + extra
    draw.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=bg)
    tx = x + pad_x
    if dot_color is not None:
        cy = y + h // 2
        draw.ellipse((tx, cy - 4, tx + 8, cy + 4), fill=dot_color)
        tx += 12
    draw.text((tx, y + (h - font.size) // 2 - 1), text, font=font, fill=fg)
    return w


# ── 极简几何矢量图标（100% 抗锯齿，无任何乱码方框）───────────────
def _draw_icon(draw: ImageDraw.ImageDraw, kind: str, cx: int, cy: int, color, size: int = 22) -> None:
    s = size // 2
    lw = 2
    if kind == "pinecone":
        # 温润松果/栗子几何徽章
        draw.rounded_rectangle((cx - s, cy - s, cx + s, cy + s), radius=9, fill=CHESTNUT)
        draw.polygon(
            [(cx, cy - 8), (cx + 7, cy - 1), (cx + 5, cy + 7), (cx, cy + 9), (cx - 5, cy + 7), (cx - 7, cy - 1)],
            fill=(255, 248, 238),
        )
        draw.line((cx - 4, cy + 1, cx + 4, cy + 1), fill=CHESTNUT, width=2)
        draw.line((cx, cy - 5, cx, cy + 6), fill=CHESTNUT, width=2)
    elif kind == "attendance":
        # 人形剪影 + 对焦四角
        draw.ellipse((cx - 4, cy - 9, cx + 4, cy - 1), outline=color, width=lw)
        draw.arc((cx - 8, cy + 1, cx + 8, cy + 13), start=180, end=360, fill=color, width=lw)
        # 扫描角标
        draw.line((cx - s, cy - s + 4, cx - s, cy - s, cx - s + 4, cy - s), fill=color, width=lw)
        draw.line((cx + s - 4, cy - s, cx + s, cy - s, cx + s, cy - s + 4), fill=color, width=lw)
    elif kind == "receipt":
        # 圆角单据 + 账目横线
        draw.rounded_rectangle((cx - 8, cy - 10, cx + 8, cy + 10), radius=3, outline=color, width=lw)
        draw.line((cx - 4, cy - 4, cx + 4, cy - 4), fill=color, width=lw)
        draw.line((cx - 4, cy, cx + 4, cy), fill=color, width=lw)
        draw.line((cx - 4, cy + 4, cx + 1, cy + 4), fill=color, width=lw)
    elif kind == "stock":
        # 栗袋/货箱
        draw.rounded_rectangle((cx - 9, cy - 5, cx + 9, cy + 9), radius=4, outline=color, width=lw)
        draw.line((cx - 9, cy, cx + 9, cy), fill=color, width=lw)
        draw.line((cx - 5, cy - 9, cx + 5, cy - 9), fill=color, width=lw)
        draw.line((cx - 5, cy - 9, cx - 3, cy - 5), fill=color, width=lw)
        draw.line((cx + 5, cy - 9, cx + 3, cy - 5), fill=color, width=lw)
    elif kind == "patrol":
        # 柔和新月 + 星点
        draw.arc((cx - 8, cy - 8, cx + 8, cy + 8), start=35, end=275, fill=color, width=2)
        draw.arc((cx - 4, cy - 8, cx + 10, cy + 6), start=65, end=245, fill=color, width=2)
        draw.ellipse((cx + 4, cy - 8, cx + 8, cy - 4), fill=color)
    elif kind == "camera":
        draw.rounded_rectangle((cx - 10, cy - 6, cx + 10, cy + 8), radius=4, outline=color, width=lw)
        draw.ellipse((cx - 4, cy - 3, cx + 4, cy + 5), outline=color, width=lw)
        draw.line((cx - 4, cy - 9, cx + 4, cy - 9), fill=color, width=lw)
    elif kind == "check":
        draw.line((cx - 7, cy + 1, cx - 2, cy + 6, cx + 8, cy - 5), fill=color, width=3)
    elif kind == "close":
        draw.line((cx - 6, cy - 6, cx + 6, cy + 6), fill=color, width=2)
        draw.line((cx + 6, cy - 6, cx - 6, cy + 6), fill=color, width=2)
    elif kind == "catalog":
        for dy in (-5, 0, 5):
            draw.ellipse((cx - 8, cy + dy - 2, cx - 4, cy + dy + 2), fill=color)
            draw.line((cx - 1, cy + dy, cx + 8, cy + dy), fill=color, width=2)
    elif kind == "clock":
        draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), outline=color, width=lw)
        draw.line((cx, cy - 4, cx, cy, cx + 4, cy + 2), fill=color, width=lw)
    elif kind == "swap":
        draw.line((cx - 7, cy - 3, cx + 6, cy - 3), fill=color, width=2)
        draw.line((cx + 3, cy - 6, cx + 6, cy - 3, cx + 3, cy), fill=color, width=2)
        draw.line((cx + 7, cy + 4, cx - 6, cy + 4), fill=color, width=2)
        draw.line((cx - 3, cy + 1, cx - 6, cy + 4, cx - 3, cy + 7), fill=color, width=2)
    elif kind == "refresh":
        draw.arc((cx - 8, cy - 8, cx + 8, cy + 8), start=30, end=310, fill=color, width=2)
        draw.polygon([(cx + 5, cy - 8), (cx + 10, cy - 3), (cx + 3, cy - 2)], fill=color)
    elif kind == "chevron_right":
        draw.line((cx - 3, cy - 6, cx + 3, cy, cx - 3, cy + 6), fill=color, width=2)
    elif kind == "chevron_left":
        draw.line((cx + 3, cy - 6, cx - 3, cy, cx + 3, cy + 6), fill=color, width=2)
    elif kind == "globe":
        draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), outline=color, width=2)
        draw.line((cx - 8, cy, cx + 8, cy), fill=color, width=1)
        draw.ellipse((cx - 4, cy - 8, cx + 4, cy + 8), outline=color, width=1)
    elif kind == "light":
        # 现代暖光太阳/补光灯几何图标
        draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), outline=color, width=2)
        for ang in range(0, 360, 45):
            rad = math.radians(ang)
            x1 = cx + int(round(6.5 * math.cos(rad)))
            y1 = cy + int(round(6.5 * math.sin(rad)))
            x2 = cx + int(round(9.0 * math.cos(rad)))
            y2 = cy + int(round(9.0 * math.sin(rad)))
            draw.line((x1, y1, x2, y2), fill=color, width=2)
    elif kind == "face":
        # 现代人脸识别取景框图标
        draw.line((cx - 8, cy - 4, cx - 8, cy - 8, cx - 4, cy - 8), fill=color, width=2)
        draw.line((cx + 4, cy - 8, cx + 8, cy - 8, cx + 8, cy - 4), fill=color, width=2)
        draw.line((cx - 8, cy + 4, cx - 8, cy + 8, cx - 4, cy + 8), fill=color, width=2)
        draw.line((cx + 4, cy + 8, cx + 8, cy + 8, cx + 8, cy + 4), fill=color, width=2)
        draw.ellipse((cx - 4, cy - 4, cx - 2, cy - 2), fill=color)
        draw.ellipse((cx + 2, cy - 4, cx + 4, cy - 2), fill=color)
        draw.arc((cx - 4, cy - 1, cx + 4, cy + 5), start=20, end=160, fill=color, width=2)
    elif kind == "mic":
        # 现代极简麦克风矢量图标（用于 VoxCPM2 店长声纹克隆）
        draw.rounded_rectangle((cx - 4, cy - 9, cx + 4, cy + 1), radius=4, outline=color, width=2)
        draw.arc((cx - 7, cy - 4, cx + 7, cy + 5), start=0, end=180, fill=color, width=2)
        draw.line((cx, cy + 5, cx, cy + 9), fill=color, width=2)
        draw.line((cx - 4, cy + 9, cx + 4, cy + 9), fill=color, width=2)
    elif kind == "weather":
        # 太阳+云朵极简天气矢量图标
        draw.ellipse((cx - 7, cy - 7, cx + 1, cy + 1), fill=AMBER)
        draw.rounded_rectangle((cx - 4, cy - 1, cx + 9, cy + 7), radius=4, fill=color)
        draw.ellipse((cx - 2, cy - 5, cx + 6, cy + 3), fill=color)


def _draw_battery_pill(draw: ImageDraw.ImageDraw, x: int, y: int, battery: dict, font) -> int:
    """在顶栏绘制紧凑实时电池电量胶囊（含低电红标与充电状态）。"""
    if not battery or not battery.get("available") or battery.get("percent") is None:
        return 0
    pct = max(0, min(100, int(battery["percent"])))
    charging = bool(battery.get("charging"))
    low = bool(battery.get("low"))
    bg = ROSE_SOFT if low else (EMERALD_SOFT if charging else SURFACE_ALT)
    fg = ROSE if low else (EMERALD_DARK if charging else INK_MID)
    bar_col = ROSE if low else (EMERALD if (charging or pct > 35) else AMBER)

    txt = f"{pct}%"
    tw = int(draw.textlength(txt, font=font))
    h = 24
    icon_w = 17
    pad_x = 6
    w = pad_x + icon_w + 4 + tw + pad_x
    draw.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=bg)

    # 电池壳体 (14x10) + 右侧极头 (2x4)
    bx, by = x + pad_x, y + (h - 10) // 2
    draw.rounded_rectangle((bx, by, bx + 14, by + 10), radius=2, outline=fg, width=1)
    draw.rectangle((bx + 15, by + 3, bx + 16, by + 7), fill=fg)
    fill_w = max(1, int(round(10 * pct / 100.0)))
    if pct > 0:
        draw.rectangle((bx + 2, by + 2, bx + 2 + fill_w, by + 8), fill=bar_col)
    if charging:
        draw.line((bx + 8, by + 1, bx + 5, by + 5, bx + 9, by + 5, bx + 6, by + 9), fill=SURFACE, width=1)

    draw.text((bx + icon_w + 3, y + (h - font.size) // 2 - 1), txt, font=font, fill=fg)
    return w


def _draw_voice_waves(draw: ImageDraw.ImageDraw, x: int, y: int, *, active: bool, t: float, color) -> None:
    """绘制语音胶囊左侧动态声波条。"""
    heights = (
        [int(5 + 5 * abs(math.sin(t * 5.0 + i * 1.1))) for i in range(3)]
        if active
        else [4, 7, 4]
    )
    for i, h in enumerate(heights):
        bx = x + i * 5
        draw.rounded_rectangle((bx, y - h, bx + 3, y + h), radius=1, fill=color)


class ModernRenderer:
    """松果掌柜现代温暖极简渲染器（产出 640x480 RGB Pillow 图像，可直接喂给 MaixPy Display）。"""

    def __init__(self, font_path: Optional[str] = None):
        self.fonts = FontKit(font_path)
        self._catalog_cache: Optional[dict] = None
        self._qr_cache_url: str = ""
        self._qr_cache_mat: Optional[list[list[bool]]] = None
        self._mask_cache: dict[tuple[int, int, int], Image.Image] = {}

    def invalidate_catalog(self) -> None:
        self._catalog_cache = None

    def _catalog(self) -> dict:
        if self._catalog_cache is None:
            self._catalog_cache = chestnut_ops.load_catalog()
        return self._catalog_cache

    def _qr_matrix(self, url: str) -> Optional[list[list[bool]]]:
        if not url:
            return None
        if url != self._qr_cache_url or self._qr_cache_mat is None:
            from board.pineakeeper_web import encode_qr_matrix
            self._qr_cache_mat = encode_qr_matrix(url)
            self._qr_cache_url = url
        return self._qr_cache_mat

    def _draw_button(self, draw: ImageDraw.ImageDraw, btn: Button, *, pressed: bool, state: PineaKeeperState, now: float) -> None:
        r = btn.rect
        dy = 2 if pressed else 0
        box = (r.x, r.y + dy, r.x + r.w, r.y + r.h + dy)

        # 主页语音条 / 天气条透明点击热区（不重绘底卡，仅按压时叠加轻高亮边框）
        if btn.id in ("open_voice_modal", "weather_refresh", "go_location"):
            if pressed:
                out_c = EMERALD if btn.id == "open_voice_modal" else SKY
                draw.rounded_rectangle((r.x, r.y, r.x + r.w, r.y + r.h), radius=14, outline=out_c, width=2)
            return

        # 语音全文弹窗 / 闲置倒计时弹窗内按钮由弹窗渲染函数统一在最顶层绘制
        if btn.id in ("close_voice_modal", "close_voice_modal_x", "rcp_idle_stay", "rcp_idle_home", "att_idle_stay", "att_idle_home"):
            return

        # 顶部特殊胶囊按钮：网页开关、补光灯开关、人脸录入开关、店长声纹克隆、语音开关 & 退出/返回
        rad = r.h // 2
        if btn.id == "pat_clone_voice":
            busy = state.boss_voice_busy
            cloned = state.boss_voice_cloned
            bg = AMBER_SOFT if busy else (EMERALD_SOFT if cloned else CHESTNUT_SOFT)
            fg = AMBER if busy else (EMERALD_DARK if cloned else CHESTNUT)
            out_col = AMBER if busy else (EMERALD if (pressed or cloned) else CHESTNUT)
            if pressed and not busy:
                bg = (220, 252, 231) if cloned else (254, 215, 170)
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            _draw_icon(draw, "mic", r.x + 17, r.y + dy + r.h // 2, fg, size=18)
            f = self.fonts.get(12 if cloned else 13)
            lbl = "克隆中…" if busy else ("已录店长声" if cloned else "录店长声")
            draw.text((r.x + 29, r.y + dy + (r.h - f.size) // 2 - 1), lbl, font=f, fill=fg)
            return

        if btn.id == "att_face_action":
            staff = state.active_staff()
            is_enr = staff["id"] in state.enrolled_staff_ids
            bg = ROSE_SOFT if is_enr else SKY_SOFT
            fg = ROSE if is_enr else SKY_DARK
            out_col = ROSE if (pressed or is_enr) else SKY
            if pressed:
                bg = (254, 202, 202) if is_enr else (219, 234, 254)
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            _draw_icon(draw, "face", r.x + 18, r.y + dy + r.h // 2, fg, size=18)
            f = self.fonts.get(13)
            lbl = "清除人脸" if is_enr else "录入人脸"
            draw.text((r.x + 32, r.y + dy + (r.h - f.size) // 2 - 1), lbl, font=f, fill=fg)
            return

        if btn.id == "rcp_light":
            mode = state.fill_light_mode
            is_on = mode != "off"
            bg = (254, 243, 199) if mode == "bright" else (AMBER_SOFT if mode == "soft" else SURFACE)
            fg = CHESTNUT if mode == "bright" else (AMBER if mode == "soft" else INK_SUB)
            out_col = AMBER if (pressed or is_on) else BORDER
            if pressed:
                bg = (253, 230, 138) if is_on else SLATE_SOFT
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            _draw_icon(draw, "light", r.x + 20, r.y + dy + r.h // 2, fg, size=18)
            f = self.fonts.get(14)
            lbl = {"off": "补光:关", "soft": "补光:柔", "bright": "补光:亮"}.get(mode, "补光:关")
            draw.text((r.x + 34, r.y + dy + (r.h - f.size) // 2 - 1), lbl, font=f, fill=fg)
            return

        if btn.id == "go_web":
            is_on = bool(state.web_status.get("running"))
            n_online = int(state.web_status.get("active_sessions", 0))
            bg = (EMERALD_SOFT if n_online > 0 else SKY_SOFT) if is_on else SURFACE
            fg = (EMERALD_DARK if n_online > 0 else SKY_DARK) if is_on else INK_SUB
            out_col = (EMERALD if n_online > 0 else SKY) if (pressed or is_on) else BORDER
            if pressed:
                bg = ((209, 250, 229) if n_online > 0 else (219, 234, 254)) if is_on else SLATE_SOFT
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            _draw_icon(draw, "globe", r.x + 19, r.y + dy + r.h // 2, fg, size=18)
            f = self.fonts.get(13 if (is_on and n_online >= 10) else 14)
            lbl = f"网页·{n_online}人" if is_on else "网页端"
            draw.text((r.x + 33, r.y + dy + (r.h - f.size) // 2 - 1), lbl, font=f, fill=fg)
            return

        if btn.id == "toggle_voice":
            is_on = state.voice_state == "online"
            is_starting = state.voice_state in ("starting", "wake_loading")
            is_standby = state.voice_state == "standby"
            bg = (
                (220, 252, 231)
                if is_on
                else (AMBER_SOFT if is_starting else (SKY_SOFT if is_standby else SURFACE))
            )
            fg = EMERALD_DARK if is_on else (AMBER if is_starting else (SKY_DARK if is_standby else INK_SUB))
            out_col = EMERALD if (pressed or is_on) else (SKY if is_standby else BORDER)
            if pressed:
                bg = (187, 247, 208) if is_on else ((219, 234, 254) if is_standby else SLATE_SOFT)
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            _draw_voice_waves(draw, r.x + 18, r.y + dy + r.h // 2, active=is_on, t=now, color=fg)
            f = self.fonts.get(15 if state.voice_state != "wake_loading" else 13)
            lbl = (
                "语音在线"
                if is_on
                else (
                    "唤醒加载…"
                    if state.voice_state == "wake_loading"
                    else ("连接中…" if is_starting else ("待唤醒" if is_standby else "语音已关"))
                )
            )
            draw.text((r.x + 40, r.y + dy + (r.h - f.size) // 2 - 1), lbl, font=f, fill=fg)
            return

        if btn.id in ("exit_app", "go_home"):
            is_exit = btn.id == "exit_app"
            bg = ROSE_SOFT if (is_exit and pressed) else (SLATE_SOFT if pressed else SURFACE)
            fg = ROSE if is_exit else INK_MID
            out_col = ROSE if (is_exit and pressed) else (SKY if pressed else BORDER)
            draw.rounded_rectangle(box, radius=rad, fill=bg, outline=out_col, width=2 if pressed else 1)
            f = self.fonts.get(15)
            ty = r.y + dy + (r.h - f.size) // 2 - 1
            if is_exit:
                lbl = "退出"
                tw = draw.textlength(lbl, font=f)
                draw.text((r.x + (r.w - tw) / 2, ty), lbl, font=f, fill=fg)
            else:
                _draw_icon(draw, "chevron_left", r.x + 28, r.y + dy + r.h // 2, fg)
                draw.text((r.x + 42, ty), "返回", font=f, fill=fg)
            return

        # 其余功能按钮按主题渲染
        if btn.id.startswith("loc_pick_"):
            is_cur = (btn.sublabel == "当前门店")
            style, accent, soft_bg, icon = (
                ("solid", EMERALD, EMERALD_SOFT, "check")
                if is_cur
                else ("card", CHESTNUT, CHESTNUT_SOFT, "check")
            )
        else:
            style, accent, soft_bg, icon = BUTTON_THEMES.get(btn.id, ("card", CHESTNUT, CHESTNUT_SOFT, "check"))
        # 特例：库存页返回主页/品种页返回库存
        if btn.id == "go_stock" and state.page == "catalog":
            style = "card"
        if btn.id == "pat_toggle_auto" and state.patrol_auto_running:
            accent, soft_bg = ROSE, ROSE_SOFT
        if btn.id == "web_toggle" and state.web_status.get("running"):
            accent, soft_bg = ROSE, ROSE_SOFT

        if not btn.enabled:
            _draw_shadow_card(draw, box, radius=16, fill=(238, 235, 229), outline=BORDER, shadow=False)
            f_m = self.fonts.get(18)
            tw = draw.textlength(btn.label, font=f_m)
            draw.text((r.x + (r.w - tw) / 2, r.y + (r.h - 20) // 2), btn.label, font=f_m, fill=INK_FAINT)
            return

        if style == "tile":
            # 主页 Bento 现代纯白大圆角卡片 + 左侧柔和圆形图标徽章 + 右侧微箭头
            fill_col = soft_bg if pressed else SURFACE
            out_col = accent if pressed else BORDER
            _draw_shadow_card(draw, box, radius=18, fill=fill_col, outline=out_col, outline_w=2 if pressed else 1, shadow=not pressed)
            ic_cx, ic_cy = r.x + 42, r.y + dy + r.h // 2
            draw.ellipse((ic_cx - 24, ic_cy - 24, ic_cx + 24, ic_cy + 24), fill=accent if pressed else soft_bg)
            _draw_icon(draw, icon, ic_cx, ic_cy, SURFACE if pressed else accent, size=22)

            f_title = self.fonts.get(20)
            f_sub = self.fonts.get(13)
            draw.text((r.x + 80, r.y + dy + 18), btn.label, font=f_title, fill=INK)
            if btn.sublabel:
                sub = _truncate(draw, btn.sublabel.replace("\n", " "), f_sub, r.w - 110)
                draw.text((r.x + 80, r.y + dy + 50), sub, font=f_sub, fill=INK_SUB)
            # 右侧轻巧矢量指示箭头
            _draw_icon(draw, "chevron_right", r.x + r.w - 22, r.y + dy + r.h // 2, accent if pressed else INK_FAINT)

        elif style == "solid":
            # 主操作高级实心圆角按钮
            fill_col = tuple(max(0, c - 24) for c in accent) if pressed else accent
            _draw_shadow_card(draw, box, radius=16, fill=fill_col, outline=SURFACE if pressed else fill_col, outline_w=2 if pressed else 1, shadow=not pressed)
            f_title = self.fonts.get(19 if r.w >= 170 else 16)
            f_sub = self.fonts.get(12)
            tw = draw.textlength(btn.label, font=f_title)
            if btn.sublabel and r.h >= 78:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + r.h // 2 - 22), btn.label, font=f_title, fill=SURFACE)
                sub = _truncate(draw, btn.sublabel, f_sub, r.w - 16)
                sw = draw.textlength(sub, font=f_sub)
                draw.text((r.x + (r.w - sw) / 2, r.y + dy + r.h // 2 + 8), sub, font=f_sub, fill=SUB_ON_SOLID)
            else:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + (r.h - f_title.size) // 2 - 1), btn.label, font=f_title, fill=SURFACE)

        elif style == "soft":
            # 柔和警示/取消按钮（浅红底深红字，不刺眼）
            fill_col = accent if pressed else soft_bg
            fg_col = SURFACE if pressed else accent
            _draw_shadow_card(draw, box, radius=16, fill=fill_col, outline=accent, outline_w=2 if pressed else 1, shadow=False)
            f_title = self.fonts.get(18)
            f_sub = self.fonts.get(12)
            tw = draw.textlength(btn.label, font=f_title)
            if btn.sublabel and r.h >= 72:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + r.h // 2 - 20), btn.label, font=f_title, fill=fg_col)
                sub = _truncate(draw, btn.sublabel, f_sub, r.w - 16)
                sw = draw.textlength(sub, font=f_sub)
                draw.text((r.x + (r.w - sw) / 2, r.y + dy + r.h // 2 + 7), sub, font=f_sub, fill=fg_col)
            else:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + (r.h - f_title.size) // 2 - 1), btn.label, font=f_title, fill=fg_col)

        else:
            # 轻量纯白卡片次级操作按钮
            fill_col = soft_bg if pressed else SURFACE
            out_col = accent if pressed else BORDER
            _draw_shadow_card(draw, box, radius=16, fill=fill_col, outline=out_col, outline_w=2 if pressed else 1, shadow=not pressed)
            f_title = self.fonts.get(17 if r.w >= 170 else 15)
            f_sub = self.fonts.get(12)
            lbl = _truncate(draw, btn.label, f_title, r.w - 18)
            tw = draw.textlength(lbl, font=f_title)
            if btn.sublabel and r.h >= 64:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + r.h // 2 - 19), lbl, font=f_title, fill=INK)
                sub = _truncate(draw, btn.sublabel, f_sub, r.w - 16)
                sw = draw.textlength(sub, font=f_sub)
                draw.text((r.x + (r.w - sw) / 2, r.y + dy + r.h // 2 + 7), sub, font=f_sub, fill=INK_SUB)
            else:
                draw.text((r.x + (r.w - tw) / 2, r.y + dy + (r.h - f_title.size) // 2 - 1), lbl, font=f_title, fill=INK)

    def render(
        self,
        state: PineaKeeperState,
        *,
        camera_rgb: Optional[bytes] = None,
        camera_size: Optional[tuple[int, int]] = None,
        yolo_boxes: Optional[list[tuple[int, int, int, int]]] = None,
    ) -> Image.Image:
        now = state._clock()
        im = Image.new("RGB", (SCREEN_W, SCREEN_H), BG)
        # 99% 主体绘制走原生 RGB（比全局 "RGBA" 软合成快 ~10 倍）；仅弹窗遮罩与水波纹局部启用 RGBA
        draw = ImageDraw.Draw(im)

        if state.pin_stage:
            title = {"setup": "首次使用 · 设置六位值守口令", "repeat": "请再次输入值守口令",
                     "verify": "解除值守 · 输入六位值守口令"}[state.pin_stage]
            draw.text((48, 20), title, font=self.fonts.get(23), fill=INK)
            note = state.pin_notice or "请在本机操作，使用与网页登录不同的口令"
            draw.text((48, 60), note, font=self.fonts.get(15), fill=ROSE if state.pin_notice else INK_SUB)
            for i in range(6):
                x = 204 + i * 46
                draw.ellipse((x, 102, x+16, 118), fill=CHESTNUT if i < len(state.pin_input) else BORDER)
            for btn in state.current_buttons():
                r = btn.rect
                draw.rounded_rectangle((r.x, r.y, r.x+r.w, r.y+r.h), radius=16, fill=SURFACE, outline=BORDER)
                draw.text((r.x+r.w//2, r.y+r.h//2), btn.label, anchor="mm", font=self.fonts.get(24), fill=INK)
            return im

        # ── 1. 现代通透顶栏 (0..64，方案 A：增高 6px 便于手指按压) ──
        draw.rectangle((0, 0, SCREEN_W, 64), fill=SURFACE)
        draw.line((0, 64, SCREEN_W, 64), fill=BORDER, width=1)
        _draw_icon(draw, "pinecone", 28, 32, CHESTNUT, size=26)
        draw.text((48, 19), "松果掌柜", font=self.fonts.get(20), fill=INK)
        page_tags = {
            "home": state.now_dt().strftime("%H:%M"),
            "attendance": "实时打卡",
            "receipt": "拍单核账",
            "stock": "门店库存",
            "catalog": "品种预设",
            "patrol": "闭店值守",
            "web": "网页工作台",
            "location": "门店位置",
        }
        tag = "演示库" if state.demo_mode else page_tags.get(state.page, "")
        tag_w = _draw_pill(draw, 134, 20, tag, self.fonts.get(12), bg=SURFACE_ALT, fg=INK_SUB, pad_x=7, h=24)
        if state.battery and state.battery.get("available"):
            _draw_battery_pill(draw, 134 + tag_w + 5, 20, state.battery, self.fonts.get(11))

        # ── 2. 各页面现代主体内容 ──────────────────────────────
        if state.page == "home":
            self._render_home(im, draw, state, now)
        elif state.page == "attendance":
            self._render_attendance(im, draw, state, camera_rgb, camera_size, yolo_boxes)
        elif state.page == "receipt":
            self._render_receipt(im, draw, state, camera_rgb, camera_size)
        elif state.page == "stock":
            self._render_stock(draw, state)
        elif state.page == "catalog":
            self._render_catalog(draw, state)
        elif state.page == "patrol":
            self._render_patrol(im, draw, state, now, camera_rgb, camera_size)
        elif state.page == "web":
            self._render_web(draw, state)
        elif state.page == "location":
            self._render_location(draw, state)

        # ── 3. 绘制所有现代圆角按钮（含按压即刻高亮） ──────────
        for btn in state.current_buttons():
            is_pressed = state.pressed_btn_id == btn.id and now < state.pressed_until
            self._draw_button(draw, btn, pressed=is_pressed, state=state, now=now)

        # ── 3.5 主页完整语音播报居中弹窗 / 闲置返主页倒计时弹窗（仅此时局部启用 RGBA 半透明遮罩） ──
        if state.page == "home" and state.voice_modal_open:
            rgba_draw = ImageDraw.Draw(im, "RGBA")
            rgba_draw.rectangle((0, 0, SCREEN_W, SCREEN_H), fill=(24, 21, 18, 168))
            self._render_voice_modal(draw, state, now)
        elif state.page == "receipt" and state.receipt_idle_modal_open:
            rgba_draw = ImageDraw.Draw(im, "RGBA")
            rgba_draw.rectangle((0, 0, SCREEN_W, SCREEN_H), fill=(24, 21, 18, 168))
            self._render_idle_return_modal(
                draw,
                state,
                now,
                deadline=state.receipt_idle_deadline,
                desc="长时间未使用拍单拍照功能，倒计时结束后将自动关闭相机与补光灯并返回主页。",
                stay_btn_id="rcp_idle_stay",
                stay_label="继续拍单",
                home_btn_id="rcp_idle_home",
            )
        elif state.page == "attendance" and state.attendance_idle_modal_open:
            rgba_draw = ImageDraw.Draw(im, "RGBA")
            rgba_draw.rectangle((0, 0, SCREEN_W, SCREEN_H), fill=(24, 21, 18, 168))
            self._render_idle_return_modal(
                draw,
                state,
                now,
                deadline=state.attendance_idle_deadline,
                desc="实时打卡长时间未检测到人脸且实时语音已关闭，倒计时结束后将自动释放相机并返回主页。",
                stay_btn_id="att_idle_stay",
                stay_label="继续打卡",
                home_btn_id="att_idle_home",
            )

        # ── 4. 顶部悬浮灵动通知胶囊（弹窗打开时让位，绝不遮挡弹窗标题） ────
        modal_active = (
            (state.page == "home" and state.voice_modal_open)
            or (state.page == "receipt" and state.receipt_idle_modal_open)
            or (state.page == "attendance" and state.attendance_idle_modal_open)
        )
        if state.toast_text and now < state.toast_until and not modal_active:
            f_t = self.fonts.get(14)
            msg = _truncate(draw, state.toast_text, f_t, 520)
            tw = int(draw.textlength(msg, font=f_t))
            pw = min(580, tw + 52)
            px = (SCREEN_W - pw) // 2
            draw.rounded_rectangle((px, 68, px + pw, 104), radius=18, fill=DARK_GLASS)
            # 胶囊左侧彩色状态圆点
            dot_c = EMERALD if state.toast_color[1] > 140 else (ROSE if state.toast_color[0] > 180 and state.toast_color[1] < 90 else AMBER)
            draw.ellipse((px + 16, 81, px + 26, 91), fill=dot_c)
            draw.text((px + 34, 77), msg, font=f_t, fill=SURFACE)

        # ── 5. 丝滑半透明抗锯齿触点水波纹（仅存在活跃水波纹时才启用 RGBA） ──
        active_ripples = []
        for rip in list(state.ripples):
            prog = rip.progress(now)
            if prog is not None:
                active_ripples.append((rip, prog))
        if active_ripples:
            rip_draw = ImageDraw.Draw(im, "RGBA")
            for rip, prog in active_ripples:
                alpha_outer = int(170 * (1.0 - prog))
                alpha_fill = int(55 * (1.0 - prog))
                rad = int(10 + prog * 28)
                base_c = CHESTNUT if rip.hit else INK_FAINT
                if rip.color[0] > 200 and rip.color[1] < 110:
                    base_c = ROSE
                elif rip.color[1] > 180:
                    base_c = EMERALD
                rip_draw.ellipse(
                    (rip.x - rad, rip.y - rad, rip.x + rad, rip.y + rad),
                    fill=(base_c[0], base_c[1], base_c[2], alpha_fill),
                    outline=(base_c[0], base_c[1], base_c[2], alpha_outer),
                    width=2,
                )

        return im

    def _render_home(self, im: Image.Image, draw: ImageDraw.ImageDraw, state: PineaKeeperState, now: float) -> None:
        m = state.metrics
        stock_items = m.get("stock_items") or []
        if m.get("shortage_count", 0) > 0:
            stk_val = f"欠库 {m['shortage_count']} 项"
            stk_sub = "请补录库房取货"
            stk_col = ROSE
            stk_soft = ROSE_SOFT
        elif stock_items:
            top = stock_items[0]
            g = f"·{top['grade']}" if top.get("grade") else ""
            stk_val = f"{top['balance']:g}{top['base_unit']}"
            stk_sub = f"{top['variety_name']}{g}"
            stk_col = CHESTNUT
            stk_soft = CHESTNUT_SOFT
        else:
            stk_val = "0 斤"
            stk_sub = "可语音录库房取货"
            stk_col = INK_SUB
            stk_soft = SURFACE_ALT

        cards = [
            ("今日已确认销售", f"¥{m['confirmed_sales_yuan']:,.2f}", f"已入账 {m['confirmed_count']} 条明细", EMERALD, EMERALD_SOFT),
            ("门店板栗现货", stk_val, stk_sub, stk_col, stk_soft),
            ("待核与在岗", f"{m['pending_receipts']} 笔待核", f"在岗 {m['clocked_in']} 人 · {str(m['last_patrol'])[:6]}", SKY, SKY_SOFT),
        ]
        cw = 196
        for idx, (title, val, sub, accent, soft) in enumerate(cards):
            cx = 16 + idx * (cw + 10)
            _draw_shadow_card(draw, (cx, 72, cx + cw, 164), radius=16, fill=SURFACE, outline=BORDER)
            # 顶部精致色点 + 标题
            draw.ellipse((cx + 14, 84, cx + 22, 92), fill=accent)
            draw.text((cx + 28, 80), title, font=self.fonts.get(13), fill=INK_SUB)
            # 醒目主数据
            val_txt = _truncate(draw, val, self.fonts.get(24), cw - 24)
            draw.text((cx + 14, 102), val_txt, font=self.fonts.get(24), fill=ROSE if accent == ROSE else INK)
            # 底部柔和胶囊副标签
            sub_txt = _truncate(draw, sub, self.fonts.get(12), cw - 36)
            _draw_pill(draw, cx + 14, 136, sub_txt, self.fonts.get(12), bg=soft, fg=accent, pad_x=8, h=22)

        # 当日门店天气条 (16, 172, 624, 212)：支持手动刷新，未设位置点击自动跳位置设置页
        wx = state.weather or {}
        wx_conf = bool(wx.get("configured"))
        wx_bg = SURFACE if wx_conf else AMBER_SOFT
        wx_out = BORDER if wx_conf else AMBER
        _draw_shadow_card(draw, (16, 172, 624, 212), radius=14, fill=wx_bg, outline=wx_out, shadow=False)
        _draw_icon(draw, "weather", 36, 192, SKY if wx_conf else AMBER, size=18)
        if not wx_conf:
            draw.text(
                (56, 183),
                "未设置门店位置 · 点击刷新/此处前往设置当地天气",
                font=self.fonts.get(14),
                fill=CHESTNUT,
            )
            _draw_pill(draw, 542, 180, "去设置", self.fonts.get(12), bg=SURFACE, fg=CHESTNUT, pad_x=10, h=24)
        else:
            loc_lbl = _truncate(draw, str(wx.get("location") or ""), self.fonts.get(13), 82)
            w_loc = _draw_pill(draw, 52, 180, loc_lbl, self.fonts.get(13), bg=SKY_SOFT, fg=SKY_DARK, pad_x=9, h=24)
            if state.weather_busy:
                wx_line = "正在刷新当地实时天气…"
            elif wx.get("has_weather"):
                slot_zh = wx.get("slot_zh") or ""
                hum = f" · 湿{wx['humidity']}%" if wx.get("humidity") is not None else ""
                tag_s = f"[{slot_zh}] " if slot_zh else ""
                wx_line = f"{tag_s}{wx.get('summary', '')}{hum}"
            else:
                wx_line = "点击右侧刷新获取当地天气（早/中/晚自动更新）"
            text_x = 52 + w_loc + 12
            draw.text(
                (text_x, 183),
                _truncate(draw, wx_line, self.fonts.get(14), 540 - text_x),
                font=self.fonts.get(14),
                fill=INK if wx.get("has_weather") else INK_SUB,
            )
            ref_lbl = "刷新中" if state.weather_busy else "刷新"
            _draw_pill(
                draw,
                554,
                180,
                ref_lbl,
                self.fonts.get(12),
                bg=SKY_SOFT if not state.weather_busy else AMBER_SOFT,
                fg=SKY_DARK if not state.weather_busy else AMBER,
                pad_x=10,
                h=24,
            )

        # 实时语音互动条 (16, 220, 624, 264)：超长时自动平滑单次滚动，点击整条弹窗查看全文
        hi = now < state.voice_highlight_until
        bar_bg = EMERALD_SOFT if hi else SURFACE
        bar_out = EMERALD if hi else BORDER
        _draw_shadow_card(draw, (16, 220, 624, 264), radius=14, fill=bar_bg, outline=bar_out, outline_w=2 if hi else 1, shadow=False)
        _draw_voice_waves(draw, 32, 242, active=(state.voice_state == "online"), t=now, color=EMERALD if hi else CHESTNUT)

        clean_ticker = state.voice_ticker.lstrip("🎙 ").strip()
        f_tick = self.fonts.get(15, cache=(not hi and len(clean_ticker) <= 24))
        txt_col = EMERALD_DARK if hi else INK_MID
        clip_x, clip_y, clip_w, clip_h = 54, 226, 492, 32
        full_w = float(draw.textlength(clean_ticker, font=f_tick))
        is_overflow = full_w > float(clip_w)
        elapsed = now - float(state.voice_ticker_updated_at)
        offset_px, is_scrolling = compute_single_marquee_offset(full_w, clip_w, elapsed)

        if is_overflow and is_scrolling:
            # 使用独立裁剪图层平滑滚动，绝不越界覆盖左侧声波与右侧「全文」胶囊
            strip = Image.new("RGBA", (clip_w, clip_h), (0, 0, 0, 0))
            sdraw = ImageDraw.Draw(strip)
            sdraw.text((-int(round(offset_px)), 6), clean_ticker, font=f_tick, fill=txt_col + (255,))
            im.paste(strip, (clip_x, clip_y), strip)
        else:
            shown = _truncate(draw, clean_ticker, f_tick, clip_w)
            draw.text((clip_x, 232), shown, font=f_tick, fill=txt_col)

        # 右侧「全文」提示胶囊（纯中文字体+矢量箭头，零缺字方框，引导点击弹窗查看完整内容）
        pill_lbl = "全文" if is_overflow else "详情"
        pill_bg = (209, 250, 229) if (hi and is_overflow) else (CHESTNUT_SOFT if is_overflow else SURFACE_ALT)
        pill_fg = EMERALD_DARK if (hi and is_overflow) else (CHESTNUT if is_overflow else INK_SUB)
        draw.rounded_rectangle((556, 230, 614, 254), radius=12, fill=pill_bg)
        draw.text((566, 235), pill_lbl, font=self.fonts.get(12), fill=pill_fg)
        draw.line((598, 238, 603, 242, 598, 246), fill=pill_fg, width=2)

    def _render_voice_modal(self, draw: ImageDraw.ImageDraw, state: PineaKeeperState, now: float) -> None:
        """渲染主页完整语音播报居中弹窗（暖白圆角卡片 + 自动折行全文；外层遮罩由 render 局部绘制）。"""
        mx1, my1, mx2, my2 = 44, 72, 596, 412
        _draw_shadow_card(draw, (mx1, my1, mx2, my2), radius=22, fill=SURFACE, outline=EMERALD, outline_w=2, shadow=False)

        # 弹窗标题栏
        _draw_voice_waves(draw, mx1 + 24, my1 + 31, active=(state.voice_state == "online"), t=now, color=EMERALD)
        draw.text((mx1 + 48, my1 + 19), "语音播报完整内容", font=self.fonts.get(19), fill=INK)
        if state.voice_ticker_time_str:
            _draw_pill(
                draw, mx1 + 216, my1 + 20, state.voice_ticker_time_str,
                self.fonts.get(12), bg=EMERALD_SOFT, fg=EMERALD_DARK, pad_x=9, h=24,
            )

        # 右上角圆形关闭按钮 (546, 84, 38, 38)
        x_pressed = state.pressed_btn_id == "close_voice_modal_x" and now < state.pressed_until
        draw.rounded_rectangle(
            (546, 84, 584, 122),
            radius=19,
            fill=SLATE_SOFT if not x_pressed else BORDER,
            outline=BORDER,
            width=1,
        )
        _draw_icon(draw, "close", 565, 103, INK_MID, size=14)
        draw.line((mx1 + 20, my1 + 60, mx2 - 20, my1 + 60), fill=BORDER, width=1)

        # 完整语音文字折行正文区
        clean_main = state.voice_ticker.lstrip("🎙 ").strip()
        tool_detail = state.voice_last_tool_detail.strip()
        show_extra_tool = bool(
            tool_detail
            and tool_detail not in clean_main
            and clean_main.startswith("播报：")
        )

        f_body = self.fonts.get(18, cache=False)
        body_max_w = (mx2 - mx1) - 48
        max_main_lines = 4 if show_extra_tool else 7
        main_lines = _wrap_text(draw, clean_main, f_body, body_max_w, max_lines=max_main_lines)
        ty = my1 + 76
        for ln in main_lines:
            draw.text((mx1 + 24, ty), ln, font=f_body, fill=INK)
            ty += 28

        # 若同时存在最近一次本地台账工具回执且与口播不重复，下方附带展示精准数据卡片
        if show_extra_tool:
            box_y1 = max(ty + 8, my1 + 196)
            box_y2 = my1 + 266
            draw.rounded_rectangle((mx1 + 20, box_y1, mx2 - 20, box_y2), radius=12, fill=SURFACE_ALT, outline=BORDER, width=1)
            f_sub = self.fonts.get(13, cache=False)
            sub_lines = _wrap_text(draw, f"台账明细：{tool_detail}", f_sub, body_max_w - 12, max_lines=3)
            sy = box_y1 + 8
            for sln in sub_lines:
                draw.text((mx1 + 30, sy), sln, font=f_sub, fill=INK_MID)
                sy += 19

        # 底部醒目「关闭弹窗」按钮 (200, 348, 240, 48)
        c_pressed = state.pressed_btn_id == "close_voice_modal" and now < state.pressed_until
        c_dy = 2 if c_pressed else 0
        draw.rounded_rectangle(
            (200, 348 + c_dy, 440, 396 + c_dy),
            radius=24,
            fill=CHESTNUT_DARK if c_pressed else CHESTNUT,
        )
        f_btn = self.fonts.get(17)
        btn_lbl = "知道了 · 关闭"
        bw = draw.textlength(btn_lbl, font=f_btn)
        draw.text((200 + (240 - bw) / 2, 348 + c_dy + 13), btn_lbl, font=f_btn, fill=SURFACE)

    def _render_idle_return_modal(
        self,
        draw: ImageDraw.ImageDraw,
        state: PineaKeeperState,
        now: float,
        *,
        deadline: float,
        desc: str,
        stay_btn_id: str,
        stay_label: str,
        home_btn_id: str,
    ) -> None:
        """统一渲染实时打卡/拍单核账长时间闲置的倒计时自动返回主页弹窗。"""
        mx1, my1, mx2, my2 = 72, 92, 568, 392
        _draw_shadow_card(draw, (mx1, my1, mx2, my2), radius=22, fill=SURFACE, outline=AMBER, outline_w=2, shadow=False)

        # 顶部标识与标题
        w_p = _draw_pill(draw, mx1 + 24, my1 + 20, "省电自动返回", self.fonts.get(12), bg=AMBER_SOFT, fg=AMBER, pad_x=10, h=24)
        draw.text((mx1 + 34 + w_p, my1 + 19), "即将自动返回主页", font=self.fonts.get(20), fill=INK)
        draw.line((mx1 + 20, my1 + 58, mx2 - 20, my1 + 58), fill=BORDER, width=1)

        # 中央大号倒计时胶囊
        rem = max(0, int(math.ceil(deadline - now))) if deadline > 0 else 0
        cd_txt = f"{rem} 秒后自动返回主页"
        f_cd = self.fonts.get(26)
        cw = draw.textlength(cd_txt, font=f_cd)
        box_w = min(430, int(cw) + 48)
        bx1 = (SCREEN_W - box_w) // 2
        draw.rounded_rectangle((bx1, my1 + 78, bx1 + box_w, my1 + 136), radius=16, fill=AMBER_SOFT, outline=AMBER, width=1)
        draw.text(((SCREEN_W - cw) / 2, my1 + 91), cd_txt, font=f_cd, fill=CHESTNUT)

        # 说明文案
        f_desc = self.fonts.get(15)
        dy_txt = my1 + 152
        for ln in _wrap_text(draw, desc, f_desc, (mx2 - mx1) - 56, max_lines=2):
            lw = draw.textlength(ln, font=f_desc)
            draw.text(((SCREEN_W - lw) / 2, dy_txt), ln, font=f_desc, fill=INK_MID)
            dy_txt += 24

        # 底部双操作按钮：左【继续打卡/拍单】Rect(98, 316, 206, 54)，右【立即返回】Rect(336, 316, 206, 54)
        stay_p = state.pressed_btn_id == stay_btn_id and now < state.pressed_until
        home_p = state.pressed_btn_id == home_btn_id and now < state.pressed_until
        s_dy = 2 if stay_p else 0
        h_dy = 2 if home_p else 0
        draw.rounded_rectangle((98, 316 + s_dy, 304, 370 + s_dy), radius=16, fill=EMERALD_DARK if stay_p else EMERALD)
        f_b = self.fonts.get(18)
        sw = draw.textlength(stay_label, font=f_b)
        draw.text((98 + (206 - sw) / 2, 316 + s_dy + 16), stay_label, font=f_b, fill=SURFACE)

        draw.rounded_rectangle((336, 316 + h_dy, 542, 370 + h_dy), radius=16, fill=SLATE_SOFT if home_p else SURFACE_ALT, outline=BORDER, width=2 if home_p else 1)
        lbl_h = "立即返回"
        hw = draw.textlength(lbl_h, font=f_b)
        draw.text((336 + (206 - hw) / 2, 316 + h_dy + 16), lbl_h, font=f_b, fill=INK_MID)

    def _paste_camera_preview(
        self,
        im: Image.Image,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        camera_rgb: Optional[bytes],
        camera_size: Optional[tuple[int, int]],
        *,
        border_color=BORDER,
    ) -> None:
        x1, y1, x2, y2 = box
        vw, vh = x2 - x1, y2 - y1
        if camera_rgb and camera_size:
            cam_im = Image.frombytes("RGB", camera_size, camera_rgb)
            cw, ch = cam_im.size
            if (cw, ch) != (vw, vh):
                # 保持原始宽高比（如 16:9 1080p 等比居中显示，绝不拉伸或裁掉单据边缘）
                scale = min(vw / float(cw), vh / float(ch))
                nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
                cam_resized = cam_im.resize((nw, nh), Image.BILINEAR)
                canvas = Image.new("RGB", (vw, vh), INK)
                canvas.paste(cam_resized, ((vw - nw) // 2, (vh - nh) // 2))
                cam_im = canvas
            # 复用缓存圆角蒙版裁切相机画面，避免每帧分配/栅格化 400x300 蒙版
            mkey = (vw, vh, 16)
            mask = self._mask_cache.get(mkey)
            if mask is None:
                mask = Image.new("L", (vw, vh), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, vw, vh), radius=16, fill=255)
                self._mask_cache[mkey] = mask
            im.paste(cam_im, (x1, y1), mask)
            draw.rounded_rectangle(box, radius=16, outline=border_color, width=3)
        else:
            _draw_shadow_card(draw, box, radius=16, fill=SURFACE_ALT, outline=border_color, outline_w=2)
            msg = "相机取景准备中…"
            f = self.fonts.get(16)
            tw = draw.textlength(msg, font=f)
            draw.text((x1 + (vw - tw) / 2, y1 + vh // 2 - 10), msg, font=f, fill=INK_SUB)

    def _render_attendance(
        self,
        im: Image.Image,
        draw: ImageDraw.ImageDraw,
        state: PineaKeeperState,
        camera_rgb: Optional[bytes],
        camera_size: Optional[tuple[int, int]],
        yolo_boxes: Optional[list[tuple[int, int, int, int]]],
    ) -> None:
        vx, vy, vw, vh = 16, 70, 400, 300
        faces = state.attendance_faces or []
        p_cnt = state.attendance_person_count
        has_enrolled = bool(state.enrolled_staff_ids)
        matched_id = state.attendance_matched_staff_id

        if matched_id:
            border_c = EMERALD
        elif p_cnt > 1 or (has_enrolled and p_cnt == 1 and not matched_id):
            border_c = ROSE
        elif p_cnt == 1:
            border_c = EMERALD
        else:
            border_c = CHESTNUT
        self._paste_camera_preview(im, draw, (vx, vy, vx + vw, vy + vh), camera_rgb, camera_size, border_color=border_c)

        # 绘制端侧 NPU 人脸识别框 + 5点关键点 + 工号/相似度标签（无脸引擎时回退 YOLO 人形框）
        if faces and camera_size:
            sx, sy = vw / float(camera_size[0]), vh / float(camera_size[1])
            for fc in faces:
                bx, by, bw, bh = fc["box"]
                rx1, ry1 = vx + int(bx * sx), vy + int(by * sy)
                rx2, ry2 = rx1 + max(16, int(bw * sx)), ry1 + max(16, int(bh * sy))
                known = bool(fc.get("known") and fc.get("staff_id"))
                box_col = EMERALD if known else (ROSE if has_enrolled else AMBER)
                draw.rounded_rectangle((rx1, ry1, rx2, ry2), radius=10, outline=box_col, width=3)
                pts = fc.get("points") or []
                for pi in range(0, len(pts) - 1, 2):
                    px, py = vx + int(pts[pi] * sx), vy + int(pts[pi + 1] * sy)
                    draw.ellipse((px - 2, py - 2, px + 2, py + 2), fill=box_col)
                if known:
                    sid = str(fc["staff_id"])
                    sname = state.staff_name_by_id(sid)
                    pct = int(round(float(fc.get("score") or 0.0) * 100))
                    tag_txt = f"{sid} {sname} · {pct}%"
                else:
                    tag_txt = "未录入人员"
                ty = max(vy + 44, ry1 - 24)
                _draw_pill(draw, max(vx + 6, min(vx + vw - 130, rx1)), ty, tag_txt, self.fonts.get(12), bg=DARK_GLASS, fg=SURFACE, dot_color=box_col, pad_x=7, h=22)
        elif yolo_boxes and camera_size:
            sx, sy = vw / float(camera_size[0]), vh / float(camera_size[1])
            for bx, by, bw, bh in yolo_boxes:
                rx1, ry1 = vx + int(bx * sx), vy + int(by * sy)
                rx2, ry2 = rx1 + max(12, int(bw * sx)), ry1 + max(12, int(bh * sy))
                draw.rounded_rectangle((rx1, ry1, rx2, ry2), radius=10, outline=EMERALD, width=3)

        # 顶部磨砂身份/人数状态胶囊
        if matched_id:
            sname = state.staff_name_by_id(matched_id)
            pct = int(round(state.attendance_matched_score * 100))
            pill_txt = f"已识别 {matched_id} {sname} ({pct}%) · 说「确认」或点右侧"
            dot_c = EMERALD
        elif has_enrolled and p_cnt == 1:
            pill_txt = "未录入人脸 · 禁止代打卡（可点顶栏录入）"
            dot_c = ROSE
        elif p_cnt == 1:
            pill_txt = "检测到 1 人 · 可点顶栏【录入人脸】或确认"
            dot_c = EMERALD
        else:
            pill_txt = f"检测到 {p_cnt} 人 · 请单人正对镜头"
            dot_c = ROSE if p_cnt > 1 else AMBER
        draw.rounded_rectangle((vx + 10, vy + 10, vx + vw - 10, vy + 40), radius=15, fill=DARK_GLASS)
        draw.ellipse((vx + 22, vy + 20, vx + 32, vy + 30), fill=dot_c)
        draw.text((vx + 40, vy + 17), _truncate(draw, pill_txt, self.fonts.get(13), vw - 60), font=self.fonts.get(13), fill=SURFACE)

        # 左下方状态白卡（时段标签 + 端侧人脸库状态 + 实时回执）
        _draw_shadow_card(draw, (16, 382, 416, 458), radius=16, fill=SURFACE, outline=BORDER)
        eff_dt, is_sim = state.attendance_effective_time()
        mode_lbl = f"模拟演示时段 {eff_dt.strftime('%H:%M')}" if is_sim else f"当前时刻 {eff_dt.strftime('%H:%M')}"
        w_m = _draw_pill(draw, 28, 392, mode_lbl, self.fonts.get(12), bg=AMBER_SOFT if is_sim else SKY_SOFT, fg=AMBER if is_sim else SKY, pad_x=8, h=22)
        if state.face_engine_available or state.enrolled_staff_ids:
            enr_n = len(state.enrolled_staff_ids)
            flbl = f"端侧人脸 · 已录 {enr_n} 人" if enr_n else "端侧人脸 · 未录入"
            _draw_pill(draw, 28 + w_m + 6, 392, flbl, self.fonts.get(12), bg=EMERALD_SOFT if enr_n else SLATE_SOFT, fg=EMERALD_DARK if enr_n else INK_SUB, pad_x=8, h=22)
        msg = _truncate(draw, state.attendance_last_msg, self.fonts.get(15), 374)
        draw.text((28, 424), msg, font=self.fonts.get(15), fill=INK)

    def _render_receipt(
        self,
        im: Image.Image,
        draw: ImageDraw.ImageDraw,
        state: PineaKeeperState,
        camera_rgb: Optional[bytes],
        camera_size: Optional[tuple[int, int]],
    ) -> None:
        vx, vy, vw, vh = 16, 70, 400, 300
        draft = state.current_stall_draft()
        row = state.current_pending_receipt()

        if draft is not None and not state.receipt_busy and not state.receipt_preview_mode:
            # 现代纯白大字整单核对卡（区分「硬拦截：算术/校验错」与「软提示：疑似重复 / Jev偏低」）
            lines_all = draft.get("lines") or []
            hard_probs = [f"第{ln.get('line_no', i+1)}行：{ln['problem']}" for i, ln in enumerate(lines_all) if ln.get("problem")]
            dup_nos = [int(ln.get("line_no") or (i + 1)) for i, ln in enumerate(lines_all) if ln.get("duplicate_hint")]
            has_hard_block = bool(hard_probs)
            has_dup = bool(dup_nos)
            has_soft_warn = (has_dup or bool(draft.get("warnings"))) and not has_hard_block
            accent = ROSE if has_hard_block else (AMBER if has_soft_warn else (EMERALD if draft["kind"] == "sale" else SKY))
            soft = ROSE_SOFT if has_hard_block else (AMBER_SOFT if has_soft_warn else (EMERALD_SOFT if draft["kind"] == "sale" else SKY_SOFT))
            _draw_shadow_card(draw, (vx, vy, vx + vw, vy + vh), radius=18, fill=SURFACE, outline=accent, outline_w=2)

            src_map = {"voice": "语音录入", "camera_handwritten": "手写单", "camera_printed": "打印单", "touch": "触屏"}
            kind_lbl = f"{len(lines_all)}笔销售" if (draft["kind"] == "sale" and len(lines_all) > 1) else ("销售草稿" if draft["kind"] == "sale" else "库房取货")
            hdr_txt = f"{src_map.get(draft.get('source'), '草稿')} · {kind_lbl} #{draft['draft_id']}"
            w_pill = _draw_pill(draw, vx + 14, vy + 14, hdr_txt, self.fonts.get(13), bg=soft, fg=accent, dot_color=accent, h=26)
            jev_score = draft.get("ocr_score")
            jev_w = 0
            if has_dup:
                d_txt = f"重复×{len(dup_nos)}"
                d_font = self.fonts.get(12)
                dw = int(draw.textlength(d_txt, font=d_font)) + 16
                _draw_pill(draw, vx + vw - 14 - dw, vy + 15, d_txt, d_font, bg=ROSE_SOFT, fg=ROSE, pad_x=8, h=24)
                jev_w += dw + 6
            if jev_score is not None:
                try:
                    jv = float(jev_score)
                    j_txt = f"Jev {jv:.2f}"
                    j_font = self.fonts.get(12)
                    jw = int(draw.textlength(j_txt, font=j_font)) + 16
                    j_ok = jv >= 0.60
                    _draw_pill(
                        draw,
                        vx + vw - 14 - jev_w - jw,
                        vy + 15,
                        j_txt,
                        j_font,
                        bg=EMERALD_SOFT if j_ok else AMBER_SOFT,
                        fg=EMERALD_DARK if j_ok else AMBER,
                        pad_x=8,
                        h=24,
                    )
                    jev_w += jw + 8
                except (TypeError, ValueError):
                    pass
            distinct_parties: list[str] = []
            for ln in lines_all:
                r_s = str(ln.get("region") or "").strip()
                c_s = str(ln.get("customer") or "").strip()
                party = f"{r_s}·{c_s}" if (r_s and c_s) else (r_s or c_s)
                if party and party not in distinct_parties:
                    distinct_parties.append(party)
            multi_party = len(distinct_parties) > 1
            if multi_party:
                cust = f"多客户({len(distinct_parties)}笔)"
            else:
                d_reg = str(draft.get("region") or "").strip()
                d_cust = str(draft.get("customer") or "").strip()
                if d_reg and d_cust:
                    cust = f"{d_reg} · {d_cust}"
                elif d_reg:
                    cust = f"地区：{d_reg}"
                elif d_cust:
                    cust = f"客户：{d_cust}"
                else:
                    cust = "入门店现货" if draft["kind"] == "pickup" else "散客"
            avail_cust_w = max(36, vw - w_pill - 34 - jev_w)
            f_cust = self.fonts.get(13, cache=False)
            draw.text((vx + 22 + w_pill, vy + 19), _truncate(draw, cust, f_cust, avail_cust_w), font=f_cust, fill=SKY_DARK if (not multi_party and draft.get("region")) else INK_SUB)
            draw.line((vx + 14, vy + 50, vx + vw - 14, vy + 50), fill=BORDER, width=1)

            # 一页多笔自动排版：每条强制显示 1-based 编号（方便 O5 语音按“第几条”精准修正）；>4 条支持手势滑动 + 右侧滚动条
            compact = len(lines_all) >= 4
            max_show = 4 if compact else 3
            scrollable = len(lines_all) > max_show
            max_scroll = max(0, len(lines_all) - max_show)
            scroll = max(0, min(int(getattr(state, "receipt_lines_scroll", 0) or 0), max_scroll))
            step_y = 39 if scrollable else (42 if compact else 54)
            ly = vy + (55 if compact else 60)
            right_margin = 26 if scrollable else 16

            for idx, ln in enumerate(lines_all[scroll : scroll + max_show], start=scroll):
                lno = int(ln.get("line_no") or (idx + 1))
                is_dup = bool(ln.get("duplicate_hint"))
                px = vx + 14
                # 每条固定数字编号徽章（#1, #2, #3...），疑似重复行高亮橙红「重复」徽章
                num_bg = ROSE_SOFT if ln.get("problem") else (AMBER_SOFT if is_dup else CHESTNUT_SOFT)
                num_fg = ROSE if ln.get("problem") else (AMBER if is_dup else CHESTNUT)
                num_w = _draw_pill(draw, px, ly + (0 if compact else 1), str(lno), self.fonts.get(11), bg=num_bg, fg=num_fg, pad_x=5, h=19)
                px += num_w + 4

                if is_dup:
                    px += _draw_pill(draw, px, ly + (0 if compact else 1), "重复", self.fonts.get(11), bg=ROSE_SOFT, fg=ROSE, pad_x=5, h=19) + 4

                ln_reg = str(ln.get("region") or "").strip()
                ln_cust = str(ln.get("customer") or "").strip()
                ln_party = f"{ln_reg}·{ln_cust}" if (ln_reg and ln_cust) else (ln_reg or ln_cust)
                if multi_party and ln_party:
                    f_party = self.fonts.get(11, cache=False)
                    c_lbl = _truncate(draw, ln_party, f_party, 86 if is_dup else 96)
                    px += _draw_pill(draw, px, ly + (0 if compact else 1), c_lbl, f_party, bg=SKY_SOFT, fg=SKY_DARK, pad_x=5, h=19) + 4
                elif (not multi_party) and ln_reg and len(lines_all) == 1:
                    r_lbl = _truncate(draw, ln_reg, self.fonts.get(11), 60)
                    px += _draw_pill(draw, px, ly + (0 if compact else 1), r_lbl, self.fonts.get(11), bg=SKY_SOFT, fg=SKY_DARK, pad_x=5, h=19) + 4
                name_font = self.fonts.get(15 if compact else 17)
                name_txt = _truncate(draw, ln["variety_name"], name_font, max(56, vx + vw - right_margin - 96 - px))
                draw.text((px, ly), name_txt, font=name_font, fill=ROSE if ln.get("problem") else (AMBER if is_dup else INK))
                px += int(draw.textlength(name_txt, font=name_font)) + 5
                if ln.get("grade") and px < vx + vw - right_margin - 98:
                    px += _draw_pill(draw, px, ly + (0 if compact else 1), ln["grade"], self.fonts.get(11), bg=CHESTNUT_SOFT, fg=CHESTNUT, pad_x=5, h=19) + 4
                if ln.get("bag_color") and px < vx + vw - right_margin - 82:
                    bc_bg, bc_fg = BAG_COLOR_STYLES.get(ln["bag_color"], (SLATE_SOFT, SLATE))
                    _draw_pill(draw, px, ly + (0 if compact else 1), ln["bag_color"], self.fonts.get(11), bg=bc_bg, fg=bc_fg, dot_color=bc_fg, pad_x=5, h=19)

                qty_s = (
                    f"{ln['pack_qty']:g}袋 × {ln['bag_weight_jin']:g}斤 = {ln['base_qty']:g}斤"
                    if ln.get("pack_unit") == "袋" and ln.get("bag_weight_jin")
                    else f"{ln['base_qty']:g} {ln['base_unit']}"
                )
                if is_dup:
                    qty_s = f"{qty_s} · {ln['duplicate_hint']}"
                sub_font = self.fonts.get(12 if compact else 13)
                sub_max_w = max(80, vx + vw - right_margin - 90 - (vx + 16 + num_w + 2))
                draw.text((vx + 16 + num_w + 2, ly + (19 if compact else 26)), _truncate(draw, qty_s, sub_font, sub_max_w), font=sub_font, fill=ROSE if is_dup else INK_SUB)
                if draft["kind"] == "sale":
                    amt_font = self.fonts.get(15 if compact else 17)
                    amt_s = f"¥{ln['amount_cents']/100:,.2f}"
                    aw = draw.textlength(amt_s, font=amt_font)
                    draw.text((vx + vw - right_margin - aw, ly + (15 if compact else 22)), amt_s, font=amt_font, fill=EMERALD_DARK)
                ly += step_y

            if scrollable:
                # 右侧可视化滚动条（滑道 + 栗金滑块）
                tx1, tx2 = vx + vw - 14, vx + vw - 8
                ty1, ty2 = vy + 56, vy + vh - 86
                track_h = max(32, ty2 - ty1)
                draw.rounded_rectangle((tx1, ty1, tx2, ty2), radius=3, fill=SURFACE_ALT, outline=BORDER, width=1)
                thumb_h = max(24, int(round(track_h * (max_show / float(len(lines_all))))))
                thumb_y = ty1 + int(round((track_h - thumb_h) * (scroll / float(max_scroll))))
                draw.rounded_rectangle((tx1, thumb_y, tx2, thumb_y + thumb_h), radius=3, fill=CHESTNUT)
                rng_txt = f"第 {scroll + 1}-{scroll + max_show}/{len(lines_all)} 条 · 上下滑动查看 · 语音可改第几条"
                draw.text((vx + 16, vy + vh - 84), _truncate(draw, rng_txt, self.fonts.get(11), vw - 36), font=self.fonts.get(11), fill=CHESTNUT)

            # 底部汇总栏：硬拦截红底禁入账 / 软提示琥珀底可直接确认 / 正常浅灰底
            foot_bg = ROSE_SOFT if has_hard_block else (AMBER_SOFT if has_soft_warn else SURFACE_ALT)
            draw.rounded_rectangle((vx + 12, vy + vh - 68, vx + vw - 12, vy + vh - 12), radius=12, fill=foot_bg)
            if has_hard_block:
                draw.text((vx + 22, vy + vh - 58), _truncate(draw, f"拦截：{hard_probs[0]}", self.fonts.get(13), vw - 44), font=self.fonts.get(13), fill=ROSE)
                draw.text((vx + 22, vy + vh - 34), "请核对或取消，算术不符禁止入账", font=self.fonts.get(12), fill=INK_SUB)
            else:
                cnt_s = f"共{len(lines_all)}笔 · " if len(lines_all) > 1 else ""
                tot = (
                    f"{cnt_s}合计 {draft['total_base_qty']:g} 斤 · ¥{draft['total_amount_yuan']:,.2f}"
                    if draft["kind"] == "sale"
                    else f"{cnt_s}合计入库 {draft['total_base_qty']:g} 斤（不计销售额）"
                )
                draw.text((vx + 22, vy + vh - 58), _truncate(draw, tot, self.fonts.get(15), vw - 44), font=self.fonts.get(15), fill=INK)
                if has_dup:
                    nos_s = "、".join(str(n) for n in dup_nos)
                    tip = (
                        f"注意：第{nos_s}条今日已录疑似重复 · 点【删重复项】或【仍要入账】"
                        if len(dup_nos) < len(lines_all)
                        else f"注意：第{nos_s}条今日已录疑似重复 · 建议取消或点【仍要入账】"
                    )
                    draw.text((vx + 22, vy + vh - 34), _truncate(draw, tip, self.fonts.get(12), vw - 44), font=self.fonts.get(12), fill=ROSE)
                elif has_soft_warn:
                    w_list = [str(w).strip() for w in (draft.get("warnings") or []) if str(w or "").strip()]
                    if w_list and "Jev" not in w_list[0]:
                        soft_tip = f"提醒：{w_list[0]} · 无误可点确认"
                    else:
                        soft_tip = "提示：Jev 偏低，核对无误可直接点【整单确认】"
                    draw.text((vx + 22, vy + vh - 34), _truncate(draw, soft_tip, self.fonts.get(12), vw - 44), font=self.fonts.get(12), fill=AMBER)
                else:
                    draw.text((vx + 22, vy + vh - 34), "可直接说「确认入账」或点右侧【整单确认】", font=self.fonts.get(12), fill=CHESTNUT)

        elif row is not None and not state.receipt_busy and not state.receipt_preview_mode:
            has_prob = bool(row.get("problem"))
            accent = AMBER if has_prob else EMERALD
            _draw_shadow_card(draw, (vx, vy, vx + vw, vy + vh), radius=18, fill=SURFACE, outline=accent, outline_w=2)
            doc_no = row.get("doc_no") or f"#{row.get('id')}"
            _draw_pill(draw, vx + 14, vy + 14, f"待核单据 {doc_no}", self.fonts.get(14), bg=AMBER_SOFT if has_prob else EMERALD_SOFT, fg=accent, dot_color=accent, h=28)
            fields = [
                ("品名", str(row.get("item") or "缺失")),
                ("数量", f"{row.get('qty')} {row.get('unit') or '缺失'}"),
                ("单价", f"¥{row.get('price')}"),
                ("金额", f"¥{row.get('amount')}"),
            ]
            ly = vy + 58
            for k, v in fields:
                draw.text((vx + 18, ly), k, font=self.fonts.get(15), fill=INK_SUB)
                draw.text((vx + 86, ly), v, font=self.fonts.get(17), fill=INK)
                ly += 38
            if has_prob:
                draw.text((vx + 18, vy + 240), _truncate(draw, f"提示：{row['problem']}", self.fonts.get(13), vw - 36), font=self.fonts.get(13), fill=ROSE)
        else:
            # 识别期间定格刚拍下的高清原图并展示实时分步进度，彻底消除“相机取景准备中”假卡顿
            show_rgb = camera_rgb if camera_rgb is not None else (state.receipt_frozen_rgb if state.receipt_busy else None)
            show_size = camera_size if camera_size is not None else (state.receipt_frozen_size if state.receipt_busy else None)
            self._paste_camera_preview(im, draw, (vx, vy, vx + vw, vy + vh), show_rgb, show_size, border_color=CHESTNUT if state.receipt_busy else BORDER)
            gx1, gy1, gx2, gy2 = vx + 26, vy + 46, vx + vw - 26, vy + vh - 22
            c_guide = AMBER if state.receipt_busy else EMERALD
            arm = 24
            for cx, cy, dx, dy in ((gx1, gy1, 1, 1), (gx2, gy1, -1, 1), (gx1, gy2, 1, -1), (gx2, gy2, -1, -1)):
                draw.line((cx, cy, cx + dx * arm, cy), fill=c_guide, width=3)
                draw.line((cx, cy, cx, cy + dy * arm), fill=c_guide, width=3)
            hint = (
                state.receipt_stage_text or "正在识别 1600×900 单据，请稍候…"
                if state.receipt_busy
                else ("对准整张单 · 按侧边实体键或点右侧拍照" if state.key_available else "所见即所得 · 整张单对准框内即拍")
            )
            draw.rounded_rectangle((vx + 10, vy + 10, vx + vw - 10, vy + 38), radius=14, fill=DARK_GLASS)
            draw.text((vx + 22, vy + 16), _truncate(draw, hint, self.fonts.get(13), vw - 44), font=self.fonts.get(13), fill=SURFACE)
            if state.receipt_busy and show_rgb is not None:
                # 画面中央磨砂识别进度胶囊（可一眼确认定格照片是否清晰，同时提示已可移开单据）
                draw.rounded_rectangle((vx + 28, vy + vh // 2 - 22, vx + vw - 28, vy + vh // 2 + 24), radius=16, fill=DARK_GLASS)
                draw.ellipse((vx + 42, vy + vh // 2 - 5, vx + 52, vy + vh // 2 + 5), fill=AMBER)
                st_line = _truncate(draw, state.receipt_stage_text or "已拍下原图 · 识别中…", self.fonts.get(14), vw - 98)
                draw.text((vx + 60, vy + vh // 2 - 9), st_line, font=self.fonts.get(14), fill=SURFACE)
            # 左下角 1600×900 高清分辨率徽章
            _draw_pill(draw, vx + 12, vy + vh - 34, "1600×900 HD+", self.fonts.get(11), bg=DARK_GLASS, fg=SURFACE, pad_x=8, h=24)
            # 六轴陀螺仪防抖稳拍徽章（右下角）
            if state.imu_available and not state.receipt_busy:
                st_txt = "已端稳 · 可拍" if state.imu_steady else "晃动 · 请端稳"
                st_bg = EMERALD_SOFT if state.imu_steady else AMBER_SOFT
                st_fg = EMERALD_DARK if state.imu_steady else AMBER
                st_dot = EMERALD if state.imu_steady else AMBER
                _draw_pill(draw, vx + vw - 122, vy + vh - 34, st_txt, self.fonts.get(12), bg=st_bg, fg=st_fg, dot_color=st_dot, pad_x=8, h=24)

        # 左下方实时销售摘要白卡
        _draw_shadow_card(draw, (16, 382, 416, 458), radius=16, fill=SURFACE, outline=BORDER)
        draw.text((28, 392), f"今日已确认销售  ¥{state.metrics['confirmed_sales_yuan']:,.2f}  ·  待核 {state.metrics['pending_receipts']} 笔", font=self.fonts.get(14), fill=EMERALD_DARK)
        draw.text((28, 422), _truncate(draw, state.receipt_last_msg, self.fonts.get(14), 374), font=self.fonts.get(14), fill=INK_SUB)

    def _render_stock(self, draw: ImageDraw.ImageDraw, state: PineaKeeperState) -> None:
        _draw_shadow_card(draw, (16, 70, 624, 344), radius=18, fill=SURFACE, outline=BORDER)
        draw.text((34, 84), "门店板栗实时现货", font=self.fonts.get(19), fill=INK)
        _draw_pill(draw, 210, 85, "1B取货入库 · 2A欠库提醒", self.fonts.get(12), bg=CHESTNUT_SOFT, fg=CHESTNUT, pad_x=10, h=22)
        draw.line((30, 118, 610, 118), fill=BORDER, width=1)

        items = state.metrics.get("stock_items") or []
        if not items:
            draw.text((34, 152), "当前暂无库房取货或销售流水", font=self.fonts.get(18), fill=INK_MID)
            draw.text((34, 194), "试试直接对设备说：", font=self.fonts.get(14), fill=INK_SUB)
            _draw_pill(draw, 34, 224, "“从冻库取了 8 袋 100 斤装迁西板栗大标”", self.fonts.get(14), bg=SURFACE_ALT, fg=CHESTNUT, pad_x=12, h=30)
            _draw_pill(draw, 34, 264, "“今天老王要了 6 袋 50 斤装迁西大标，900 块”", self.fonts.get(14), bg=SURFACE_ALT, fg=EMERALD_DARK, pad_x=12, h=30)
            return

        off = state.stock_page_offset % len(items)
        page_items = items[off : off + 4]
        ly = 128
        for it in page_items:
            bal = float(it["balance"])
            is_short = bal < 0
            row_bg = ROSE_SOFT if is_short else SURFACE_ALT
            draw.rounded_rectangle((30, ly, 610, ly + 46), radius=12, fill=row_bg)

            # 品种名 + 大/中/小标 + 彩色口袋胶囊
            name = it["variety_name"]
            draw.text((44, ly + 12), name, font=self.fonts.get(17), fill=INK)
            px = 44 + int(draw.textlength(name, font=self.fonts.get(17))) + 10
            if it.get("grade"):
                px += _draw_pill(draw, px, ly + 12, it["grade"], self.fonts.get(12), bg=CHESTNUT_SOFT, fg=CHESTNUT, pad_x=8, h=22) + 6
            if it.get("bag_color"):
                bc_bg, bc_fg = BAG_COLOR_STYLES.get(it["bag_color"], (SLATE_SOFT, SLATE))
                _draw_pill(draw, px, ly + 12, it["bag_color"], self.fonts.get(12), bg=bc_bg, fg=bc_fg, dot_color=bc_fg, pad_x=8, h=22)

            # 右侧结存数字或欠库告警
            if is_short:
                val = f"欠库 {abs(bal):g}{it['base_unit']} · 待补取货"
                vw = draw.textlength(val, font=self.fonts.get(15))
                draw.text((596 - vw, ly + 13), val, font=self.fonts.get(15), fill=ROSE)
            else:
                val = f"现货 {bal:g} {it['base_unit']}"
                vw = draw.textlength(val, font=self.fonts.get(17))
                draw.text((596 - vw, ly + 12), val, font=self.fonts.get(17), fill=EMERALD_DARK)
            ly += 52

    def _render_catalog(self, draw: ImageDraw.ImageDraw, state: PineaKeeperState) -> None:
        cat = self._catalog()
        varieties = cat.get("varieties", [])
        _draw_shadow_card(draw, (16, 70, 624, 354), radius=18, fill=SURFACE, outline=BORDER)
        draw.text((34, 84), "板栗品种与口袋预设词典", font=self.fonts.get(19), fill=INK)
        weights = "/".join(str(w) for w in cat.get("common_bag_weights_jin", [30, 50, 100]))
        grades = "/".join(cat.get("grades", ["大标", "中标", "小标"]))
        _draw_pill(draw, 286, 85, f"{grades}  |  {weights}斤/袋", self.fonts.get(12), bg=VIOLET_SOFT, fg=VIOLET, pad_x=10, h=22)
        draw.line((30, 118, 610, 118), fill=BORDER, width=1)

        off = state.catalog_page_offset % max(1, len(varieties))
        ly = 124
        for v in varieties[off : off + 4]:
            draw.rounded_rectangle((30, ly, 610, ly + 44), radius=12, fill=SURFACE_ALT)
            draw.text((44, ly + 11), v["name"], font=self.fonts.get(17), fill=INK)
            col_name = v.get("default_bag_color") or "白袋"
            bc_bg, bc_fg = BAG_COLOR_STYLES.get(col_name, (SLATE_SOFT, SLATE))
            _draw_pill(draw, 166, ly + 11, col_name, self.fonts.get(12), bg=bc_bg, fg=bc_fg, dot_color=bc_fg, pad_x=8, h=22)
            al = "别名：" + " / ".join(v.get("aliases", [])[:4])
            draw.text((254, ly + 13), _truncate(draw, al, self.fonts.get(13), 344), font=self.fonts.get(13), fill=INK_SUB)
            ly += 49

        draw.text((34, 326), f"共预设 {len(varieties)} 个品种（第 {off//4 + 1} 页），已自动同步至 O5 语音与 OCR 引擎", font=self.fonts.get(12), fill=INK_SUB)

    def _render_patrol(
        self,
        im: Image.Image,
        draw: ImageDraw.ImageDraw,
        state: PineaKeeperState,
        now: float,
        camera_rgb: Optional[bytes] = None,
        camera_size: Optional[tuple[int, int]] = None,
    ) -> None:
        if state.patrol_verify_active:
            vx, vy, vw, vh = 16, 70, 400, 300
            faces = state.attendance_faces or []
            p_cnt = state.attendance_person_count
            matched_id = state.attendance_matched_staff_id
            if matched_id:
                border_c = EMERALD
            elif p_cnt > 1 or (p_cnt == 1 and not matched_id):
                border_c = ROSE
            else:
                border_c = AMBER
            self._paste_camera_preview(im, draw, (vx, vy, vx + vw, vy + vh), camera_rgb, camera_size, border_color=border_c)
            if faces and camera_size:
                sx, sy = vw / float(camera_size[0]), vh / float(camera_size[1])
                for fc in faces:
                    bx, by, bw, bh = fc["box"]
                    rx1, ry1 = vx + int(bx * sx), vy + int(by * sy)
                    rx2, ry2 = rx1 + max(16, int(bw * sx)), ry1 + max(16, int(bh * sy))
                    known = bool(fc.get("known") and fc.get("staff_id"))
                    box_col = EMERALD if known else ROSE
                    draw.rounded_rectangle((rx1, ry1, rx2, ry2), radius=10, outline=box_col, width=3)
                    pts = fc.get("points") or []
                    for pi in range(0, len(pts) - 1, 2):
                        px, py = vx + int(pts[pi] * sx), vy + int(pts[pi + 1] * sy)
                        draw.ellipse((px - 2, py - 2, px + 2, py + 2), fill=box_col)
                    if known:
                        sid = str(fc["staff_id"])
                        sname = state.staff_name_by_id(sid)
                        pct = int(round(float(fc.get("score") or 0.0) * 100))
                        tag_txt = f"{sid} {sname} · {pct}%"
                    else:
                        tag_txt = "未录入人员 · 拒绝解除"
                    ty = max(vy + 44, ry1 - 24)
                    _draw_pill(draw, max(vx + 6, min(vx + vw - 140, rx1)), ty, tag_txt, self.fonts.get(12), bg=DARK_GLASS, fg=SURFACE, dot_color=box_col, pad_x=7, h=22)

            if matched_id:
                sname = state.staff_name_by_id(matched_id)
                pct = int(round(state.attendance_matched_score * 100))
                pill_txt = f"核验通过 {matched_id} {sname} ({pct}%) · 正在解除"
                dot_c = EMERALD
            elif p_cnt == 1:
                pill_txt = "未录入员工人脸 · 拒绝关闭闭店值守"
                dot_c = ROSE
            elif p_cnt > 1:
                pill_txt = f"检测到 {p_cnt} 人 · 请单人正对镜头验证"
                dot_c = ROSE
            else:
                pill_txt = "关闭闭店值守 · 请已录入员工正对镜头"
                dot_c = AMBER
            draw.rounded_rectangle((vx + 10, vy + 10, vx + vw - 10, vy + 40), radius=15, fill=DARK_GLASS)
            draw.ellipse((vx + 22, vy + 20, vx + 32, vy + 30), fill=dot_c)
            draw.text((vx + 40, vy + 17), _truncate(draw, pill_txt, self.fonts.get(13), vw - 60), font=self.fonts.get(13), fill=SURFACE)

            _draw_shadow_card(draw, (16, 382, 416, 458), radius=16, fill=SURFACE, outline=AMBER, outline_w=2)
            rem_s = max(0, int(round(state.patrol_verify_until - now))) if state.patrol_verify_until > 0 else 0
            w_p = _draw_pill(draw, 28, 392, "员工人脸核验解除", self.fonts.get(12), bg=AMBER_SOFT, fg=AMBER, pad_x=8, h=22)
            _draw_pill(draw, 28 + w_p + 6, 392, f"剩余 {rem_s}s", self.fonts.get(12), bg=SLATE_SOFT, fg=INK_SUB, pad_x=8, h=22)
            draw.text((28, 424), _truncate(draw, state.patrol_verify_msg, self.fonts.get(14), 374), font=self.fonts.get(14), fill=INK)
            return

        _draw_shadow_card(draw, (16, 70, 624, 322), radius=18, fill=SURFACE, outline=BORDER)
        ic_cx, ic_cy = 52, 108
        draw.ellipse((ic_cx - 20, ic_cy - 20, ic_cx + 20, ic_cy + 20), fill=VIOLET_SOFT)
        _draw_icon(draw, "patrol", ic_cx, ic_cy, VIOLET, size=20)
        draw.text((86, 94), "闭店自主值守", font=self.fonts.get(20), fill=INK)
        status_txt = "运行中 · 每1分钟抽样" if state.patrol_auto_running else "待命 · 解除需值守口令"
        _draw_pill(
            draw, 224, 96, status_txt, self.fonts.get(12),
            bg=EMERALD_SOFT if state.patrol_auto_running else SLATE_SOFT,
            fg=EMERALD_DARK if state.patrol_auto_running else SLATE,
            dot_color=EMERALD if state.patrol_auto_running else SLATE,
            h=24,
        )
        draw.line((30, 140, 610, 140), fill=BORDER, width=1)

        # 四项柔和信息行（含六轴物理防搬动 + 前置补光频闪 + VoxCPM2/MeloTTS 双层告警语音状态）
        imu_txt = state.imu_patrol_status if state.imu_available else "当前环境未检测到板载六轴 IMU"
        if "告警" not in imu_txt:
            extras = []
            if state.fill_light_available:
                extras.append("补光频闪")
            if state.offline_tts_ready and state.alarm_voice_label:
                extras.append(state.alarm_voice_label)
            if extras:
                imu_txt = f"{imu_txt} · {'+'.join(extras)}"
        rows = [
            ("最近巡检结果", f"{state.metrics['last_patrol']}   |   今日告警 {state.metrics['patrol_alerts']} 次"),
            ("时段检测策略", "模拟闭店模式（不修改系统时钟）" if state.patrol_sim_night else "真实闭店窗（17:30 - 次日 04:45）"),
            ("六轴防搬动", imu_txt),
            ("当前状态说明", state.patrol_last_msg),
        ]
        ly = 148
        for k, v in rows:
            is_imu_alert = k == "六轴防搬动" and "告警" in v
            draw.rounded_rectangle((30, ly, 610, ly + 36), radius=10, fill=ROSE_SOFT if is_imu_alert else SURFACE_ALT)
            draw.text((44, ly + 9), k, font=self.fonts.get(13), fill=ROSE if is_imu_alert else INK_SUB)
            draw.text((156, ly + 9), _truncate(draw, v, self.fonts.get(14), 442), font=self.fonts.get(14), fill=ROSE if is_imu_alert else INK)
            ly += 42

    def _render_web(self, draw: ImageDraw.ImageDraw, state: PineaKeeperState) -> None:
        ws = state.web_status or {}
        running = bool(ws.get("running"))
        _draw_shadow_card(draw, (16, 70, 412, 458), radius=18, fill=SURFACE, outline=BORDER)

        if not running:
            ic_cx, ic_cy = 54, 114
            draw.ellipse((ic_cx - 22, ic_cy - 22, ic_cx + 22, ic_cy + 22), fill=SLATE_SOFT)
            _draw_icon(draw, "globe", ic_cx, ic_cy, SLATE, size=22)
            draw.text((88, 96), "局域网网页工作台", font=self.fonts.get(20), fill=INK)
            _draw_pill(draw, 88, 124, "已关闭 · 外部端口未开放", self.fonts.get(12), bg=SLATE_SOFT, fg=SLATE, dot_color=SLATE, h=22)
            draw.line((32, 162, 396, 162), fill=BORDER, width=1)
            tips = [
                "• 手机/电脑大屏查流水、导出 Excel 对账",
                "• 精细编辑草稿错字、手工补录取货与销售",
                "• 在线增删板栗品种、大中小标与口袋词典",
                "• 支持手机扫码免输口令＋6 位动态口令",
                "• 默认关闭，点右侧【开启网页服务】启用",
            ]
            ty = 182
            for t in tips:
                draw.text((34, ty), t, font=self.fonts.get(14), fill=INK_MID)
                ty += 40
            return

        # 开启状态：上方紧凑状态栏 + 左侧清晰可扫二维码 + 右侧 6 位口令与网址
        draw.text((32, 82), "网页工作台已开启", font=self.fonts.get(18), fill=INK)
        _draw_pill(
            draw, 196, 83,
            f"在线 {int(ws.get('active_sessions', 0))} 人",
            self.fonts.get(12), bg=EMERALD_SOFT, fg=EMERALD_DARK, dot_color=EMERALD, h=22,
        )
        draw.line((30, 114, 398, 114), fill=BORDER, width=1)

        # 绘制纯白静区 + 高对比度 QR 码（方便手机直接扫码免输口令）
        qr_url = str(ws.get("qr_url") or ws.get("url") or "")
        mat = self._qr_matrix(qr_url)
        qr_box_x, qr_box_y, qr_box_sz = 32, 128, 196
        draw.rounded_rectangle(
            (qr_box_x, qr_box_y, qr_box_x + qr_box_sz, qr_box_y + qr_box_sz),
            radius=12, fill=SURFACE, outline=BORDER, width=1,
        )
        if mat:
            n = len(mat)
            quiet = 3
            cell = max(2, (qr_box_sz - 12) // (n + quiet * 2))
            total_px = cell * n
            ox = qr_box_x + (qr_box_sz - total_px) // 2
            oy = qr_box_y + (qr_box_sz - total_px) // 2
            for r_i, row in enumerate(mat):
                for c_i, on in enumerate(row):
                    if on:
                        x0 = ox + c_i * cell
                        y0 = oy + r_i * cell
                        draw.rectangle((x0, y0, x0 + cell - 1, y0 + cell - 1), fill=INK)

        # 二维码右侧：6 位一次性口令（3 分钟倒计时 / 已使用 / 已过期状态清晰标识）
        pin = str(ws.get("pin") or "------")
        pin_state = str(ws.get("pin_state") or "active")
        rem_sec = max(0, int(ws.get("pin_remaining_sec") or 0))
        pin_fmt = f"{pin[:3]} {pin[3:]}" if len(pin) == 6 else pin
        draw.text((242, 128), "电脑一次性 6 位口令", font=self.fonts.get(13), fill=INK_SUB)
        if pin_state == "used":
            draw.rounded_rectangle((240, 150, 398, 204), radius=12, fill=ROSE_SOFT, outline=ROSE, width=1)
            u_txt = "已使用失效"
            uw = draw.textlength(u_txt, font=self.fonts.get(22))
            draw.text((240 + (158 - uw) / 2, 165), u_txt, font=self.fonts.get(22), fill=ROSE)
            _draw_pill(draw, 240, 210, "请点右侧【换新口令】", self.fonts.get(12), bg=ROSE_SOFT, fg=ROSE, pad_x=8, h=22)
        elif pin_state == "expired":
            draw.rounded_rectangle((240, 150, 398, 204), radius=12, fill=ROSE_SOFT, outline=ROSE, width=1)
            e_txt = "已过期失效"
            ew = draw.textlength(e_txt, font=self.fonts.get(22))
            draw.text((240 + (158 - ew) / 2, 165), e_txt, font=self.fonts.get(22), fill=ROSE)
            _draw_pill(draw, 240, 210, "超3分钟 · 请换新口令", self.fonts.get(12), bg=ROSE_SOFT, fg=ROSE, pad_x=8, h=22)
        else:
            draw.rounded_rectangle((240, 150, 398, 204), radius=12, fill=CHESTNUT_SOFT, outline=CHESTNUT, width=1)
            f_pin = self.fonts.get(28, cache=False)
            pw = draw.textlength(pin_fmt, font=f_pin)
            draw.text((240 + (158 - pw) / 2, 162), pin_fmt, font=f_pin, fill=CHESTNUT)
            mm, ss = divmod(rem_sec, 60)
            low_t = rem_sec <= 30
            _draw_pill(
                draw,
                240,
                210,
                f"单次有效 · 剩 {mm:02d}:{ss:02d}",
                self.fonts.get(12),
                bg=AMBER_SOFT if low_t else EMERALD_SOFT,
                fg=AMBER if low_t else EMERALD_DARK,
                pad_x=8,
                h=22,
            )

        draw.text((242, 242), "手机扫码自动登录", font=self.fonts.get(14), fill=EMERALD_DARK)
        draw.text((242, 264), "扫码单次有效" if ws.get("qr_url") else "扫码失效，请换新", font=self.fonts.get(13), fill=INK_SUB)
        draw.text((242, 290), "口令用一次或3分过期", font=self.fonts.get(12), fill=INK_SUB)
        draw.text((242, 308), "需点【换新口令】刷新", font=self.fonts.get(12), fill=INK_SUB)

        # 底部清晰展示局域网网址
        url_txt = str(ws.get("url") or "")
        draw.rounded_rectangle((32, 342, 398, 396), radius=12, fill=SURFACE_ALT, outline=BORDER, width=1)
        draw.text((44, 349), "局域网访问地址（同 Wi-Fi）", font=self.fonts.get(12), fill=INK_SUB)
        f_url = self.fonts.get(16, cache=False)
        draw.text((44, 369), _truncate(draw, url_txt, f_url, 342), font=f_url, fill=SKY_DARK)
        draw.text((34, 412), "支持导出对账 CSV · 门店位置设置 · 一键重置演示库", font=self.fonts.get(13), fill=INK_SUB)

    def _render_location(self, draw: ImageDraw.ImageDraw, state: PineaKeeperState) -> None:
        wx = state.weather or {}
        conf = bool(wx.get("configured"))
        _draw_shadow_card(draw, (16, 72, 624, 196), radius=16, fill=SURFACE, outline=EMERALD if conf else AMBER)
        _draw_icon(draw, "weather", 40, 98, SKY if conf else AMBER, size=20)
        draw.text((60, 86), "门店位置与当地天气", font=self.fonts.get(19), fill=INK)
        if conf:
            loc_tag = f"当前位置：{wx.get('display_name') or wx.get('location')}"
            _draw_pill(draw, 248, 86, _truncate(draw, loc_tag, self.fonts.get(12), 200), self.fonts.get(12), bg=EMERALD_SOFT, fg=EMERALD_DARK, dot_color=EMERALD, h=24)
        else:
            _draw_pill(draw, 248, 86, "尚未设置门店位置", self.fonts.get(12), bg=AMBER_SOFT, fg=AMBER, dot_color=AMBER, h=24)

        draw.line((30, 120, 610, 120), fill=BORDER, width=1)
        if conf and wx.get("has_weather"):
            hum = f" · 湿度 {wx['humidity']}%" if wx.get("humidity") is not None else ""
            f_time = str(wx.get("fetched_at") or "")[11:16]
            line1 = f"当日天气：{wx.get('summary', '')}{hum}" + (f"（{f_time} 更新）" if f_time else "")
            draw.text((32, 130), _truncate(draw, line1, self.fonts.get(15), 576), font=self.fonts.get(15), fill=INK)
        elif conf:
            draw.text((32, 130), "位置已保存，点击下方【立即刷新天气】拉取当地实时天气", font=self.fonts.get(14), fill=INK_MID)
        else:
            draw.text((32, 130), "请点选下方城市，或直接语音说「把门店位置设为迁西」/ 网页自定义", font=self.fonts.get(14), fill=CHESTNUT)

        # 早 / 中 / 晚 自动查询状态胶囊
        slots = set(wx.get("today_slots") or ())
        draw.text((32, 164), "每日自动查询：", font=self.fonts.get(13), fill=INK_SUB)
        px = 132
        for code, lbl in (("morning", "早 05-10点"), ("noon", "中 11-16点"), ("evening", "晚 17-23点")):
            done = code in slots
            txt = f"{lbl} 已查" if done else f"{lbl} 待查"
            px += _draw_pill(
                draw,
                px,
                160,
                txt,
                self.fonts.get(12),
                bg=EMERALD_SOFT if done else SURFACE_ALT,
                fg=EMERALD_DARK if done else INK_SUB,
                dot_color=EMERALD if done else INK_FAINT,
                pad_x=8,
                h=24,
            ) + 8
