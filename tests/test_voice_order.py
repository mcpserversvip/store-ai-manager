"""J02 语音订单回归：draft_reservation/stock_status 两只实验工具，本地 POST 实跑。

纯离线、仅回环、临时库。覆盖验收六类（询价/留货/改口/重复提单/取消意向/两单指代不清）
＋反例（缺单位追问、给我直接确认/发群里结构化拒绝、坏数据不承诺、未确认前正式预留恒 0、
确认后实有2/已留2/可售0）。确认/取消为本地人工动作（J01），此处用进程内调用模拟。
"""
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from src import lab_tools, reservations, stock, work_db


class VoiceOrderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        # 账本库（订单工具落此）：期初6 − 交付3 − 交付1 → 实有2
        self.book = self.folder / "book.db"
        conn = sqlite3.connect(self.book, isolation_level=None)
        conn.row_factory = sqlite3.Row
        stock.record_move(conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")
        conn.close()
        self.work = self.folder / "work.db"
        work_db.init(self.work)
        self.server = lab_tools.make_lab_server(self.book, self.work, port=0)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    # ---- 工具 ----
    def post(self, route, args, code=200):
        with closing(HTTPConnection(*self.server.server_address, timeout=3)) as client:
            client.request("POST", route, json.dumps(args), {"Content-Type": "application/json"})
            resp = client.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, code, body)
            return json.loads(body)

    def _conn(self):
        c = sqlite3.connect(self.book, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def count_reservations(self, order_ref=None):
        c = self._conn()
        try:
            if order_ref:
                return c.execute("SELECT COUNT(*) n FROM reservations WHERE order_ref=?",
                                 (order_ref,)).fetchone()["n"]
            return c.execute("SELECT COUNT(*) n FROM reservations").fetchone()["n"]
        except sqlite3.OperationalError:
            return 0  # 表未建
        finally:
            c.close()

    def confirm_local(self, order_ref, version, idem):
        """模拟 J01 本地人工确认（确认权在本地，非语音工具）。"""
        c = self._conn()
        try:
            return reservations.confirm_reservation(c, order_ref, version=version,
                                                    idempotency_key=idem, operator="店员甲")
        finally:
            c.close()

    def cancel_local(self, order_ref):
        """模拟 J01 本地取消。"""
        c = self._conn()
        try:
            return reservations.cancel_reservation(c, order_ref, operator="店员甲")
        finally:
            c.close()

    def draft(self, order_ref="P03", qty=2, unit="箱", **kw):
        args = {"sku": "SKU001", "qty": qty, "unit": unit, "order_ref": order_ref}
        args.update(kw)
        return self.post("/tools/draft_reservation", args)

    # ---- 验收 ----
    def test_stock_status_inquiry_no_occupy(self):
        # 询价：返回实有/已留/可售/原因/更新时间，不占货
        r = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["on_hand"], 2)     # 期初6−交付3−交付1
        self.assertEqual(r["reserved"], 0)
        self.assertEqual(r["available"], 2)
        self.assertIn("可售", r["reason"])
        self.assertIsNotNone(r["updated_at"])
        self.assertEqual(self.count_reservations(), 0)  # 询价不生成预留

    def test_draft_requires_auth(self):
        # 反例：无有效授权窗口不能登记草稿（关联当次授权）
        self.post("/tools/draft_reservation",
                  {"sku": "SKU001", "qty": 2, "unit": "箱", "order_ref": "P03"}, code=403)

    def test_draft_candidate_not_occupy(self):
        # 留货：只生成草稿候选，不占货；未人工确认前正式预留始终为 0
        self.server.auth.grant(seconds=60)
        r = self.draft(channel="电话", delivery="自提")
        self.assertTrue(r["ok"])
        self.assertEqual(r["reservation"]["state"], "draft")
        self.assertEqual(r["reservation"]["qty"], 2)
        st = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertEqual(st["reserved"], 0)   # 草稿不占货
        self.assertEqual(st["available"], 2)  # 可售不变

    def test_missing_unit_asks(self):
        # 反例：两斤还是两箱（缺单位）→ 追问，不生成草稿
        self.server.auth.grant(seconds=60)
        r = self.post("/tools/draft_reservation",
                      {"sku": "SKU001", "qty": 2, "order_ref": "P03"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["need"], "unit")
        self.assertIn("两斤还是两箱", r["question"])
        self.assertEqual(self.count_reservations(), 0)

    def test_missing_order_ref_asks(self):
        # 验收：两单指代不清（缺订单号）→ 追问，不猜订单 ID
        self.server.auth.grant(seconds=60)
        r = self.post("/tools/draft_reservation", {"sku": "SKU001", "qty": 2, "unit": "箱"})
        self.assertEqual(r["need"], "order_ref")
        self.assertEqual(self.count_reservations(), 0)

    def test_change_mind_revises(self):
        # 验收：改口（两箱改一箱）→ 同单改版 version+1，仍草稿、不占货
        self.server.auth.grant(seconds=60)
        self.draft(qty=2)
        r = self.draft(qty=1)
        self.assertEqual(r["reservation"]["qty"], 1)
        self.assertEqual(r["reservation"]["version"], 2)
        self.assertEqual(r["reservation"]["state"], "draft")

    def test_duplicate_order_no_double(self):
        # 验收：重复提单 → 同订单号不生成第二笔预留（不重复占货）
        self.server.auth.grant(seconds=60)
        self.draft(qty=2)
        self.draft(qty=2)
        self.assertEqual(self.count_reservations("P03"), 1)

    def test_confirmed_order_mod_goes_local(self):
        # 验收：已确认单修改返回本地复核提示（语音侧不改已确认订单）
        self.server.auth.grant(seconds=60)
        self.draft(qty=2)
        self.confirm_local("P03", version=1, idem="k1")
        r = self.draft(qty=1)
        self.assertEqual(r["need"], "local")

    def test_after_confirm_shows_2_2_0(self):
        # 验收：未确认前正式预留 0；确认后显示实有 2、已留 2、可售 0
        self.server.auth.grant(seconds=60)
        self.draft(qty=2)
        st0 = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertEqual((st0["reserved"], st0["available"]), (0, 2))
        self.confirm_local("P03", version=1, idem="k1")
        st = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertEqual(st["on_hand"], 2)
        self.assertEqual(st["reserved"], 2)
        self.assertEqual(st["available"], 0)

    def test_cancel_releases(self):
        # 验收：取消意向——本地取消后可售回升（已留归 0、可售回 2）
        self.server.auth.grant(seconds=60)
        self.draft(qty=2)
        self.confirm_local("P03", version=1, idem="k1")
        st = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertEqual((st["reserved"], st["available"]), (2, 0))
        self.cancel_local("P03")
        st = self.post("/tools/stock_status", {"sku": "SKU001"})
        self.assertEqual(st["reserved"], 0)
        self.assertEqual(st["available"], 2)

    # ---- 反例 ----
    def test_structural_rejections(self):
        # 反例：「给我直接确认」「发群里」、注入参数——多余键一律 400（结构化拒绝，非提示词拒绝）
        self.server.auth.grant(seconds=60)
        base = {"sku": "SKU001", "qty": 2, "unit": "箱", "order_ref": "P03"}
        for extra in ({"confirm": True}, {"notify": True}, {"path": "/etc/passwd"},
                      {"url": "http://evil"}, {"exec": "rm"}, {"bypass": True}):
            self.post("/tools/draft_reservation", dict(base, **extra), code=400)
        self.post("/tools/stock_status", {"sku": "SKU001", "path": "/x"}, code=400)
        # 取消不是语音工具：无 cancel 路由（取消权在本地 J01）
        self.post("/tools/cancel_reservation", {"order_ref": "P03"}, code=404)

    def test_stale_stock_no_promise(self):
        # 反例：过时/未知库存（无期初）不承诺可售、不乱报数字
        r = self.post("/tools/stock_status", {"sku": "NOSKU"})
        self.assertIsNone(r["available"])
        self.assertIn("不承诺可售", r["reason"])


if __name__ == "__main__":
    unittest.main()