"""W02 预留与取消回归：临时库＋W01 实有基线，验证验收流程与全部反例。纯离线。"""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from src import reservations, stock
from src.reservations import ReservationError


class ReservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "resv.db"
        self.conn = self._connect()
        self.addCleanup(self.conn.close)
        # 基线：期初 6、A01 交付 3、A02 交付 1 → 实有 2（同 M02 上下文）
        stock.record_move(self.conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(self.conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(self.conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")

    def _connect(self):
        # W02 确认走显式 BEGIN IMMEDIATE 短写事务防超卖，要求连接为 autocommit 模式
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def test_baseline_inquiry_and_draft_do_not_occupy(self):
        # 基线实有 2；询价与草稿可售仍 2（不占货）
        self.assertEqual(stock.stock_status(self.conn, "SKU001")["on_hand"], 2)
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 2)
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱", channel="电话")
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 2)  # 草稿不占货

    def test_confirm_p03_sellable_zero_onhand_unchanged(self):
        # 确认 P03 留两箱后实有仍 2、可售 0
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱", channel="电话")
        r = reservations.confirm_reservation(self.conn, "P03", version=1,
                                             idempotency_key="k-P03", operator="店员甲")
        self.assertEqual(r["state"], "confirmed")
        self.assertEqual(stock.stock_status(self.conn, "SKU001")["on_hand"], 2)  # 实有仍 2
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)          # 可售 0

    def test_same_ref_replay_idempotent(self):
        # 同号网单重放（同幂等键）无变化
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        first = reservations.confirm_reservation(self.conn, "P03", version=1,
                                                 idempotency_key="k-P03", operator="甲")
        replay = reservations.confirm_reservation(self.conn, "P03", version=1,
                                                  idempotency_key="k-P03", operator="甲")
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["qty"], first["qty"])
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)

    def test_oversell_p04_rejected(self):
        # P04 再要一箱明确拒绝（可售 0）
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")
        reservations.draft_reservation(self.conn, "P04", "SKU001", 1, "箱")
        with self.assertRaises(ReservationError):
            reservations.confirm_reservation(self.conn, "P04", version=1, idempotency_key="k2", operator="乙")
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)  # 未超卖

    def test_two_connections_concurrent_only_one_succeeds(self):
        # 两个连接并发抢 2 只（可售 2），只成功一次
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.draft_reservation(self.conn, "P05", "SKU001", 2, "箱")
        results = {}

        def confirm(ref, key):
            c = self._connect()
            try:
                reservations.confirm_reservation(c, ref, version=1, idempotency_key=key, operator="op")
                results[ref] = "ok"
            except ReservationError:
                results[ref] = "rejected"
            finally:
                c.close()

        threads = [threading.Thread(target=confirm, args=("P03", "kA")),
                   threading.Thread(target=confirm, args=("P05", "kB"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for v in results.values() if v == "ok"), 1)  # 只成功一次
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)      # 不超卖

    def test_same_ref_different_qty_rejected(self):
        # 同号异量拒绝（已确认不可改）
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")
        with self.assertRaises(ReservationError):
            reservations.draft_reservation(self.conn, "P03", "SKU001", 1, "箱")

    def test_stale_draft_version_rejected(self):
        # 旧草稿确认拒绝（改版后 version+1，旧版本号确认失败）
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")  # 改版 → version 2
        with self.assertRaises(ReservationError):
            reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")

    def test_cancelled_late_confirm_rejected(self):
        # 取消后迟到回调拒绝
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.cancel_reservation(self.conn, "P03", operator="甲")
        with self.assertRaises(ReservationError):
            reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")

    def test_cancel_releases_sellable(self):
        # 取消释放：确认可售 0，取消后可售回 2
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)
        reservations.cancel_reservation(self.conn, "P03", operator="甲")
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 2)

    def test_cancel_picked_needs_return_to_shelf(self):
        # 已拣部分须先核实归位才能取消
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")
        self.conn.execute("UPDATE reservations SET picked_qty=2 WHERE order_ref='P03'")
        with self.assertRaises(ReservationError):
            reservations.cancel_reservation(self.conn, "P03", operator="甲")
        r = reservations.cancel_reservation(self.conn, "P03", operator="甲", returned_to_shelf=True)
        self.assertEqual(r["state"], "cancelled")

    def test_no_opening_no_promise(self):
        # 无当前盘点（无期初）不承诺可售、确认拒绝
        fresh = sqlite3.connect(":memory:", isolation_level=None)
        fresh.row_factory = sqlite3.Row
        self.addCleanup(fresh.close)
        self.assertIsNone(reservations.sellable(fresh, "SKU001"))
        reservations.draft_reservation(fresh, "P09", "SKU001", 1, "箱")
        with self.assertRaises(ReservationError):
            reservations.confirm_reservation(fresh, "P09", version=1, idempotency_key="k", operator="甲")

    def test_cross_day_no_new_identity(self):
        # 跨日补单不重新生成业务身份：已取消订单不可重 draft
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.cancel_reservation(self.conn, "P03", operator="甲")
        with self.assertRaises(ReservationError):
            reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")

    def test_failed_confirm_no_residual(self):
        # 失败事务无残留预留：超卖确认后，另一单仍是草稿、可售不被多扣
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.draft_reservation(self.conn, "P05", "SKU001", 2, "箱")
        reservations.confirm_reservation(self.conn, "P03", version=1, idempotency_key="k1", operator="甲")
        with self.assertRaises(ReservationError):
            reservations.confirm_reservation(self.conn, "P05", version=1, idempotency_key="k2", operator="乙")
        row = self.conn.execute("SELECT state FROM reservations WHERE order_ref='P05'").fetchone()
        self.assertEqual(row["state"], "draft")  # P05 仍草稿，无残留确认
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 0)

    def test_same_product_qty_not_merged(self):
        # 相同品名数量不自动合并：不同 order_ref 各自独立
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱")
        reservations.draft_reservation(self.conn, "P06", "SKU001", 2, "箱")
        rows = self.conn.execute("SELECT COUNT(*) AS n FROM reservations").fetchone()["n"]
        self.assertEqual(rows, 2)


if __name__ == "__main__":
    unittest.main()