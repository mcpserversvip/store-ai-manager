"""板栗批发进销存（src/chestnut_ops.py）回归测试。

覆盖：
- 7 大预置品种别名/谐音归一（迁西/云南/3113/勾七/勾八/老树/冰板栗）、大中小标规格与默认/覆盖袋色；
- 袋→斤换算（30/50/100 斤/袋）、公斤→斤换算，报袋缺每袋斤数返回 ClarificationNeeded 主动追问；
- 双口径算术校验（按斤报价、按袋报价、仅报总价反推）与算术错误严格阻断；
- 1B 库房取货（+800斤，不计销售）→ 销售（老王 6袋×50斤=300斤 900元）→ 剩 500 斤、销售 900 元；
- 2A 欠库策略：超结存允许销售入账但显式返回 shortage_warning 与需补录斤数；
- 60 秒草稿超时失效、重复确认幂等、取消撤销；
- 手写单与多行打印单统一抽取入草稿与整单确认。
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from board import pineakeeper
from src import chestnut_ops

SHANGHAI = timezone(timedelta(hours=8))


class ChestnutOpsTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = pineakeeper.ensure_persistent_db(Path(self.td.name) / "stall.db")
        self.now = datetime(2026, 12, 24, 6, 0, 0, tzinfo=SHANGHAI)

    def tearDown(self):
        self.td.cleanup()

    def test_variety_grade_color_normalization(self):
        # 别名谐音 + 规格 + 口袋颜色自动提取
        r1 = chestnut_ops.normalize_variety("千西大标红袋")
        self.assertEqual(r1["variety_name"], "迁西板栗")
        self.assertEqual(r1["grade"], "大标")
        self.assertEqual(r1["bag_color"], "红袋")

        # 勾七/勾八/3113/冰板栗别名归一与默认袋色回填
        r2 = chestnut_ops.normalize_variety("沟七小标")
        self.assertEqual(r2["variety_name"], "勾七板栗")
        self.assertEqual(r2["grade"], "小标")
        self.assertEqual(r2["bag_color"], "黄袋")

        r3 = chestnut_ops.normalize_variety("三一一三中标")
        self.assertEqual(r3["variety_name"], "3113板栗")
        self.assertEqual(r3["grade"], "中标")

        r4 = chestnut_ops.normalize_variety("冰栗")
        self.assertEqual(r4["variety_name"], "冰板栗")
        self.assertEqual(r4["bag_color"], "白袋")

    def test_bag_weight_missing_triggers_clarification(self):
        with self.assertRaises(chestnut_ops.ClarificationNeeded) as ctx:
            chestnut_ops.create_draft(
                self.db,
                kind="sale",
                lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 5, "unit": "袋", "amount": 900}],
                now_fn=lambda: self.now,
            )
        self.assertIn("30/50/100", str(ctx.exception))

    def test_pickup_1b_and_sale_bag_conversion_and_idempotency(self):
        # 1. 1B 库房取货：8 袋 × 100 斤装迁西板栗大标 = 800 斤（不计销售额）
        d1 = chestnut_ops.create_draft(
            self.db,
            kind="pickup",
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 8, "unit": "袋", "bag_weight_jin": 100}],
            now_fn=lambda: self.now,
        )
        self.assertEqual(d1["total_base_qty"], 800.0)
        self.assertEqual(d1["total_amount_cents"], 0)
        # 未确认前门店库存仍为空
        pre = chestnut_ops.query_stock_summary(self.db, variety_query="迁西大标")
        self.assertEqual(pre["items"], [])

        # 语音二次确认入库
        c1 = chestnut_ops.confirm_draft(self.db, d1["draft_id"], version=1, confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertFalse(c1["idempotent"])
        self.assertEqual(c1["shortages"], [])

        # 2. 销售：老王要 6 袋 × 50 斤装迁西板栗大标，总价 900 元（自动反推 3.00 元/斤）
        d2 = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            customer="老王",
            lines=[{"variety": "千西大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 900}],
            now_fn=lambda: self.now,
        )
        self.assertEqual(d2["lines"][0]["base_qty"], 300.0)
        self.assertEqual(d2["lines"][0]["unit_price_yuan"], 3.0)
        self.assertEqual(d2["warnings"], [])

        c2 = chestnut_ops.confirm_draft(self.db, d2["draft_id"], version=1, confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertFalse(c2["idempotent"])
        self.assertEqual(c2["shortages"], [])

        # 重复确认幂等：绝不二次扣库存或二次计销售
        c2_dup = chestnut_ops.confirm_draft(self.db, d2["draft_id"], version=d2["version"], confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertTrue(c2_dup["idempotent"])

        # 实时查询迁西大标结存：800 - 300 = 500 斤，今日销售额 900 元
        st = chestnut_ops.query_stock_summary(self.db, variety_query="迁西大标", biz_date="2026-12-24")
        self.assertEqual(len(st["items"]), 1)
        self.assertAlmostEqual(st["items"][0]["balance"], 500.0)
        self.assertAlmostEqual(st["items"][0]["today_pickup"], 800.0)
        self.assertAlmostEqual(st["items"][0]["today_sold"], 300.0)
        self.assertAlmostEqual(st["items"][0]["today_sales_yuan"], 900.0)
        self.assertFalse(st["items"][0]["shortage_warning"])

    def test_2a_shortage_warning_and_arithmetic_rejection(self):
        # 2A：未录库房取货直接卖 300 斤勾八中标 900 元 → 允许入账但显式给出欠库 300 斤提醒
        d = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            customer="老李",
            lines=[{"variety": "勾八板栗", "grade": "中标", "qty": 300, "unit": "斤", "unit_price": 3, "amount": 900}],
            now_fn=lambda: self.now,
        )
        res = chestnut_ops.confirm_draft(self.db, d["draft_id"], version=d["version"], confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertEqual(len(res["shortages"]), 1)
        self.assertEqual(res["shortages"][0]["variety_name"], "勾八板栗")
        self.assertEqual(res["shortages"][0]["need_pickup"], 300.0)

        # 算术错误（300斤×3元≠950元）：建草稿标 warnings，确认必须严格拒认
        bad = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[{"variety": "老树板栗", "qty": 300, "unit": "斤", "unit_price": 3, "amount": 950}],
            now_fn=lambda: self.now,
        )
        self.assertTrue(bad["warnings"])
        with self.assertRaises(chestnut_ops.StallOpError):
            chestnut_ops.confirm_draft(self.db, bad["draft_id"], version=bad["version"], confirmed_by="voice_2step", now_fn=lambda: self.now)

    def test_draft_expiry_and_multiline_printed_document_scan(self):
        # 多行打印单抽取 → 整单一次确认
        def fake_extractor(_path: str) -> dict:
            return {
                "doc_type": "printed",
                "doc_no": "P20261224-01",
                "customer": "张老板",
                "lines": [
                    {"variety": "云南大标", "qty": 4, "unit": "袋", "bag_weight_jin": 50, "unit_price": 4, "amount": 800},
                    {"variety": "冰板栗小标", "qty": 100, "unit": "斤", "unit_price": 5, "amount": 500},
                ],
            }

        draft = chestnut_ops.scan_document_to_draft(
            "dummy_printed.jpg",
            db_path=self.db,
            extractor=fake_extractor,
            now_fn=lambda: self.now,
        )
        self.assertEqual(draft["source"], "camera_printed")
        self.assertEqual(len(draft["lines"]), 2)
        self.assertAlmostEqual(draft["total_amount_yuan"], 1300.0)
        self.assertAlmostEqual(draft["total_base_qty"], 300.0)

        # 超时（超过 60 秒）拒绝确认
        late = self.now + timedelta(seconds=61)
        with self.assertRaises(chestnut_ops.StallOpError):
            chestnut_ops.confirm_draft(self.db, draft["draft_id"], version=draft["version"], now_fn=lambda: late)

        # 新草稿在 60 秒内整单确认成功
        draft2 = chestnut_ops.scan_document_to_draft(
            "dummy_printed.jpg",
            db_path=self.db,
            extractor=fake_extractor,
            now_fn=lambda: self.now,
        )
        ok = chestnut_ops.confirm_draft(self.db, draft2["draft_id"], version=draft2["version"], confirmed_by="touch", now_fn=lambda: self.now)
        self.assertTrue(ok["ok"])
        self.assertEqual(len(ok["draft"]["lines"]), 2)

    def test_scan_document_default_minicpm_chain_ocr_jev_chat(self):
        """回归验证默认真实拍单链路：minicpm.ocr → minicpm.jev_score → minicpm.chat(MODELS['text'])。"""
        from types import SimpleNamespace
        from unittest import mock
        from src.clients import minicpm

        calls = []

        def fake_ocr(img, prompt="Text Recognition:"):
            calls.append(("ocr", img, prompt))
            return "单号: H01 客户: 老王 迁西大标 6袋 50斤/袋 900元"

        def fake_jev(img, text):
            calls.append(("jev", img, text))
            return 0.45  # 故意低于 0.60 阈值，验证低分提示但不阻断人工确认

        def fake_chat(model, messages, max_tokens=800):
            calls.append(("chat", model, max_tokens))
            return SimpleNamespace(
                content=(
                    '```json\n'
                    '{"doc_type":"handwritten","doc_no":"H01","customer":"老王",'
                    '"lines":[{"variety":"迁西板栗","grade":"大标","qty":6,"unit":"袋",'
                    '"bag_weight_jin":50,"amount":900}]}\n'
                    '```'
                )
            )

        with mock.patch.object(minicpm, "ocr", side_effect=fake_ocr), \
             mock.patch.object(minicpm, "jev_score", side_effect=fake_jev), \
             mock.patch.object(minicpm, "chat", side_effect=fake_chat):
            draft = chestnut_ops.scan_document_to_draft(
                "board_shot.jpg",
                db_path=self.db,
                now_fn=lambda: self.now,
            )

        self.assertEqual([c[0] for c in calls], ["ocr", "jev", "chat"])
        self.assertEqual(calls[2][1], minicpm.MODELS["text"])
        self.assertEqual(draft["source"], "camera_handwritten")
        self.assertAlmostEqual(draft["ocr_score"], 0.45)
        self.assertTrue(any("Jev 评分偏低" in w for w in draft["warnings"]))
        # Jev 仅提示复核，人工核对无算术错误后可正常确认入账
        res = chestnut_ops.confirm_draft(self.db, draft["draft_id"], version=draft["version"], confirmed_by="touch", now_fn=lambda: self.now)
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(res["draft"]["total_amount_yuan"], 900.0)

    def test_scan_document_jev_gated_vlm_fallback_preserves_math_error(self):
        """回归验证：OCR 返回 '![image]()' 时跳过无效 Jev#1，直达 V4.7-35B 一次抄录+抽取并保留错单拦截。"""
        from unittest import mock
        from src.clients import minicpm

        calls = []

        def fake_ocr(_img, prompt="Text Recognition:"):
            calls.append("ocr")
            return "![image]()"

        def fake_jev(_img, _text):
            calls.append("jev")
            return 0.681

        def fake_vision(_prompt, _imgs, model=None, max_tokens=1000):
            calls.append("vision_pro")
            return (
                '{"raw_text":"单号：A03 商品：商品A 数量：2 单位：箱 单价：80元 金额：180元",'
                '"doc_type":"handwritten","doc_no":"A03","customer":null,'
                '"lines":[{"variety":"商品A","qty":2,"unit":"箱","unit_price":80,"amount":180}]}'
            )

        def fail_chat(*_a, **_kw):
            raise AssertionError("合并抽取命中时不应再多跑一次 MiniCPM5-15B")

        stages = []
        with mock.patch.object(minicpm, "ocr", side_effect=fake_ocr), \
             mock.patch.object(minicpm, "jev_score", side_effect=fake_jev), \
             mock.patch.object(minicpm, "ask_vision", side_effect=fake_vision), \
             mock.patch.object(minicpm, "chat", side_effect=fail_chat):
            draft = chestnut_ops.scan_document_to_draft(
                "messy_desk_a03.jpg", db_path=self.db, on_stage=stages.append, now_fn=lambda: self.now
            )

        # 验证跳过了无效 Jev#1 与多余的 MiniCPM5，仅 3 次云请求
        self.assertEqual(calls, ["ocr", "vision_pro", "jev"])
        self.assertTrue(len(stages) >= 3)
        self.assertAlmostEqual(draft["ocr_score"], 0.681)
        self.assertEqual(draft["doc_no"], "A03")
        # 2箱×80元=160 ≠ 180 → 草稿标红警告且严格禁止确认入账
        self.assertTrue(draft["warnings"])
        with self.assertRaises(chestnut_ops.StallOpError):
            chestnut_ops.confirm_draft(self.db, draft["draft_id"], version=draft["version"], confirmed_by="touch", now_fn=lambda: self.now)

    def test_scan_single_page_multiple_entries_one_click_confirm_and_vlm_retry(self):
        """验证一页多笔不同客户账目一次性拍照抽取、VLM 偶发空返回自动重试、以及单次整单确认分客户入账。"""
        from unittest import mock
        from board import pineakeeper_web
        from src.clients import minicpm

        vlm_attempts = [0]

        def fake_ocr(_img, prompt="Text Recognition:"):
            return "内江 李三哥 107 200元"

        def fake_jev(_img, text):
            return 0.003 if "107" in text else 0.18

        def fake_vision(_prompt, _imgs, model=None, max_tokens=2048):
            self.assertGreaterEqual(max_tokens, 2048)
            vlm_attempts[0] += 1
            if vlm_attempts[0] == 1:
                raise RuntimeError("视觉调用返回空 content")
            return (
                '{"raw_text":"李三哥 勾7 200斤 1600元\\n老王 迁西大标 6袋50斤装 900元\\n张姐 冰板栗 100斤 1200元",'
                '"doc_type":"handwritten","doc_no":null,"customer":null,'
                '"lines":['
                '{"customer":"李三哥","variety":"勾7","qty":200,"unit":"斤","amount":1600},'
                '{"customer":"老王","variety":"迁西板栗","grade":"大标","qty":6,"unit":"袋","bag_weight_jin":50,"amount":900},'
                '{"customer":"张姐","variety":"冰板栗","qty":100,"unit":"斤","amount":1200}'
                ']}'
            )

        with mock.patch.object(minicpm, "ocr", side_effect=fake_ocr), \
             mock.patch.object(minicpm, "jev_score", side_effect=fake_jev), \
             mock.patch.object(minicpm, "ask_vision", side_effect=fake_vision):
            draft = chestnut_ops.scan_document_to_draft(
                "multi_page.jpg", db_path=self.db, now_fn=lambda: self.now
            )

        self.assertEqual(vlm_attempts[0], 2)
        self.assertEqual(len(draft["lines"]), 3)
        self.assertEqual([ln["customer"] for ln in draft["lines"]], ["李三哥", "老王", "张姐"])
        self.assertAlmostEqual(draft["total_amount_yuan"], 3700.0)
        self.assertIn("共3笔", draft["summary"])
        # Jev=0.18 仅软提示，整单确认一次将 3 笔按各自客户全部入账
        res = chestnut_ops.confirm_draft(self.db, draft["draft_id"], version=draft["version"], confirmed_by="touch", now_fn=lambda: self.now)
        self.assertTrue(res["ok"])
        rows = pineakeeper_web.query_ledger_rows(self.db, biz_date=self.now.date().isoformat())
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["customer"] for r in rows}, {"李三哥", "老王", "张姐"})
        self.assertAlmostEqual(sum(r["amount_yuan"] for r in rows), 3700.0)

    def test_draft_shortage_restock_voice_and_touch_clears_all_shortages_atomically(self):
        """验证一键补欠库：先制造 2 项欠库 -> 自动生成 1B 库房取货草稿 -> 确认后欠库归零且不计销售额。"""
        # 1. 无欠库时返回 has_shortage=False，不建空草稿
        empty = chestnut_ops.draft_shortage_restock(self.db, source="voice", now_fn=lambda: self.now)
        self.assertTrue(empty["ok"])
        self.assertFalse(empty["has_shortage"])
        self.assertIsNone(empty["draft"])

        # 2. 卖 200 斤勾七板栗 + 100 斤云南板栗(小标)，造成 2 项 2A 欠库
        sale_d = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[
                {"variety": "勾七板栗", "qty": 200, "unit": "斤", "amount": 1600},
                {"variety": "云南板栗", "grade": "小标", "qty": 100, "unit": "斤", "amount": 800},
            ],
            now_fn=lambda: self.now,
        )
        chestnut_ops.confirm_draft(self.db, sale_d["draft_id"], version=sale_d["version"], now_fn=lambda: self.now)
        day = self.now.date().isoformat()
        self.assertEqual(chestnut_ops.query_stock_summary(self.db, biz_date=day)["shortage_count"], 2)

        # 3. 语音/触屏一键生成全部欠库的 1B 取货草稿
        restock = chestnut_ops.draft_shortage_restock(self.db, source="voice", now_fn=lambda: self.now)
        self.assertTrue(restock["ok"])
        self.assertTrue(restock["has_shortage"])
        self.assertEqual(restock["shortage_count"], 2)
        d_pick = restock["draft"]
        self.assertEqual(d_pick["kind"], "pickup")
        self.assertEqual(d_pick["total_amount_yuan"], 0.0)
        self.assertEqual(len(d_pick["lines"]), 2)

        # 4. 整单确认后全部欠库清零，销售额仍为原 2400 元
        c_res = chestnut_ops.confirm_draft(self.db, d_pick["draft_id"], version=d_pick["version"], confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertTrue(c_res["ok"])
        after = chestnut_ops.query_stock_summary(self.db, biz_date=day)
        self.assertEqual(after["shortage_count"], 0)
        for it in after["items"]:
            self.assertAlmostEqual(it["balance"], 0.0)

    def test_same_doc_no_sales_parity_and_legacy_ledger_repair(self):
        """同日同单号多次确认不覆盖 ledger_meta，且主页/Web/旧账本销售额完全一致；历史缺失可幂等自愈。"""
        import sqlite3
        from board import pineakeeper_ui, pineakeeper_web

        day = self.now.date().isoformat()
        for _ in range(2):
            d = chestnut_ops.create_draft(
                self.db,
                kind="sale",
                doc_no="AO1",
                lines=[{"variety": "商品A", "qty": 3, "unit": "箱", "amount": 240}],
                now_fn=lambda: self.now,
            )
            res = chestnut_ops.confirm_draft(self.db, d["draft_id"], version=d["version"], allow_duplicates=d["has_duplicates"], now_fn=lambda: self.now)
            self.assertTrue(res["ok"])

        home_m = pineakeeper_ui.read_dashboard_metrics(self.db, day)
        web_ov = pineakeeper_web.query_overview(self.db, biz_date=day)
        self.assertAlmostEqual(home_m["confirmed_sales_yuan"], 480.0)
        self.assertAlmostEqual(web_ov["confirmed_sales_yuan"], 480.0)
        self.assertEqual(web_ov["confirmed_sale_orders"], 2)

        with sqlite3.connect(str(self.db)) as conn:
            legacy_sum = conn.execute(
                "SELECT COALESCE(SUM(l.amount), 0) FROM ledger l "
                "JOIN ledger_meta m ON m.ledger_id = l.id "
                "WHERE l.date = ? AND m.direction = 'sale'",
                (day,),
            ).fetchone()[0]
            self.assertAlmostEqual(legacy_sum, 480.0)

            # 模拟历史 AO1 碰撞导致第一条 ledger_meta 被覆盖删除
            first_lid = conn.execute("SELECT MIN(id) FROM ledger").fetchone()[0]
            conn.execute("DELETE FROM ledger_meta WHERE ledger_id = ?", (first_lid,))
            conn.commit()

        # 即使旧 ledger_meta 缺失，主页口径也以 stall_stock_ledger 为准，不再偏低
        self.assertAlmostEqual(pineakeeper_ui.read_dashboard_metrics(self.db, day)["confirmed_sales_yuan"], 480.0)

        # 显式调用 repair_legacy_ledger_sync 可幂等补齐缺失的 ledger_meta
        rep1 = chestnut_ops.repair_legacy_ledger_sync(self.db)
        self.assertEqual(rep1, 1)
        rep2 = chestnut_ops.repair_legacy_ledger_sync(self.db)
        self.assertEqual(rep2, 0)

        with sqlite3.connect(str(self.db)) as conn:
            legacy_after = conn.execute(
                "SELECT COALESCE(SUM(l.amount), 0) FROM ledger l "
                "JOIN ledger_meta m ON m.ledger_id = l.id "
                "WHERE l.date = ? AND m.direction = 'sale'",
                (day,),
            ).fetchone()[0]
        self.assertAlmostEqual(legacy_after, 480.0)

    def test_region_voice_camera_same_name_customers_edit_render_and_persist(self):
        """不同地区同名客户（内江老王 vs 唐山老王）在拍照/语音草稿核对、按行语音改地区、渲染及入库全链路清晰区分。"""
        from board import pineakeeper_render, pineakeeper_ui, pineakeeper_web

        # 1. 拍照抽取一页两笔：同叫「老王」但分属「内江」与「唐山」
        draft = chestnut_ops.scan_document_to_draft(
            "same_name_regions.jpg",
            db_path=self.db,
            extractor=lambda _p: {
                "doc_type": "handwritten",
                "ocr_score": 0.88,
                "lines": [
                    {"region": "内江", "customer": "老王", "variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800},
                    {"region": "唐山", "customer": "老王", "variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 900},
                ],
            },
            now_fn=lambda: self.now,
        )
        self.assertEqual(draft["lines"][0]["region"], "内江")
        self.assertEqual(draft["lines"][1]["region"], "唐山")
        self.assertIn("内江·老王", draft["summary"])
        self.assertIn("唐山·老王", draft["summary"])

        # 2. 拍单核对卡渲染（多地区同名客户 + 单地区单客户）均正常无错
        renderer = pineakeeper_render.ModernRenderer()
        st = pineakeeper_ui.PineaKeeperState(self.db)
        st.page = "receipt"
        st.active_draft = draft
        self.assertEqual(renderer.render(st).size, (640, 480))

        # 3. 语音按编号修正第 2 条地区为「承德」，第 1 条「内江」不受影响
        edited = chestnut_ops.edit_draft_line(
            self.db, draft["draft_id"], line_no=2, region="承德", now_fn=lambda: self.now
        )
        self.assertEqual(edited["lines"][0]["region"], "内江")
        self.assertEqual(edited["lines"][1]["region"], "承德")
        self.assertIn("承德·老王", edited["summary"])

        # 4. 整单确认后地区落库，支持按地区精准筛选和关键词搜索
        c_res = chestnut_ops.confirm_draft(self.db, edited["draft_id"], version=edited["version"], confirmed_by="voice_2step", now_fn=lambda: self.now)
        self.assertTrue(c_res["ok"])
        day = self.now.date().isoformat()
        nj_rows = pineakeeper_web.query_ledger_rows(self.db, biz_date=day, region="内江")
        cd_rows = pineakeeper_web.query_ledger_rows(self.db, biz_date=day, region="承德")
        q_rows = pineakeeper_web.query_ledger_rows(self.db, biz_date=day, q="承德")
        self.assertEqual(len(nj_rows), 1)
        self.assertEqual(nj_rows[0]["region"], "内江")
        self.assertAlmostEqual(nj_rows[0]["amount_yuan"], 800.0)
        self.assertEqual(len(cd_rows), 1)
        self.assertEqual(cd_rows[0]["region"], "承德")
        self.assertAlmostEqual(cd_rows[0]["amount_yuan"], 900.0)
        self.assertEqual(len(q_rows), 1)
        self.assertEqual(q_rows[0]["move_id"], cd_rows[0]["move_id"])

        # 5. 单地区单客户草稿摘要明确报出地区与客户
        d_single = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            region="绵阳",
            customer="李三哥",
            lines=[{"variety": "冰板栗", "qty": 50, "unit": "斤", "amount": 500}],
            source="voice",
            now_fn=lambda: self.now,
        )
        self.assertEqual(d_single["region"], "绵阳")
        self.assertIn("地区绵阳", d_single["summary"])
        self.assertIn("客户李三哥", d_single["summary"])
        st.active_draft = d_single
        self.assertEqual(renderer.render(st).size, (640, 480))

    def test_today_duplicate_detection_partial_batch_voice_gate_dedup_and_render(self):
        """5笔账中含2笔今日重复（且同名不同地区不误判）：界面标重复、语音报重复条号、语音门禁防误入、一键删重复项。"""
        from board import pineakeeper_render, pineakeeper_ui

        # 1. 今日先正式入账 2 笔
        d0 = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[
                {"region": "内江", "customer": "老王", "variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800},
                {"region": "唐山", "customer": "老王", "variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 900},
            ],
            now_fn=lambda: self.now,
        )
        self.assertTrue(chestnut_ops.confirm_draft(self.db, d0["draft_id"], version=d0["version"], now_fn=lambda: self.now)["ok"])

        # 2. 一次性录入 5 笔（第 1、3 条今日重复；第 2 条同叫老王但地区是绵阳，绝不误判为重复！）
        batch = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            source="camera_handwritten",
            lines=[
                {"region": "内江", "customer": "老王", "variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800},
                {"region": "绵阳", "customer": "老王", "variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800},
                {"region": "唐山", "customer": "老王", "variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 900},
                {"region": "北京", "customer": "张姐", "variety": "冰板栗", "qty": 50, "unit": "斤", "amount": 600},
                {"region": "承德", "customer": "李四", "variety": "勾八板栗", "qty": 80, "unit": "斤", "amount": 720},
            ],
            now_fn=lambda: self.now,
        )
        self.assertTrue(batch["has_duplicates"])
        self.assertEqual(batch["duplicate_line_nos"], [1, 3])
        self.assertIsNotNone(batch["lines"][0]["duplicate_hint"])
        self.assertIsNone(batch["lines"][1]["duplicate_hint"])  # 绵阳老王非重复
        self.assertIsNotNone(batch["lines"][2]["duplicate_hint"])
        self.assertIn("共5笔中有2笔今天已录入过", batch["duplicate_voice_alert"])
        self.assertIn("第1条", batch["duplicate_voice_alert"])
        self.assertIn("第3条", batch["duplicate_voice_alert"])

        # 3. 语音确认未显式 allow_duplicates=True 时必须拒绝并追问二次确认
        with self.assertRaises(chestnut_ops.ClarificationNeeded) as ctx:
            chestnut_ops.confirm_draft(
                self.db, batch["draft_id"], version=batch["version"], confirmed_by="voice_2step", allow_duplicates=False, now_fn=lambda: self.now
            )
        self.assertIn("第1条、第3条", str(ctx.exception))

        # 4. 板端界面显示【仍要入账】+【删重复项】且渲染正常；点击【删重复项】仅留 3 条新账
        st = pineakeeper_ui.PineaKeeperState(self.db, now_fn=lambda: self.now)
        st.page = "receipt"
        st._reload_pending_receipts()
        btns = {b.id: b for b in st.current_buttons()}
        self.assertEqual(btns["rcp_confirm"].label, "仍要入账")
        self.assertIn("rcp_dedup", btns)
        self.assertEqual(btns["rcp_dedup"].label, "删重复项")
        self.assertEqual(pineakeeper_render.ModernRenderer().render(st).size, (640, 480))

        dedup_btn = btns["rcp_dedup"]
        ev = st.tap(dedup_btn.rect.x + 10, dedup_btn.rect.y + 10)
        self.assertEqual(ev["event"], "receipt_deduped")
        self.assertEqual(ev["removed"], 2)
        self.assertEqual(ev["remaining"], 3)

        # 去重后草稿已无重复，语音普通确认（allow_duplicates=False）直接放行
        after_d = chestnut_ops.get_draft(self.db, batch["draft_id"])
        self.assertFalse(after_d["has_duplicates"])
        self.assertEqual(len(after_d["lines"]), 3)
        self.assertEqual([ln["region"] for ln in after_d["lines"]], ["绵阳", "北京", "承德"])
        c_ok = chestnut_ops.confirm_draft(
            self.db, batch["draft_id"], version=after_d["version"], confirmed_by="voice_2step", allow_duplicates=False, now_fn=lambda: self.now
        )
        self.assertTrue(c_ok["ok"])

        # 5. 若用户确实想再录一笔完全相同的账，传 allow_duplicates=True 可正常入账
        d_force = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[{"region": "内江", "customer": "老王", "variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800}],
            now_fn=lambda: self.now,
        )
        self.assertTrue(d_force["has_duplicates"])
        self.assertTrue(
            chestnut_ops.confirm_draft(
                self.db, d_force["draft_id"], version=d_force["version"], confirmed_by="voice_2step", allow_duplicates=True, now_fn=lambda: self.now
            )["ok"]
        )

    def test_edit_draft_line_does_not_create_false_arithmetic_error_on_rounded_unit_price(self):
        """回归：150斤 400元（反算均价 2.67）经删重复项/改其他行后，绝不误报 400.50!=400.00 拦截入账，且真算术错单仍拦截。"""
        # 先确认一笔内江李三哥，制造重复场景
        d0 = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[{"region": "内江", "customer": "李三哥", "variety": "勾七板栗", "qty": 200, "unit": "斤", "amount": 1600}],
            now_fn=lambda: self.now,
        )
        chestnut_ops.confirm_draft(self.db, d0["draft_id"], version=d0["version"], now_fn=lambda: self.now)

        # 口述 3 笔，其中第 3 笔为 150 斤 400 元（400/150=2.6666... -> 展示均价 2.67，属于除不尽软告警）
        d1 = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[
                {"region": "内江", "customer": "李三哥", "variety": "勾七板栗", "qty": 200, "unit": "斤", "amount": 1600},
                {"region": "资阳", "customer": "王二姐", "variety": "云南板栗", "qty": 100, "unit": "斤", "amount": 650},
                {"region": "宜宾", "customer": "廖大姐", "variety": "勾八板栗", "qty": 150, "unit": "斤", "amount": 400},
            ],
            now_fn=lambda: self.now,
        )
        self.assertTrue(d1["has_duplicates"])
        self.assertIsNone(d1["lines"][2]["problem"])
        self.assertTrue(any("单价除不尽" in w for w in d1["warnings"]))

        # 删掉重复项后，宜宾廖大姐 150斤 400元 仍为软告警提醒、绝不触发假算术拦截
        after = chestnut_ops.edit_draft_line(
            self.db, d1["draft_id"], action="remove_duplicates", now_fn=lambda: self.now
        )
        self.assertEqual(len(after["lines"]), 2)
        self.assertIsNone(after["lines"][1]["problem"])
        self.assertTrue(any("单价除不尽" in w for w in after["warnings"]))
        self.assertEqual(after["lines"][1]["amount_cents"], 40000)

        # 确认入账应直接成功（不报 400）
        res = chestnut_ops.confirm_draft(
            self.db, d1["draft_id"], version=after["version"], confirmed_by="voice_2step", allow_duplicates=False, now_fn=lambda: self.now
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["draft"]["total_amount_cents"], 105000)

        # 纸单/语音同时给出 2 位四舍五入单价 2.67 与总价 400 元（150×2.67=400.50）：转为软告警提醒确认而非硬拦截
        d_round = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[{"region": "宜宾", "customer": "廖大姐", "variety": "勾八板栗", "qty": 150, "unit": "斤", "unit_price": 2.67, "amount": 400}],
            now_fn=lambda: self.now,
        )
        self.assertIsNone(d_round["lines"][0]["problem"])
        self.assertTrue(any("单价除不尽" in w for w in d_round["warnings"]))
        self.assertTrue(d_round["has_calc_alerts"])
        self.assertIn("单价除不尽", d_round["calc_voice_alert"])
        self.assertIn("廖大姐", d_round["calc_voice_alert"])
        self.assertTrue(chestnut_ops.confirm_draft(self.db, d_round["draft_id"], version=d_round["version"], allow_duplicates=True, now_fn=lambda: self.now)["ok"])

        # 除得尽的账单（100斤 650元 = 6.50元/斤）不产生任何告警噪音与播报稿
        d_exact = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[{"region": "绵阳", "customer": "周老板", "variety": "老树板栗", "qty": 100, "unit": "斤", "amount": 650}],
            now_fn=lambda: self.now,
        )
        self.assertEqual(d_exact["warnings"], [])
        self.assertFalse(d_exact["has_calc_alerts"])
        self.assertEqual(d_exact["calc_voice_alert"], "")

        # 同时验证：真正有算术错误的草稿生成明确语音告警稿，且经其他行修改后仍严格拦截，绝不被洗白
        bad_d = chestnut_ops.create_draft(
            self.db,
            kind="sale",
            lines=[
                {"region": "承德", "customer": "李四", "variety": "迁西板栗", "qty": 100, "unit": "斤", "unit_price": 10, "amount": 1200},
                {"region": "北京", "customer": "张姐", "variety": "冰板栗", "qty": 50, "unit": "斤", "amount": 600},
            ],
            now_fn=lambda: self.now,
        )
        self.assertIsNotNone(bad_d["lines"][0]["problem"])
        self.assertTrue(bad_d["has_hard_problems"])
        self.assertTrue(bad_d["has_calc_alerts"])
        self.assertIn("禁止入账", bad_d["calc_voice_alert"])
        self.assertIn("李四", bad_d["calc_voice_alert"])
        bad_after = chestnut_ops.edit_draft_line(
            self.db, bad_d["draft_id"], line_no=2, action="update", amount=550, now_fn=lambda: self.now
        )
        self.assertIsNotNone(bad_after["lines"][0]["problem"])
        with self.assertRaises(chestnut_ops.StallOpError):
            chestnut_ops.confirm_draft(self.db, bad_d["draft_id"], version=bad_d["version"], now_fn=lambda: self.now)


if __name__ == "__main__":
    unittest.main()
