"""L01 单据流回归：临时库＋模拟模型（假模型，不联网），验证拍单→草稿→确认与全部反例。"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src import receipt_flow
from src.clients import minicpm

DAY = "2026-12-25"
A01 = {"item": "示例商品A", "unit": "箱", "qty": 3, "price": 80, "amount": 240}
A02 = {"item": "示例商品A", "unit": "箱", "qty": 1, "price": 80, "amount": 80}
A03_BAD = {"item": "示例商品A", "unit": "箱", "qty": 2, "price": 80, "amount": 180}  # 2×80=160≠180


class ReceiptFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "receipt.db"

    def _scan(self, row, doc_no, score=0.99, retries=0):
        """用假模型扫描一行（ocr/jev/chat 全部 patch，不联网）。"""
        output = SimpleNamespace(content=json.dumps([dict(row, doc_no=doc_no)]))
        with patch.object(minicpm, "ocr", return_value=doc_no) as ocr, \
                patch.object(minicpm, "jev_score", return_value=score), \
                patch.object(minicpm, "chat", return_value=output):
            return receipt_flow.scan(f"{doc_no}.jpg", db_path=self.db_path, direction="sale",
                                     doc_no=doc_no, date=DAY, max_retries=retries), ocr

    def test_acceptance_a01_a02_confirm_sequence(self):
        # 验收：A01、A02 按顺序 → 2 待核/0 元；确认 A01 → 1/240；确认 A02 → 0/320（金额以分对照）
        r1 = receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        r2 = receipt_flow.stage([A02], db_path=self.db_path, direction="sale", doc_no="A02", date=DAY)
        report = receipt_flow.report(date=DAY, db_path=self.db_path)
        self.assertEqual((report["needs_review"], report["total_amount"]), (2, 0))
        receipt_flow.confirm(r1["ids"][0], db_path=self.db_path)
        report = receipt_flow.report(date=DAY, db_path=self.db_path)
        self.assertEqual((report["needs_review"], report["total_amount"]), (1, 240))
        receipt_flow.confirm(r2["ids"][0], db_path=self.db_path)
        report = receipt_flow.report(date=DAY, db_path=self.db_path)
        self.assertEqual((report["needs_review"], report["total_amount"]), (0, 320))

    def test_scan_path_same_acceptance(self):
        # 拍单路径（OCR→草稿）同样得到 2 待核，确认后 320
        self._scan(A01, "A01")
        self._scan(A02, "A02")
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["needs_review"], 2)
        for row in receipt_flow.pending(date=DAY, db_path=self.db_path):
            receipt_flow.confirm(row["id"], db_path=self.db_path)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 320)

    def test_high_score_does_not_auto_confirm(self):
        # 反例：高分也不自动确认，只登记待核；人工确认后才计销售
        result, _ = self._scan(A01, "A01", score=0.99)
        self.assertEqual(result["needs_review"], 1)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 0)
        receipt_flow.confirm(result["ids"][0], db_path=self.db_path)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 240)

    def test_low_jev_score_warns_without_blind_retry(self):
        # 反例：低分保留原值提示核对，不盲重试，不阻止人工确认
        result, ocr = self._scan(A01, "A01", score=0.1)
        ocr.assert_called_once()
        self.assertIn("Jev", result["problems"][0])
        receipt_flow.confirm(result["ids"][0], db_path=self.db_path)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 240)

    def test_a03_wrong_amount_confirm_rejected_then_corrected(self):
        # 反例：A03 两箱×80 填 180 必须拒绝确认；更正为 160 后成功
        staged = receipt_flow.stage([A03_BAD], db_path=self.db_path, direction="sale", doc_no="A03", date=DAY)
        self.assertTrue(staged["problems"][0])
        with self.assertRaises(ValueError):
            receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path, corrections={"amount": 160})
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 160)

    def test_rescan_duplicate_shows_diff_not_overwrite(self):
        # 反例：重复扫描显示已存内容与新值差异，不自动覆盖
        receipt_flow.stage([A03_BAD], db_path=self.db_path, direction="sale", doc_no="A03", date=DAY)
        rescan = receipt_flow.stage([dict(A03_BAD, amount=160)], db_path=self.db_path,
                                    direction="sale", doc_no="A03", date=DAY)
        self.assertTrue(rescan["duplicate"])
        self.assertEqual(rescan["rows"][0]["amount"], 180)
        self.assertEqual(rescan["diff"][0]["amount"], {"new": 160, "saved": 180})

    def test_duplicate_confirm_and_rescan_no_double_count(self):
        # 反例：重复确认、重拍不多记
        staged = receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)
        receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 240)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["needs_review"], 0)

    def test_purchase_direction_separate_from_sale(self):
        # 反例：进货单独合计，不计入销售
        staged = receipt_flow.stage([A01], db_path=self.db_path, direction="purchase", doc_no="P01", date=DAY)
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)
        report = receipt_flow.report(date=DAY, db_path=self.db_path)
        self.assertEqual(report["total_amount"], 0)
        self.assertEqual(report["purchase_amount"], 240)

    def test_old_ledger_without_direction_flagged(self):
        # 反例：旧账无购销方向 → 待核列示提示，不计入确认销售
        receipt_flow.report(date=DAY, db_path=self.db_path)
        with sqlite3.connect(self.db_path) as c:
            c.execute("INSERT INTO ledger(date,item,qty,unit,price,amount,needs_review) "
                      "VALUES(?,?,?,?,?,?,1)", (DAY, "旧货", 1, "箱", 50, 50))
        rows = receipt_flow.pending(date=DAY, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertIn("购销方向", rows[0]["problem"])
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 0)

    def test_empty_rows_and_missing_doc_no_rejected(self):
        # 反例：空数组、缺单号拒绝
        with self.assertRaises(ValueError):
            receipt_flow.stage([], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        with self.assertRaises(ValueError):
            receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no=" ", date=DAY)

    def test_doc_no_conflict_rejected(self):
        # 反例：OCR 识别出 A01、人工却指定 A02 → 单号冲突拒绝
        output = SimpleNamespace(content=json.dumps([dict(A01, doc_no="A01")]))
        with patch.object(minicpm, "ocr", return_value="A01"), \
                patch.object(minicpm, "jev_score", return_value=0.9), \
                patch.object(minicpm, "chat", return_value=output):
            with self.assertRaises(ValueError):
                receipt_flow.scan("A01.jpg", db_path=self.db_path, direction="sale",
                                  doc_no="A02", date=DAY)

    def test_loose_weight_fractional_box_rejected(self):
        # 反例：散称混入整箱（箱装小数数量）确认拒绝
        staged = receipt_flow.stage([dict(A01, qty=1.5)], db_path=self.db_path,
                                    direction="sale", doc_no="A04", date=DAY)
        with self.assertRaises(ValueError):
            receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)

    def test_cancel_draft_not_counted_and_confirmed_immutable(self):
        # 反例：取消草稿不计入；已确认流水不可作废
        staged = receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        receipt_flow.cancel(staged["ids"][0], db_path=self.db_path)
        self.assertEqual(receipt_flow.report(date=DAY, db_path=self.db_path)["total_amount"], 0)
        confirmed = receipt_flow.stage([A02], db_path=self.db_path, direction="sale", doc_no="A02", date=DAY)
        receipt_flow.confirm(confirmed["ids"][0], db_path=self.db_path)
        with self.assertRaises(ValueError):
            receipt_flow.cancel(confirmed["ids"][0], db_path=self.db_path)

    def test_old_query_interface_compatible(self):
        # 反例：旧查询接口保持兼容（不带原图路径/OCR 原文）
        receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        rows = receipt_flow.pending(date=DAY, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("raw_text", rows[0])
        self.assertNotIn("source_image", rows[0])

    def test_use_db_restores_global_path(self):
        # 显式库路径用后复原，不污染全局默认库
        from src import db
        original = db.DB_PATH
        receipt_flow.stage([A01], db_path=self.db_path, direction="sale", doc_no="A01", date=DAY)
        self.assertEqual(db.DB_PATH, original)


if __name__ == "__main__":
    unittest.main()