"""X01 打包与交接分账回归：拣货、归位、交物流、销售凭证关联、防二次扣货与退货路径。纯离线。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src import fulfilment, receipt_flow, reservations, stock
from src.fulfilment import FulfilmentError


class FulfilmentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "stall.db"
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

        # 基线：期初 6，A01 交付 3，A02 交付 1 → 实有 2；销售账核准 A01(240) + A02(80) = 320 元
        stock.record_move(self.conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(self.conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(self.conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")
        self._seed_confirmed_sale("A01", 3, 80, 240)
        self._seed_confirmed_sale("A02", 1, 80, 80)

        # P03 确认预留 2 箱
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱", channel="phone")
        reservations.confirm_reservation(self.conn, "P03", version=1,
                                         idempotency_key="P03:v1", operator="店员甲")

    def _seed_confirmed_sale(self, doc_no, qty, price, amount):
        staged = receipt_flow.stage(
            [{"item": "示例商品A", "qty": qty, "unit": "箱", "price": price, "amount": amount}],
            db_path=self.db_path, direction="sale", doc_no=doc_no, date="2026-12-23")
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)

    def _sales_yuan(self):
        return receipt_flow.report(date="2026-12-23", db_path=self.db_path)["total_amount"]

    def test_acceptance_pick_deliver_and_independent_sales_confirm(self):
        # 验收：P03 打包后货架 0、待发 2、实有 2；无调入时交接后实有 0、预留 0，销售仍 320，另核准才 480
        v0 = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v0["shelf"], v0["waiting"], v0["on_hand"], v0["reserved"], v0["sellable"]),
                         (2, 0, 2, 2, 0))
        self.assertEqual(self._sales_yuan(), 320)

        # 1. P03 拣货打包
        p = fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        self.assertEqual(p["state"], "picked")
        self.assertFalse(p["idempotent"])
        v1 = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v1["shelf"], v1["waiting"], v1["on_hand"], v1["reserved"], v1["sellable"]),
                         (0, 2, 2, 2, 0))
        self.assertEqual(self._sales_yuan(), 320)

        # 2. 无调入时交接物流：释放预留并扣实物，但销售仍 320
        d = fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        self.assertEqual(d["state"], "delivered")
        self.assertEqual(d["stock_action_id"], "handover:HO:P03:1")
        v2 = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v2["shelf"], v2["waiting"], v2["on_hand"], v2["reserved"], v2["sellable"]),
                         (0, 0, 0, 0, 0))
        self.assertEqual(self._sales_yuan(), 320)  # 销售核准独立处理，未提前入账

        # 3. 关联销售凭证（仍不入账、不二次扣货）
        staged = receipt_flow.stage(
            [{"item": "示例商品A", "qty": 2, "unit": "箱", "price": 80, "amount": 160}],
            db_path=self.db_path, direction="sale", doc_no="P03", date="2026-12-23")
        eid = staged["ids"][0]
        linked = fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03", entry_id=eid)
        self.assertEqual(linked["receipt_doc_no"], "P03")
        self.assertEqual(linked["receipt_entry_id"], eid)
        self.assertEqual(self._sales_yuan(), 320)

        # 4. 另人工核准销售 → 480 元，实物保持 0 不二次扣减
        receipt_flow.confirm(eid, db_path=self.db_path)
        self.assertEqual(self._sales_yuan(), 480)
        v3 = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v3["on_hand"], v3["reserved"], v3["sellable"]), (0, 0, 0))

    def test_duplicate_delivery_and_rescan_paper_never_double_deduct(self):
        # 反例：重复交付、补拍纸单不二次扣货
        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        # 重复拣货幂等
        p2 = fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        self.assertTrue(p2["idempotent"])

        d1 = fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        self.assertFalse(d1["idempotent"])
        moves_after_first = self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]

        # 重复交付同键：幂等忽略，不二次扣货
        d2 = fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲", qty=2)
        self.assertTrue(d2["idempotent"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0],
                         moves_after_first)
        self.assertEqual(fulfilment.inventory_view(self.conn, "SKU001")["on_hand"], 0)

        # 补拍/重扫纸单并核准销售：不二次扣货
        s1 = receipt_flow.stage(
            [{"item": "示例商品A", "qty": 2, "unit": "箱", "price": 80, "amount": 160}],
            db_path=self.db_path, direction="sale", doc_no="P03", date="2026-12-23")
        s2 = receipt_flow.stage(
            [{"item": "示例商品A", "qty": 2, "unit": "箱", "price": 80, "amount": 160}],
            db_path=self.db_path, direction="sale", doc_no="P03", date="2026-12-23")
        self.assertTrue(s2["duplicate"])
        fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03", entry_id=s1["ids"][0])
        self.assertTrue(fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03",
                                                entry_id=s1["ids"][0])["idempotent"])
        receipt_flow.confirm(s1["ids"][0], db_path=self.db_path)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0],
                         moves_after_first)
        self.assertEqual(fulfilment.inventory_view(self.conn, "SKU001")["on_hand"], 0)

    def test_picked_cannot_cancel_until_returned_to_shelf(self):
        # 反例：未归位不能直接取消已拣货；核实归位后才可取消并释放可售
        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")

        # 直接取消（无论经 fulfilment 还是 W02 原接口）均被拒
        with self.assertRaises(FulfilmentError):
            fulfilment.cancel_order_checked(self.conn, "P03", operator="店员甲")
        with self.assertRaises(reservations.ReservationError):
            reservations.cancel_reservation(self.conn, "P03", operator="店员甲")

        # 核实归位：待发 2→0，货架 0→2，仍保持已留 2（未取消前不释放预留）
        r1 = fulfilment.return_to_shelf(self.conn, "HO:P03:1", operator="店员甲")
        self.assertEqual(r1["state"], "returned")
        self.assertTrue(fulfilment.return_to_shelf(self.conn, "HO:P03:1", operator="店员甲")["idempotent"])
        v_ret = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v_ret["shelf"], v_ret["waiting"], v_ret["reserved"], v_ret["sellable"]),
                         (2, 0, 2, 0))

        # 归位后再取消：释放预留，可售回到 2
        c = fulfilment.cancel_order_checked(self.conn, "P03", operator="店员甲")
        self.assertEqual(c["state"], "cancelled")
        v_can = fulfilment.inventory_view(self.conn, "SKU001")
        self.assertEqual((v_can["shelf"], v_can["waiting"], v_can["reserved"], v_can["sellable"]),
                         (2, 0, 0, 2))

    def test_delivered_requires_explicit_return_path(self):
        # 反例：已交付不可直接归位或取消，须走明确退货路径并核对退货入库与上限
        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")

        with self.assertRaises(FulfilmentError):
            fulfilment.return_to_shelf(self.conn, "HO:P03:1", operator="店员甲")
        with self.assertRaises(FulfilmentError):
            fulfilment.cancel_order_checked(self.conn, "P03", operator="店员甲")

        # 退货路径：部分退回 1 箱 → 实有 0→1、可售 1；同键幂等；超退拒绝；同键异量拒绝
        ret1 = fulfilment.record_return(self.conn, "RET:P03:1", "HO:P03:1", 1,
                                        operator="店员甲", reason="客户少要一箱退回")
        self.assertFalse(ret1["idempotent"])
        self.assertEqual(fulfilment.inventory_view(self.conn, "SKU001")["on_hand"], 1)

        ret1_dup = fulfilment.record_return(self.conn, "RET:P03:1", "HO:P03:1", 1,
                                            operator="店员甲", reason="客户少要一箱退回")
        self.assertTrue(ret1_dup["idempotent"])
        self.assertEqual(fulfilment.inventory_view(self.conn, "SKU001")["on_hand"], 1)

        with self.assertRaises(FulfilmentError):
            fulfilment.record_return(self.conn, "RET:P03:1", "HO:P03:1", 2,
                                     operator="店员甲", reason="同键异量")
        with self.assertRaises(FulfilmentError):
            fulfilment.record_return(self.conn, "RET:P03:2", "HO:P03:1", 2,
                                     operator="店员甲", reason="超过原交付量")

        # 再退剩余 1 箱 → 实有回到 2；历史交接记录仍保持 delivered
        fulfilment.record_return(self.conn, "RET:P03:2", "HO:P03:1", 1,
                                 operator="店员甲", reason="余箱退回")
        self.assertEqual(fulfilment.inventory_view(self.conn, "SKU001")["on_hand"], 2)
        row = self.conn.execute("SELECT state FROM fulfilments WHERE handover_key='HO:P03:1'").fetchone()
        self.assertEqual(row["state"], "delivered")

    def test_conflict_and_invalid_inputs_rejected_without_side_effects(self):
        # 反例：同键异量、未确认草稿拣货、数量不符、布尔数量、未交付关联凭证均拒绝
        reservations.draft_reservation(self.conn, "P05", "SKU001", 1, "箱")
        with self.assertRaises(FulfilmentError):
            fulfilment.pick(self.conn, "HO:P05:1", "P05", 1, operator="店员甲")  # 草稿未确认
        with self.assertRaises(FulfilmentError):
            fulfilment.pick(self.conn, "HO:P03:bad", "P03", 1, operator="店员甲")  # 数量不符
        with self.assertRaises(FulfilmentError):
            fulfilment.pick(self.conn, "HO:P03:bool", "P03", True, operator="店员甲")  # 布尔数量

        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        with self.assertRaises(FulfilmentError):
            fulfilment.pick(self.conn, "HO:P03:1", "P03", 1, operator="店员甲")  # 同键异量
        with self.assertRaises(FulfilmentError):
            fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲", qty=1)  # 交付异量
        with self.assertRaises(FulfilmentError):
            fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03")  # 未交付不可关联凭证
        with self.assertRaises(FulfilmentError):
            fulfilment.record_return(self.conn, "RET:1", "HO:P03:1", 1,
                                     operator="店员甲", reason="未交付不能退货")

        # 交付后不可改绑其它销售单号
        fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03", entry_id=1)
        with self.assertRaises(FulfilmentError):
            fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P99", entry_id=2)

    def test_deliver_rollback_on_stock_conflict_and_returned_cannot_deliver(self):
        # 事务回滚：交付内 stock 冲突时回滚，预留与已拣状态无半状态残留
        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        # 预埋同 action_id 但异量的冲突动作键，触发 stock.record_move 拒绝
        stock.record_move(self.conn, "handover:HO:P03:1", "SKU001", 1, "delivery", "OTHER")
        with self.assertRaises(FulfilmentError):
            fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        # 校验回滚：fulfilments 仍为 picked，reservations 仍为 confirmed 且 picked_qty=2
        f_row = self.conn.execute("SELECT state FROM fulfilments WHERE handover_key='HO:P03:1'").fetchone()
        r_row = self.conn.execute("SELECT state, picked_qty FROM reservations WHERE order_ref='P03'").fetchone()
        self.assertEqual(f_row["state"], "picked")
        self.assertEqual((r_row["state"], r_row["picked_qty"]), ("confirmed", 2))

        # 归位后状态为 returned，不可直接交付
        fulfilment.return_to_shelf(self.conn, "HO:P03:1", operator="店员甲")
        with self.assertRaises(FulfilmentError):
            fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")


if __name__ == "__main__":
    unittest.main()
