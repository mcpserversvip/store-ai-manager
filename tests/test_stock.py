"""W01 实物变动回归：临时库（autocommit 连接），验证期初/交付/签收累加、动作键去重与全部反例。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src import stock


class StockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "stock.db"
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

    def move(self, action_id, sku, qty, kind, ref, **kw):
        return stock.record_move(self.conn, action_id, sku, qty, kind, ref, **kw)

    def status(self, sku, **kw):
        return stock.stock_status(self.conn, sku, **kw)

    def test_acceptance_opening6_delivery3_delivery1_onhand2(self):
        # 验收：期初 6、出库 3 再出库 1，实有 2；可售 2
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        self.move("D-002", "SKU001", 1, "delivery", "A02")
        st = self.status("SKU001")
        self.assertEqual(st["on_hand"], 2)
        self.assertEqual(st["available"], 2)
        self.assertTrue(st["has_opening"])

    def test_receipt_adds_back_by_batch(self):
        # 签收按批次加回
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        self.move("R-001", "SKU001", 2, "receipt", "T01", batch="R1")
        self.assertEqual(self.status("SKU001")["on_hand"], 5)

    def test_query_does_not_deduct(self):
        # 查数（重复 stock_status）不扣实物
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        for _ in range(3):
            self.assertEqual(self.status("SKU001")["on_hand"], 6)

    def test_duplicate_same_key_same_content_no_increase(self):
        # 重复同键同内容不增
        first = self.move("D-001", "SKU001", 3, "delivery", "A01")
        second = self.move("D-001", "SKU001", 3, "delivery", "A01")
        self.assertTrue(first["recorded"])
        self.assertTrue(second["duplicate"])
        self.assertFalse(second["recorded"])
        rows = self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]
        self.assertEqual(rows, 1)

    def test_same_key_different_content_requires_review(self):
        # 同号异量要求复核（拒绝）
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        with self.assertRaises(stock.StockError):
            self.move("D-001", "SKU001", 1, "delivery", "A01")

    def test_no_opening_not_promise_available(self):
        # 没有期初不承诺可售（available=None）
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        st = self.status("SKU001")
        self.assertFalse(st["has_opening"])
        self.assertIsNone(st["available"])

    def test_negative_stock_not_promise_available(self):
        # 负库存（超发）不承诺可售
        self.move("OP-001", "SKU001", 2, "opening", "OPEN")
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        st = self.status("SKU001")
        self.assertEqual(st["on_hand"], -1)
        self.assertIsNone(st["available"])

    def test_fractional_box_rejected(self):
        # 散称混入（箱装小数数量）拒绝
        with self.assertRaises(stock.StockError):
            self.move("D-001", "SKU001", 1.5, "delivery", "A01")

    def test_bool_qty_rejected(self):
        # 布尔数量无效
        with self.assertRaises(stock.StockError):
            self.move("D-001", "SKU001", True, "delivery", "A01")

    def test_zero_qty_delivery_rejected(self):
        # 非盘点数量须为正（0 拒绝）
        with self.assertRaises(stock.StockError):
            self.move("D-001", "SKU001", 0, "delivery", "A01")

    def test_unknown_kind_rejected(self):
        # 未知变动拒绝
        with self.assertRaises(stock.StockError):
            self.move("X-001", "SKU001", 1, "teleport", "A01")

    def test_stocktake_allows_zero_and_not_delta_in_w01(self):
        # 盘点允许 0；W01 只记录不改实有（对账由 M01）
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        self.move("C-001", "SKU001", 0, "stocktake", "COUNT")
        self.assertEqual(self.status("SKU001")["on_hand"], 6)

    def test_cross_store_isolated(self):
        # 跨店隔离：同动作键不同店互不干扰
        self.move("OP-001", "SKU001", 6, "opening", "OPEN", store_id="storeA")
        self.move("OP-001", "SKU001", 4, "opening", "OPEN", store_id="storeB")
        self.assertEqual(self.status("SKU001", store_id="storeA")["on_hand"], 6)
        self.assertEqual(self.status("SKU001", store_id="storeB")["on_hand"], 4)

    def test_physical_version_monotonic(self):
        # 实物版本随变动递增（供 M01 对账）
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        v1 = self.status("SKU001")["physical_version"]
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        v2 = self.status("SKU001")["physical_version"]
        self.assertGreater(v2, v1)

    def test_in_transaction_balance_read_for_w02(self):
        # 暴露事务内余额读取：同一连接读到一致余额（W02 预留确认时用）
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")
        self.move("D-001", "SKU001", 3, "delivery", "A01")
        self.assertEqual(self.status("SKU001")["on_hand"], 3)
        self.assertEqual(self.status("SKU001")["available"], 3)

    def test_transaction_rollback_not_persisted(self):
        # 回滚断言：事务内登记被回滚则实物变动不落库（W02 事务内预留回滚场景）
        self.move("OP-001", "SKU001", 6, "opening", "OPEN")  # 先经 autocommit 落库期初
        tx = sqlite3.connect(self.db_path)  # 事务型连接
        tx.row_factory = sqlite3.Row
        stock.record_move(tx, "D-001", "SKU001", 3, "delivery", "A01")  # 事务内登记（未提交）
        tx.rollback()
        tx.close()
        self.assertEqual(self.status("SKU001")["on_hand"], 6)  # 交付未落库，实有仍为期初


if __name__ == "__main__":
    unittest.main()