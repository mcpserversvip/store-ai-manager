"""离线账单回归测试，使用临时 SQLite 库和模拟模型响应。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src import db
from src.clients import minicpm
from src.modules import ledger

DAY = "2026-12-21"
SALE = {"item": "示例商品A", "unit": "箱", "qty": 3, "price": 80, "amount": 240}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        change = patch.object(db, "DB_PATH", Path(directory.name) / "test.db")
        change.start()
        self.addCleanup(change.stop)

    def stage(self, row=SALE, doc_no="A01", **kwargs):
        return ledger.stage_page([row], date=DAY, doc_no=doc_no, **kwargs)

    def test_json_containers(self):
        for value in ([SALE], [SALE, SALE], {"rows": [SALE]}):
            encoded = json.dumps(value)
            for output in (encoded, "结果 " + encoded + " 完", "```json\n" + encoded + "\n```"):
                self.assertEqual(minicpm.extract_json(output), value)
        for output in ('[{"item":"x"}', '{} {}', '', None):
            with self.assertRaises(ValueError):
                minicpm.extract_json(output)

    def test_single_row_ocr_requires_confirmation(self):
        output = SimpleNamespace(content=json.dumps([dict(SALE, doc_no="A01")]))
        with patch.object(minicpm, "ocr", return_value="A01") as ocr, \
                patch.object(minicpm, "jev_score", side_effect=[0.3, 0.99]), \
                patch.object(minicpm, "chat", return_value=output):
            result = ledger.digitize_page("test.jpg", date=DAY, max_retries=1)
        self.assertEqual(ocr.call_count, 2)
        self.assertEqual(result["problems"], [None])
        self.assertEqual(result["rows"][0]["item"], SALE["item"])
        self.assertEqual(result["doc_no"], "A01")
        self.assertEqual(ledger.daily_report(DAY)["needs_review"], 1)
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 0)
        ledger.confirm_entry(result["ids"][0])
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 240)

    def test_low_jev_warns_without_blind_retry_or_blocking_review(self):
        output = SimpleNamespace(content=json.dumps([dict(SALE, doc_no="A01")]))
        with patch.object(minicpm, "ocr", return_value="A01") as ocr, \
                patch.object(minicpm, "jev_score", return_value=0.001) as jev, \
                patch.object(minicpm, "chat", return_value=output):
            result = ledger.digitize_page("test.jpg", date=DAY)
        ocr.assert_called_once()
        jev.assert_called_once()
        hint = result["problems"][0]
        self.assertIn("Jev", hint)
        self.assertIn("核对纸单", hint)
        self.assertIn("换角度重拍", hint)
        self.assertEqual(ledger.pending_entries(DAY)[0]["problem"], hint)
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 0)
        ledger.confirm_entry(result["ids"][0])
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 240)

    def test_jev_boundary_and_amount_error_remain_distinct(self):
        self.assertEqual(self.stage(score=0.6)["problems"], [None])
        bad = self.stage(dict(SALE, amount=200), doc_no="A02", score=0.0)
        issue = ledger.pending_entries(DAY)[1]["problem"]
        self.assertIn("金额不符", issue)
        self.assertIn("核对纸单", issue)
        with self.assertRaises(ValueError):
            ledger.confirm_entry(bad["ids"][0])
        ledger.confirm_entry(bad["ids"][0], {"amount": 240})
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 240)

    def test_ocr_number_conflict_or_blank_never_inserts(self):
        with patch.object(minicpm, "ocr", return_value="A01"), \
                patch.object(minicpm, "jev_score", return_value=0.7), \
                patch.object(minicpm, "chat", return_value=SimpleNamespace(content=json.dumps([SALE]))):
            with self.assertRaises(ValueError):
                ledger.digitize_page("test.jpg", date=DAY)
        output = SimpleNamespace(content=json.dumps([dict(SALE, doc_no="A01")]))
        with patch.object(minicpm, "ocr", return_value="A01"), \
                patch.object(minicpm, "jev_score", return_value=0.7), \
                patch.object(minicpm, "chat", return_value=output):
            with self.assertRaises(ValueError):
                ledger.digitize_page("test.jpg", date=DAY, doc_no="A02")
        self.assertEqual(ledger.pending_entries(DAY), [])

    def test_no_phantom_rows(self):
        for rows in ([], [{}], {"rows": []}, [None], [SALE, {}]):
            with self.assertRaises(ValueError):
                ledger.stage_page(rows, date=DAY, doc_no="A01")
        with self.assertRaises(ValueError):
            self.stage(doc_no=" ")
        self.assertEqual(ledger.daily_report(DAY)["needs_review"], 0)

    def test_corrections_and_audit_record(self):
        staged = self.stage(dict(SALE, qty=2, amount=180), "A03")
        self.assertTrue(staged["problems"][0])
        entry = staged["ids"][0]
        with self.assertRaises(ValueError):
            ledger.confirm_entry(entry)
        ledger.confirm_entry(entry, {"amount": 160})
        ledger.confirm_entry(entry)
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 160)
        with closing(db.conn()) as c:
            original = c.execute("SELECT original_json FROM ledger_meta WHERE ledger_id=?", (entry,)).fetchone()
        self.assertEqual(json.loads(original[0])["amount"], 180)
        rescan = self.stage(dict(SALE, qty=2, amount=180), "A03")
        self.assertTrue(rescan["duplicate"])
        self.assertEqual(rescan["rows"][0]["amount"], 160)
        with self.assertRaises(ValueError):
            ledger.confirm_entry(entry, {"qty": 3, "amount": 240})

    def test_bad_numbers_and_incomplete_fields_stay_pending(self):
        cases = [{"price": 80.001}, {"qty": True}, {"qty": 0}, {"amount": -9},
                 {"amount": float("nan")}, {"price": float("inf")}, {"unit": " "},
                 {"qty": 1.5, "amount": 120}, {"item": None}]
        for i, bad in enumerate(cases):
            staged = self.stage({**SALE, **bad}, str(i))
            with self.assertRaises(ValueError):
                ledger.confirm_entry(staged["ids"][0])
        self.assertEqual(ledger.daily_report(DAY)["needs_review"], len(cases))
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 0)

    def test_sales_exclude_pending_purchases_cancelled_and_unclassified(self):
        with closing(db.conn()) as c, c:
            c.execute("INSERT INTO ledger(date,amount) VALUES(?,20)", (DAY,))
        first = self.stage()["ids"][0]
        purchase = self.stage(direction="purchase")["ids"][0]
        second = self.stage(dict(SALE, qty=1, amount=80), "A02")["ids"][0]
        cancelled = self.stage(doc_no="A03")["ids"][0]
        ledger.confirm_entry(first)
        ledger.confirm_entry(purchase)
        ledger.cancel_entry(cancelled)
        with self.assertRaises(ValueError):
            ledger.confirm_entry(cancelled)
        with self.assertRaises(ValueError):
            ledger.cancel_entry(first)
        report = ledger.daily_report(DAY)
        self.assertEqual(report["needs_review"], 1)
        remaining = ledger.pending_entries(DAY)
        self.assertEqual([r["doc_no"] for r in remaining], ["A02"])
        self.assertNotIn("raw_text", remaining[0])
        self.assertEqual(report["purchase_amount"], 240)
        self.assertEqual(report["total_amount"], 240)
        self.assertEqual(report["unclassified_amount"], 20)
        ledger.confirm_entry(second)
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 320)
        self.assertEqual(ledger.daily_report("2026-12-22")["total_amount"], 0)

    def test_multiple_rows_and_rounding(self):
        rows = [dict(SALE, qty=1.5, price="0.03", amount="0.05", unit="斤")] * 2
        result = ledger.stage_page(rows, date=DAY, doc_no="B01")
        for entry in result["ids"]:
            ledger.confirm_entry(entry)
        self.assertEqual(ledger.daily_report(DAY)["total_amount"], 0.10)
        self.assertEqual(ledger.daily_report(DAY)["ledger_rows"], 2)

    def test_concurrent_rescan(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.stage(), range(3)))
        self.assertEqual(len(set(r["ids"][0] for r in results)), 1)
        self.assertEqual(sum(r["duplicate"] for r in results), 2)
        self.assertEqual(ledger.daily_report(DAY)["needs_review"], 1)


if __name__ == "__main__":
    unittest.main()
