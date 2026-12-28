#!/usr/bin/env python3
"""v0.2.2 性能优化回归与一致性测试：字形缓存、词典缓存、索引与批量读、查重边界、无锁看板快照与网页缓存。"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from PIL import ImageFont

from board import pineakeeper as app
from board import pineakeeper_ui as ui
from board import pineakeeper_web as web
from board.pineakeeper_render import FontKit, ModernRenderer, _GlyphCache
from src import chestnut_ops as ops


class TestPerformanceV022(unittest.TestCase):
    def test_glyph_cache_pixel_exact_bounded_and_no_sensitive_text(self) -> None:
        # 确认不修改 Pillow 全局类方法
        self.assertFalse(hasattr(ImageFont.FreeTypeFont.getmask2, "cache_info"))
        self.assertFalse(hasattr(ImageFont.FreeTypeFont.getlength, "cache_info"))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            cat = ops.load_catalog()
            d1 = ops.create_draft(
                db_path,
                kind="sale",
                lines=[
                    dict(variety="迁西板栗", grade="大标", qty=100, unit="斤", amount=1600, customer="机密客户张三", region="内江"),
                    dict(variety="云南板栗", grade="中标", qty=50, unit="斤", amount=650, customer="李四批发部", region="资阳"),
                ],
                catalog=cat,
            )
            clock = [1000.0]
            day = datetime(2026, 12, 28, 10, 30, 0, tzinfo=ops.SHANGHAI)
            state = ui.PineaKeeperState(db_path, enable_stock=True, roster=[], clock=lambda: clock[0], now_fn=lambda: day)
            state.pin_stage = ""
            state.voice_state = "online"
            state.stall_drafts_list = [d1]
            state.web_status = {
                "running": True,
                "url": "http://192.168.31.13:8088",
                "qr_url": "http://192.168.31.13:8088/?token=secret123456",
                "pin": "482910",
                "pin_state": "active",
                "pin_remaining_sec": 120,
                "active_sessions": 1,
            }
            camera = bytes((31, 72, 53)) * (640 * 480)

            r_cached = ModernRenderer(app.FONT_PATH)
            r_raw = ModernRenderer(app.FONT_PATH)
            r_raw.fonts = FontKit(app.FONT_PATH, enable_glyph_cache=False)

            scenarios = [
                ("home", False, "语音待命 · 喊你好松果", 0.0),
                ("home", False, "这是一段非常长的实时语音转写内容，用来验证超长句单次滚动与不进入字形缓存机制是否完全正常。", 1005.0),
                ("home", True, "播报：已确认入账内江李三哥一千六百元。", 1005.0),
                ("stock", False, "库存页", 0.0),
                ("receipt", False, "拍单核账", 0.0),
                ("attendance", False, "打卡页", 0.0),
                ("web", False, "网页页", 0.0),
            ]
            for idx, (page, modal_open, ticker, hi_until) in enumerate(scenarios):
                state.page = page
                state.voice_modal_open = modal_open
                state.voice_ticker = ticker
                state.voice_ticker_updated_at = 999.0
                state.voice_highlight_until = hi_until
                state.metrics["confirmed_count"] = idx
                clock[0] = 1000.0 + idx * 0.37
                im_c = r_cached.render(state, camera_rgb=camera, camera_size=(640, 480))
                im_r = r_raw.render(state, camera_rgb=camera, camera_size=(640, 480))
                self.assertEqual(im_c.tobytes(), im_r.tobytes(), f"pixel mismatch on scenario {idx} ({page})")

            # 再次渲染首页，确认缓存命中生效
            state.page = "home"
            state.voice_modal_open = False
            state.voice_ticker = "语音待命"
            state.voice_highlight_until = 0.0
            r_cached.render(state)
            st = r_cached.fonts.glyph_cache.stats()
            self.assertGreater(st["mask_hits"], 0)
            self.assertGreater(st["length_hits"], 0)

            # 验证口令、局域网网址、客户名、长语音转写未进入字形缓存
            cached_texts = {k[1] for k in r_cached.fonts.glyph_cache._masks.keys()}
            cached_texts |= {k[1] for k in r_cached.fonts.glyph_cache._lengths.keys()}
            for sensitive in ("482 910", "482910", "http://192.168.31.13:8088", "机密客户张三", "李四批发部"):
                for txt in cached_texts:
                    self.assertNotIn(sensitive, txt, f"sensitive text leaked into glyph cache: {txt}")

        # 验证有界淘汰上限（条目数与总字节）
        gc = _GlyphCache(max_length_entries=16, max_mask_entries=16, max_mask_bytes=64 * 1024, max_text_len=16)
        fk = FontKit(app.FONT_PATH)
        fk.glyph_cache = gc
        fk._cache.clear()
        fk._raw_cache.clear()
        f = fk.get(18)
        for i in range(60):
            s = f"标签{i:03d}"
            f.getlength(s)
            f.getmask2(s, "L")
        st2 = gc.stats()
        self.assertLessEqual(st2["length_entries"], 16)
        self.assertLessEqual(st2["mask_entries"], 16)
        self.assertLessEqual(st2["mask_bytes"], 64 * 1024)
        self.assertFalse(gc.should_cache("123 456"))
        self.assertFalse(gc.should_cache("123456"))
        self.assertFalse(gc.should_cache("http://192.168.1.2:8088"))
        self.assertFalse(gc.should_cache("x" * 33))

    def test_catalog_cache_deepcopy_invalidation_and_unfiltered_stock_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat_file = Path(tmp) / "catalog.yaml"
            base_cat = ops.load_catalog()
            ops.save_catalog(base_cat, path=cat_file)

            c1 = ops.load_catalog(cat_file)
            c1["varieties"][0]["name"] = "被调用方污染"
            c2 = ops.load_catalog(cat_file)
            self.assertNotEqual(c2["varieties"][0]["name"], "被调用方污染")

            # 保存新品种后缓存立即失效
            c2["varieties"].append(
                {"id": "V99", "name": "蜀栗王精选栗", "aliases": ["蜀栗王"], "default_bag_color": "红袋"}
            )
            ops.save_catalog(c2, path=cat_file)
            c3 = ops.load_catalog(cat_file)
            self.assertTrue(any(v["name"] == "蜀栗王精选栗" for v in c3["varieties"]))

            # 无筛选查询库存不应触发 load_catalog
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            with mock.patch.object(ops, "load_catalog", side_effect=AssertionError("should not load catalog")):
                res = ops.query_stock_summary(db_path)
                self.assertTrue(res["ok"])

    def test_indexes_schema_version_and_batch_pending_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "store.db"
            app.ensure_persistent_db(db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], ops._CHESTNUT_SCHEMA_VERSION)
                dl_idx = {r[1] for r in conn.execute("PRAGMA index_list(stall_draft_lines)").fetchall()}
                lg_idx = {r[1] for r in conn.execute("PRAGMA index_list(stall_stock_ledger)").fetchall()}
                self.assertIn("idx_stall_draft_lines_draft_no", dl_idx)
                self.assertIn("idx_stall_ledger_date_move", lg_idx)
                self.assertIn("idx_stall_ledger_region", lg_idx)
                plan = " ".join(
                    str(r[-1])
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM stall_draft_lines WHERE draft_id=? ORDER BY line_no", (1,)
                    ).fetchall()
                )
                self.assertIn("idx_stall_draft_lines_draft_no", plan)
                self.assertNotIn("TEMP B-TREE", plan)

            # 批量待核读取：混合过期与有效草稿
            t0 = datetime(2026, 12, 28, 9, 0, 0, tzinfo=ops.SHANGHAI)
            cat = ops.load_catalog()
            d_exp = ops.create_draft(
                db_path,
                kind="sale",
                lines=[dict(variety="迁西板栗", qty=50, unit="斤", amount=450, customer="甲")],
                ttl_seconds=30,
                now_fn=lambda: t0,
                catalog=cat,
            )
            d_ok1 = ops.create_draft(
                db_path,
                kind="sale",
                lines=[
                    dict(variety="迁西板栗", qty=100, unit="斤", amount=900, customer="乙"),
                    dict(variety="云南板栗", qty=60, unit="斤", amount=480, customer="丙"),
                ],
                ttl_seconds=300,
                now_fn=lambda: t0,
                catalog=cat,
            )
            d_ok2 = ops.create_draft(
                db_path,
                kind="pickup",
                lines=[dict(variety="迁西板栗", qty=200, unit="斤")],
                ttl_seconds=300,
                now_fn=lambda: t0,
                catalog=cat,
            )
            pending = ops.list_pending_drafts(db_path, now_fn=lambda: t0 + timedelta(seconds=60))
            self.assertEqual([d["draft_id"] for d in pending], [d_ok2["draft_id"], d_ok1["draft_id"]])
            self.assertEqual(len(pending[1]["lines"]), 2)
            self.assertEqual(ops.get_draft(db_path, d_exp["draft_id"])["state"], "expired")

    def test_confirm_draft_optional_stock_summary_and_batch_shortages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            cat = ops.load_catalog()
            draft = ops.create_draft(
                db_path,
                kind="sale",
                lines=[
                    dict(variety="迁西板栗", grade="大标", qty=100, unit="斤", amount=1000, customer="甲"),
                    dict(variety="迁西板栗", grade="大标", qty=50, unit="斤", amount=500, customer="乙"),
                    dict(variety="云南板栗", grade="中标", qty=80, unit="斤", amount=640, customer="丙"),
                ],
                catalog=cat,
            )
            with mock.patch.object(ops, "query_stock_summary", side_effect=AssertionError("preview should be skipped")):
                res = ops.confirm_draft(
                    db_path,
                    draft["draft_id"],
                    version=draft["version"],
                    confirmed_by="touch",
                    include_stock_summary=False,
                )
            self.assertTrue(res["ok"])
            self.assertIsNone(res["stock_items"])
            sh_map = {(s["variety_name"], s["grade"]): s["need_pickup"] for s in res["shortages"]}
            self.assertEqual(sh_map, {("迁西板栗", "大标"): 150.0, ("云南板栗", "中标"): 80.0})

    def test_duplicate_prefilter_edge_cases_and_chunking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            day = "2026-12-28"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                # 注入覆盖所有边界的已确认流水（含首尾空白、空客户 NULL、同名不同地区）
                conn.execute(
                    """INSERT INTO stall_drafts
                       (draft_id, kind, source, biz_date, state, version, total_amount_cents, total_base_qty, summary, created_at, expires_at)
                       VALUES (1, 'sale', 'voice', ?, 'confirmed', 1, 0, 0, 'seed', '2026-12-28T08:00:00+08:00', '2026-12-28T09:00:00+08:00')""",
                    (day,),
                )
                rows = [
                    (1, 1, day, "sale", " 迁西板栗 ", "大标", "", -100.0, "斤", "100斤", 160000, " 李三哥\t", "内江", "touch", "2026-12-28T08:10:00+08:00"),
                    (1, 2, day, "sale", "云南板栗", "", "", -50.0, "斤", "50斤", 50000, None, "", "touch", "2026-12-28T08:15:00+08:00"),
                    (1, 3, day, "sale", "勾七板栗", "小标", "", -80.0, "斤", "80斤", 72000, "王五", "资阳", "touch", "2026-12-28T08:20:00+08:00"),
                ]
                conn.executemany(
                    """INSERT INTO stall_stock_ledger
                       (draft_id, line_no, biz_date, kind, variety_name, grade, bag_color, delta_base_qty, base_unit, pack_desc, amount_cents, customer, region, confirmed_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
                conn.commit()

                lines = [
                    # 1. 首尾空白 + 金额差 1 分 + 重量差 0.005 -> 命中重复
                    dict(variety_name="迁西板栗", grade="大标", base_unit="斤", base_qty=100.005, amount_cents=160001, customer="李三哥", region="内江"),
                    # 2. 空客户 "" 命中 NULL 客户 -> 命中重复
                    dict(variety_name="云南板栗", grade="", base_unit="斤", base_qty=50.0, amount_cents=50000, customer="", region=""),
                    # 3. 同名不同地区 -> 不应重复
                    dict(variety_name="勾七板栗", grade="小标", base_unit="斤", base_qty=80.0, amount_cents=72000, customer="王五", region="宜宾"),
                    # 4. 金额超出 1 分容差 -> 不应重复
                    dict(variety_name="迁西板栗", grade="大标", base_unit="斤", base_qty=100.0, amount_cents=160005, customer="李三哥", region="内江"),
                    # 5 & 6. 单内重复
                    dict(variety_name="老树板栗", grade="", base_unit="斤", base_qty=30.0, amount_cents=36000, customer="新客", region="成都"),
                    dict(variety_name="老树板栗", grade="", base_unit="斤", base_qty=30.0, amount_cents=36000, customer="新客", region="成都"),
                ]
                # 追加 > 40 条不同键值，触发分块查询
                for i in range(42):
                    lines.append(
                        dict(variety_name=f"测试品种{i}", grade="", base_unit="斤", base_qty=10.0, amount_cents=10000, customer=f"客{i}", region="")
                    )
                # 末尾再放一条命中，验证第二分块也能正常命中
                lines.append(
                    dict(variety_name="勾七板栗", grade="小标", base_unit="斤", base_qty=80.0, amount_cents=72000, customer="王五", region="资阳")
                )
                warns = ops._annotate_today_duplicates(conn, lines, biz_date=day, kind="sale")
                self.assertIsNotNone(lines[0]["duplicate_hint"])
                self.assertIsNotNone(lines[1]["duplicate_hint"])
                self.assertIsNone(lines[2]["duplicate_hint"])
                self.assertIsNone(lines[3]["duplicate_hint"])
                self.assertIsNone(lines[4]["duplicate_hint"])
                self.assertIn("本单第5条", str(lines[5]["duplicate_hint"]))
                self.assertIsNotNone(lines[-1]["duplicate_hint"])
                self.assertEqual(len(warns), 4)

    def test_refresh_metrics_monotonic_lock_free_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            state = ui.PineaKeeperState(db_path, enable_stock=True, roster=[])
            slow_entered = threading.Event()
            release_slow = threading.Event()
            calls = [0]

            def fake_read(_path, *, biz_date=None):
                calls[0] += 1
                idx = calls[0]
                if idx == 1:
                    slow_entered.set()
                    release_slow.wait(timeout=3.0)
                    return {"confirmed_sales_yuan": 100.0, "confirmed_count": 1, "pending_receipts": 0, "clocked_in": 0, "last_patrol": "旧", "patrol_alerts": 0, "pending_orders": 0, "stock_items": [], "shortage_count": 0}
                return {"confirmed_sales_yuan": 999.0, "confirmed_count": 9, "pending_receipts": 0, "clocked_in": 0, "last_patrol": "新", "patrol_alerts": 0, "pending_orders": 0, "stock_items": [], "shortage_count": 0}

            with mock.patch.object(ui, "read_dashboard_metrics", side_effect=fake_read):
                t1 = threading.Thread(target=lambda: state.refresh_metrics(force=True))
                t1.start()
                self.assertTrue(slow_entered.wait(timeout=2.0))
                # 较新的刷新先完成并发布 999.0
                m2 = state.refresh_metrics(force=True)
                self.assertEqual(m2["confirmed_sales_yuan"], 999.0)
                # 放行较旧的慢读，不得覆盖 999.0
                release_slow.set()
                t1.join(timeout=2.0)
                self.assertEqual(state.metrics["confirmed_sales_yuan"], 999.0)

    def test_web_options_cache_invalidation_and_overview_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = app.ensure_persistent_db(Path(tmp) / "store.db")
            day = "2026-12-28"
            cat = ops.load_catalog()
            ops.add_ledger_entry(
                db_path, kind="pickup", biz_date=day, variety="迁西板栗", grade="大标",
                qty=200, unit="斤", confirmed_by="web", catalog=cat,
            )
            ops.add_ledger_entry(
                db_path, kind="sale", biz_date=day, variety="迁西板栗", grade="大标",
                qty=50, unit="斤", amount=600, customer="老王", region="内江", confirmed_by="web", catalog=cat,
            )
            ops.add_ledger_entry(
                db_path, kind="sale", biz_date=day, variety="冰板栗",
                qty=2, unit="箱", amount=400, customer="老李", region="", confirmed_by="web", catalog=cat,
            )
            v1, r1 = web.query_ledger_filter_options(db_path)
            self.assertEqual(v1, ["冰板栗", "迁西板栗"])
            self.assertEqual(r1, ["内江"])
            # 修改返回值不应污染缓存
            r1.append("假地区")
            v2, r2 = web.query_ledger_filter_options(db_path)
            self.assertEqual(r2, ["内江"])

            # 写入新地区后自动刷新
            ops.add_ledger_entry(
                db_path, kind="sale", biz_date=day, variety="云南板栗",
                qty=30, unit="斤", amount=300, customer="老周", region="资阳", confirmed_by="web", catalog=cat,
            )
            web._invalidate_ledger_options_cache(db_path)
            v3, r3 = web.query_ledger_filter_options(db_path)
            self.assertEqual(r3, ["内江", "资阳"])
            self.assertIn("云南板栗", v3)

            # 地区筛选与 totals
            totals = {}
            rows_nj = web.query_ledger_rows(db_path, region="内江", totals=totals)
            self.assertEqual(len(rows_nj), 1)
            self.assertEqual(totals, {"count": 1, "sales_cents": 60000})
            rows_none = web.query_ledger_rows(db_path, region="__NONE__", kind="sale")
            self.assertEqual(len(rows_none), 1)
            self.assertEqual(rows_none[0]["variety_name"], "冰板栗")

            # overview 今日取货/销量斤数复用库存汇总，且不把箱混入斤
            ov = web.query_overview(db_path, biz_date=day)
            self.assertAlmostEqual(ov["today_pickup_jin"], 200.0)
            self.assertAlmostEqual(ov["today_sold_jin"], 80.0)


if __name__ == "__main__":
    unittest.main()
