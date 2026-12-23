"""X02 冻库调货分批签收回归：真实模块完整重演 11 步算例＋五态流转＋批次去重＋全部反例。纯离线。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src import fulfilment, receipt_flow, reconcile, reservations, stock, transfers
from src.transfers import TransferError


class TransferTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "stall_x02.db"
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

        # 初始状态（同 docs/examples/replay_stall.py）：期初 6，A01 交付 3 + 核准 240，A02 交付 1 + 核准 80
        stock.record_move(self.conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(self.conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(self.conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")
        self._confirm_sale("A01", 3, 80, 240)
        self._confirm_sale("A02", 1, 80, 80)

    def _confirm_sale(self, doc_no, qty, price, amount):
        staged = receipt_flow.stage(
            [{"item": "示例商品A", "qty": qty, "unit": "箱", "price": price, "amount": amount}],
            db_path=self.db_path, direction="sale", doc_no=doc_no, date="2026-12-23")
        receipt_flow.confirm(staged["ids"][0], db_path=self.db_path)
        return staged["ids"][0]

    def _snapshot(self):
        view = fulfilment.inventory_view(self.conn, "SKU001")
        transit = transfers.in_transit_qty(self.conn, "SKU001")
        sales = receipt_flow.report(date="2026-12-23", db_path=self.db_path)["total_amount"]
        # 顺序与 docs/examples/replay_stall.py 一致：(货架, 待发, 在途, 可售, 累计销售额)
        return (view["shelf"], view["waiting"], transit, view["sellable"], sales), view["on_hand"]

    def test_acceptance_real_modules_replay_11_steps(self):
        # 验收：用真实 stock/reservations/fulfilment/transfers/receipt_flow 逐一重演 11 步算例
        # 01 Q01 现场询价（只读，不占货）
        self.assertEqual(reservations.sellable(self.conn, "SKU001"), 2)
        self.assertEqual(self._snapshot(), ((2, 0, 0, 2, 320), 2))

        # 02 P03 电话确认留货 2 箱
        reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱", channel="phone")
        reservations.confirm_reservation(self.conn, "P03", version=1,
                                         idempotency_key="P03:v1", operator="店员甲")
        self.assertEqual(self._snapshot(), ((2, 0, 0, 0, 320), 2))

        # 03 P03 网单复述同号（重复忽略）
        r_dup = reservations.draft_reservation(self.conn, "P03", "SKU001", 2, "箱", channel="web")
        self.assertTrue(r_dup["idempotent"])
        self.assertEqual(self._snapshot(), ((2, 0, 0, 0, 320), 2))

        # 04 P04 现场再要一箱（可售不足拒绝）
        reservations.draft_reservation(self.conn, "P04", "SKU001", 1, "箱", channel="walkin")
        with self.assertRaises(reservations.ReservationError):
            reservations.confirm_reservation(self.conn, "P04", version=1,
                                             idempotency_key="P04:v1", operator="店员甲")
        self.assertEqual(self._snapshot(), ((2, 0, 0, 0, 320), 2))

        # 05 P03 拣出打包 2 箱
        fulfilment.pick(self.conn, "HO:P03:1", "P03", 2, operator="店员甲")
        self.assertEqual(self._snapshot(), ((0, 2, 0, 0, 320), 2))

        # 06 T01 冻库已发 4 箱（草稿 → 确认安排 → 已发出；发出不增现货，仅增在途 4）
        t_draft = transfers.create_draft(self.conn, "T01", "SKU001", 4, operator="店员甲")
        self.assertEqual((t_draft["state"], t_draft["in_transit"], t_draft["notified"]),
                         ("draft", 0, False))
        t_conf = transfers.confirm_transfer(self.conn, "T01", operator="店员甲")
        self.assertEqual((t_conf["state"], t_conf["in_transit"]), ("confirmed", 0))
        t_disp = transfers.dispatch_transfer(self.conn, "T01", operator="冻库员")
        self.assertEqual((t_disp["state"], t_disp["in_transit"]), ("dispatched", 4))
        self.assertEqual(self._snapshot(), ((0, 2, 4, 0, 320), 2))

        # 07 T01 首批实收 2 箱（R1）→ partial，实有 4、货架 2、待发 2、在途 2、可售 2
        b1 = transfers.receive_batch(self.conn, "T01", "R1", 2, operator="店员甲")
        self.assertEqual((b1["state"], b1["received_qty"], b1["in_transit"], b1["idempotent"]),
                         ("partial", 2, 2, False))
        self.assertEqual(self._snapshot(), ((2, 2, 2, 2, 320), 4))

        # 08 T01 重复扫码首批 R1（幂等忽略）
        b1_dup = transfers.receive_batch(self.conn, "T01", "R1", 2, operator="店员甲")
        self.assertTrue(b1_dup["idempotent"])
        self.assertEqual(self._snapshot(), ((2, 2, 2, 2, 320), 4))

        # 09 P03 交物流并核销售 → 实有 2、货架 2、待发 0、在途 2、可售 2、销售 480
        fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        self.assertEqual(self._snapshot(), ((2, 0, 2, 2, 320), 2))  # 交付后核销售前仍 320
        eid = self._confirm_sale("P03", 2, 80, 160)
        fulfilment.link_receipt(self.conn, "HO:P03:1", doc_no="P03", entry_id=eid)
        self.assertEqual(self._snapshot(), ((2, 0, 2, 2, 480), 2))

        # 10 P03 重复确认交付（幂等忽略）
        d_dup = fulfilment.deliver(self.conn, "HO:P03:1", operator="店员甲")
        self.assertTrue(d_dup["idempotent"])
        self.assertEqual(self._snapshot(), ((2, 0, 2, 2, 480), 2))

        # 11 T01 余货到齐 2 箱（R2）→ completed，实有 4、货架 4、待发 0、在途 0、可售 4、销售 480
        b2 = transfers.receive_batch(self.conn, "T01", "R2", 2, operator="店员甲")
        self.assertEqual((b2["state"], b2["received_qty"], b2["in_transit"], b2["idempotent"]),
                         ("completed", 4, 0, False))
        self.assertEqual(self._snapshot(), ((4, 0, 0, 4, 480), 4))

        # 按单与批次汇总核验
        summary = transfers.summary_by_transfer(self.conn, "T01")
        self.assertEqual(summary["state"], "completed")
        self.assertEqual([(b["batch"], b["qty"]) for b in summary["batches"]], [("R1", 2), ("R2", 2)])

    def test_negative_no_dispatch_over_receive_and_conflict(self):
        # 反例：无发货记录（不存在 / draft / confirmed）、超收、同号异量、同单同批异量全拦截
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T99", "R1", 1, operator="店员甲")  # 无单

        transfers.create_draft(self.conn, "T01", "SKU001", 4, operator="店员甲")
        with self.assertRaises(TransferError):
            transfers.create_draft(self.conn, "T01", "SKU001", 3, operator="店员甲")  # 同号异量
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R1", 1, operator="店员甲")  # draft 未发出

        transfers.confirm_transfer(self.conn, "T01", operator="店员甲")
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R1", 1, operator="店员甲")  # confirmed 未发出

        transfers.dispatch_transfer(self.conn, "T01", operator="冻库员")
        transfers.receive_batch(self.conn, "T01", "R1", 2, operator="店员甲")

        # 同单同批异量拒绝
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R1", 1, operator="店员甲")
        # 超收（已收 2 + 本次 3 > 4）拒绝
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R2", 3, operator="店员甲")
        # 实有未因失败请求被污染（原 2 + R1 2 = 4）
        self.assertEqual(stock.stock_status(self.conn, "SKU001")["on_hand"], 4)

        # 收满后再次收货（超收）拒绝
        transfers.receive_batch(self.conn, "T01", "R2", 2, operator="店员甲")
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R3", 1, operator="店员甲")

    def test_open_transfer_blocks_duplicate_restock_and_forbids_adding_shortfall(self):
        # 验收＋反例：查询未结单后再建议；客户缺口与补货建议相加必须拦截
        snap_low = reconcile.Snapshot(sku="SKU001", unit="箱", opening=6, received=0, sold=4,
                                      visible=2, threshold=3, target=6)
        # 无未结单：正常建议补 4 箱，客户缺口 1 箱单独列明，绝不相加成 5
        res_open = transfers.suggest_restock(self.conn, snap_low, customer_shortfall=1)
        self.assertEqual(res_open["reason_code"], reconcile.RC_RESTOCK)
        self.assertEqual(res_open["suggest_qty"], 4)
        self.assertEqual(res_open["customer_shortfall"], 1)
        self.assertFalse(res_open["shortfall_combined"])

        # 试图将客户缺口与补货建议相加 → 直接拦截
        with self.assertRaises(TransferError):
            transfers.suggest_restock(self.conn, snap_low, customer_shortfall=1, combine_shortfall=True)

        # 存在未结调货单（已确认安排或已发出）→ 阻止重复建议补货
        transfers.create_draft(self.conn, "T01", "SKU001", 4, operator="店员甲")
        transfers.confirm_transfer(self.conn, "T01", operator="店员甲")
        res_blocked = transfers.suggest_restock(self.conn, snap_low, customer_shortfall=1)
        self.assertEqual(res_blocked["reason_code"], reconcile.RC_REQUEST_OPEN)
        self.assertIsNone(res_blocked["suggest_qty"])
        self.assertEqual(res_blocked["open_transfer_refs"], ["T01"])

    def test_notification_requires_real_verified_receipt(self):
        # 反例：无真实回执不能说已通知（空对象、缺编号、失败状态、布尔 code 全拒绝）
        transfers.create_draft(self.conn, "T01", "SKU001", 4, operator="店员甲")
        for bad in (
            None,
            "ok",
            {},
            {"ok": True},                                      # 缺回执编号
            {"receipt_id": "", "ok": True},                    # 空编号
            {"receipt_id": "msg-1", "ok": False},              # 失败回执
            {"receipt_id": "msg-1", "code": False},            # 布尔 code
            {"receipt_id": "msg-1", "code": 500},              # 非零状态码
            {"receipt_id": "msg-1", "ok": False, "code": 0},   # 矛盾回执
        ):
            with self.assertRaises(TransferError):
                transfers.record_notification(self.conn, "T01", bad)
        self.assertFalse(transfers.summary_by_transfer(self.conn, "T01")["notified"])

        # 真实有效回执方可标记已通知，同回执幂等，异回执拒绝覆盖
        ok = transfers.record_notification(self.conn, "T01", {"receipt_id": "feishu-real-001", "code": 0})
        self.assertTrue(ok["notified"])
        self.assertEqual(ok["notify_receipt_id"], "feishu-real-001")
        self.assertTrue(
            transfers.record_notification(self.conn, "T01", {"receipt_id": "feishu-real-001", "code": 0})["idempotent"]
        )
        with self.assertRaises(TransferError):
            transfers.record_notification(self.conn, "T01", {"receipt_id": "feishu-other-002", "code": 0})

    def test_receive_batch_rollback_on_stock_conflict_and_table_isolation(self):
        # 事务回滚：stock_moves 动作键冲突时整事务回滚，received_qty 与 transfer_receipts 均无残留
        transfers.create_draft(self.conn, "T01", "SKU001", 4, operator="店员甲")
        transfers.confirm_transfer(self.conn, "T01", operator="店员甲")
        transfers.dispatch_transfer(self.conn, "T01", operator="冻库员")
        # 预埋同 action_id 异量冲突键
        stock.record_move(self.conn, "transfer:T01:batch:R1", "SKU001", 1, "receipt", "OTHER", batch="R1")
        with self.assertRaises(TransferError):
            transfers.receive_batch(self.conn, "T01", "R1", 2, operator="店员甲")
        row = transfers.summary_by_transfer(self.conn, "T01")
        self.assertEqual((row["state"], row["received_qty"], row["in_transit"]), ("dispatched", 0, 4))
        self.assertEqual(row["batches"], [])


if __name__ == "__main__":
    unittest.main()
