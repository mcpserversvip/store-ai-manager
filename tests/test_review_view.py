"""X06 本地触屏替代复核命令回归（仅离线界面与触摸状态机，不宣称实机触屏）。

覆盖：独占前景与原厂占屏不抢占、触点边界判定、连点防抖不二次写入、界面切换失焦停用确认、
旧版/过期卡片/超时拒绝写入且不改正式库、确认后重读库刷新、重拍作废旧页、取消及已拣拦截、SVG 截图。
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from board import review_view as rv
from scripts import review_order
from src import reservations, stock


class FakeMono:
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class ReviewViewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db_path = self.folder / "order.db"
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

        # 基线：实有 2 箱，P03 草稿 2 箱 v1
        stock.record_move(self.conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(self.conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(self.conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱",
                                       channel="phone", delivery="logistics")

    def _center(self, btn: str):
        r = rv.BUTTONS[btn]
        return r.x + r.w // 2, r.y + r.h // 2

    def _db_row(self):
        return dict(self.conn.execute("SELECT * FROM reservations WHERE order_ref='P03'").fetchone())

    def test_native_occupied_never_steals_screen_and_falls_back_cli(self):
        # 反例：屏幕由原厂占用时不抢占，回退本机复核命令；点击不写入
        clock = FakeMono()
        view = rv.ReviewView(
            self.db_path, "P03", operator="店员甲",
            native_screen_occupied=lambda: True, clock=clock,
        )
        ev = view.acquire_foreground()
        self.assertEqual(ev["event"], "acquire_yielded")
        self.assertFalse(view.has_focus)
        self.assertFalse(view.button_states()["confirm"])
        self.assertIn("scripts/review_order.py", ev["fallback_cli"])

        tap = view.handle_touch(*self._center("confirm"))
        self.assertEqual(tap["event"], "touch_rejected")
        self.assertEqual(self._db_row()["state"], "draft")

    def test_confirm_refreshes_from_db_and_rapid_double_tap_never_double_writes(self):
        # 验收：正常点击确认→重读库刷新；连点防抖且后续重复点击不能二次写入
        clock = FakeMono()
        view = rv.ReviewView(self.db_path, "P03", operator="店员甲", clock=clock, debounce_sec=0.8)
        view.acquire_foreground()
        self.assertTrue(view.button_states()["confirm"])

        # 离线截图输出核验
        shot = view.save_screenshot(self.folder / "before_confirm.svg")
        svg = shot.read_text(encoding="utf-8")
        self.assertIn("P03", svg)
        self.assertIn("v1", svg)
        self.assertIn("确认预留", svg)

        # 首次确认
        e1 = view.handle_touch(*self._center("confirm"))
        self.assertEqual(e1["event"], "confirmed")
        self.assertEqual(e1["state"], "confirmed")
        self.assertEqual(view.card["state"], "confirmed")  # 已重读库刷新
        self.assertFalse(view.button_states()["confirm"])  # 已确认后按钮自动停用
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)

        # 0.2s 后快速连点：防抖拦截
        clock.advance(0.2)
        e2 = view.handle_touch(*self._center("confirm"))
        self.assertEqual(e2["event"], "touch_debounced")

        # 2.0s 后再点：按钮已停用，拒绝再次写入；库存保持 0
        clock.advance(2.0)
        e3 = view.handle_touch(*self._center("confirm"))
        self.assertEqual(e3["event"], "touch_rejected")
        self.assertEqual(e3["reason"], "button_disabled")
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)

    def test_touch_boundary_edges_strict(self):
        # 验收：触点边界严格判定（左闭右开，外侧/右边缘/下边缘/空白/屏幕外均忽略，不写入）
        clock = FakeMono()
        view = rv.ReviewView(self.db_path, "P03", operator="店员甲", clock=clock)
        view.acquire_foreground()
        r = rv.BUTTONS["confirm"]
        for bad_pt in (
            (r.x - 1, r.y),            # 左外侧
            (r.x, r.y - 1),            # 上外侧
            (r.x + r.w, r.y),          # 右边界外（右开）
            (r.x, r.y + r.h),          # 下边界外（下开）
            (10, 10),                  # 空白区域
            (-5, 300),                 # 屏幕外
            (999, 999),                # 屏幕外
        ):
            ev = view.handle_touch(*bad_pt)
            self.assertEqual(ev["event"], "touch_ignored", f"误命中边界点 {bad_pt}")
        self.assertEqual(self._db_row()["state"], "draft")

        # 右下最内角像素有效命中
        ok = view.handle_touch(r.x + r.w - 1, r.y + r.h - 1)
        self.assertEqual(ok["event"], "confirmed")

    def test_focus_loss_disables_confirm_and_recapture_invalidates_old_card(self):
        # 反例：失去前台立即停用确认并回到本机复核流程；重拍作废旧页
        clock = FakeMono()
        recaptured = []
        view = rv.ReviewView(
            self.db_path, "P03", operator="店员甲",
            on_recapture=recaptured.append, clock=clock,
        )
        view.acquire_foreground()
        lost = view.on_focus_lost("alt_tab")
        self.assertEqual(lost["event"], "focus_lost")
        self.assertFalse(view.button_states()["confirm"])
        self.assertIn("scripts/review_order.py", lost["fallback_cli"])

        # 失焦后点击确认被拒，库不变
        rej = view.handle_touch(*self._center("confirm"))
        self.assertEqual(rej["event"], "touch_rejected")
        self.assertEqual(rej["reason"], "no_foreground_focus")
        self.assertEqual(self._db_row()["state"], "draft")

        # 重新回到前台并点重拍 → 旧页作废，随后点确认被拒（须重新加载）
        view.acquire_foreground()
        rec = view.handle_touch(*self._center("recapture"))
        self.assertEqual(rec["event"], "recapture")
        self.assertEqual(recaptured, ["P03"])
        self.assertFalse(view.button_states()["confirm"])
        clock.advance(1.0)
        rej2 = view.handle_touch(*self._center("confirm"))
        self.assertEqual(rej2["event"], "touch_rejected")
        self.assertEqual(rej2["reason"], "recapture_requested")
        self.assertEqual(self._db_row()["state"], "draft")

    def test_stale_version_card_and_timeout_never_mutate_db(self):
        # 验收：过期卡片（库里已改版 v1→v2）与未确认超时均不能写入正式记录
        clock = FakeMono()
        view = rv.ReviewView(self.db_path, "P03", operator="店员甲", clock=clock, card_timeout_sec=30.0)
        view.acquire_foreground()
        self.assertEqual(view.card["version"], 1)

        # 另一端改版成 v2（数量改为 1 箱）
        review_order.edit_order(self.conn, "P03", version=1, operator="店员乙", qty=1)

        # 旧卡片点确认：J01 拒旧版，页面刷新为 v2 draft，库保持 draft
        rej = view.handle_touch(*self._center("confirm"))
        self.assertEqual(rej["event"], "confirm_rejected")
        self.assertEqual(rej["attempted_version"], 1)
        self.assertEqual(rej["refreshed_version"], 2)
        self.assertEqual(self._db_row()["state"], "draft")

        # 超过 card_timeout_sec 未操作：卡片自动过期，点确认拒绝，库仍 draft
        clock.advance(31.0)
        self.assertTrue(view.is_expired())
        self.assertFalse(view.button_states()["confirm"])
        rej_to = view.handle_touch(*self._center("confirm"))
        self.assertEqual(rej_to["event"], "touch_rejected")
        self.assertEqual(rej_to["reason"], "card_timeout")
        self.assertEqual(self._db_row()["state"], "draft")

    def test_cancel_and_unauthorized_guard(self):
        # 取消经 J01 生效；未授权时所有按钮禁用
        clock = FakeMono()
        unauth = rv.ReviewView(self.db_path, "P03", operator="店员甲", auth_active=False, clock=clock)
        unauth.acquire_foreground()
        self.assertEqual(unauth.button_states(), {"confirm": False, "recapture": False, "cancel": False})
        self.assertEqual(unauth.handle_touch(*self._center("confirm"))["reason"], "unauthorized")

        view = rv.ReviewView(self.db_path, "P03", operator="店员甲", auth_active=True, clock=clock)
        view.acquire_foreground()
        ev = view.handle_touch(*self._center("cancel"))
        self.assertEqual(ev["event"], "cancelled")
        self.assertEqual(self._db_row()["state"], "cancelled")
        self.assertEqual(view.card["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
