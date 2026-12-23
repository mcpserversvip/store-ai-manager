"""J01 本地核对确认回归：临时库＋CLI 子进程实跑（忠实真实命令，产出命令序列与屏幕样例）。纯离线。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import reservations, stock

ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "scripts" / "review_order.py")


class ReviewOrderCliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "orders.db"
        # 进程内建库：实有 2（期初6−A01交付3−A02交付1）＋草稿 P03 两箱
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        stock.record_move(conn, "opening:SKU001", "SKU001", 6, "opening", "INIT")
        stock.record_move(conn, "dispatch:A01", "SKU001", 3, "delivery", "A01")
        stock.record_move(conn, "dispatch:A02", "SKU001", 1, "delivery", "A02")
        reservations.draft_reservation(conn, "P03", "SKU001", 2, "箱", channel="电话", delivery="自提")
        conn.close()

    def run_cli(self, *args, expect_ok=True):
        proc = subprocess.run([sys.executable, CLI, "--db", str(self.db_path), *args],
                              capture_output=True, text=True)
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
        return proc

    def test_list_and_show(self):
        out = json.loads(self.run_cli("list").stdout)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["reservations"][0]["order_ref"], "P03")
        self.assertEqual(out["reservations"][0]["qty"], 2)
        self.assertEqual(out["reservations"][0]["state"], "draft")
        self.assertIn("核对", out["reservations"][0]["risk"])
        out = json.loads(self.run_cli("show", "P03").stdout)
        self.assertEqual(out["reservation"]["version"], 1)
        self.assertEqual(out["reservation"]["channel"], "电话")

    def test_edit_two_to_one_reread_version_confirm_duplicate(self):
        # 从两箱改一箱 → 重读版本(+1) → 确认 → 重复点击幂等
        out = json.loads(self.run_cli("edit", "P03", "--qty", "1", "--version", "1",
                                      "--operator", "店员甲").stdout)
        self.assertEqual(out["reservation"]["qty"], 1)
        self.assertEqual(out["reservation"]["version"], 2)
        out = json.loads(self.run_cli("confirm", "P03", "--version", "2", "--operator", "店员甲").stdout)
        self.assertEqual(out["state"], "confirmed")
        again = json.loads(self.run_cli("confirm", "P03", "--version", "2", "--operator", "店员甲").stdout)
        self.assertTrue(again.get("idempotent"))

    def test_cancel_releases(self):
        self.run_cli("edit", "P03", "--qty", "1", "--version", "1", "--operator", "甲")
        self.run_cli("confirm", "P03", "--version", "2", "--operator", "甲")
        out = json.loads(self.run_cli("cancel", "P03", "--operator", "甲").stdout)
        self.assertEqual(out["state"], "cancelled")

    def test_reopen_db_persists(self):
        # 重开库复查：状态持久化
        self.run_cli("edit", "P03", "--qty", "1", "--version", "1", "--operator", "甲")
        self.run_cli("confirm", "P03", "--version", "2", "--operator", "甲")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT state, qty, version FROM reservations WHERE order_ref='P03'").fetchone()
        conn.close()
        self.assertEqual((row["state"], row["qty"], row["version"]), ("confirmed", 1, 2))

    def test_only_target_order_no_new_sales(self):
        # 只影响目标订单且不新增销售（J01 不写 ledger 销售行）
        self.run_cli("confirm", "P03", "--version", "1", "--operator", "甲")
        conn = sqlite3.connect(self.db_path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertNotIn("ledger", tables)

    def test_help_gives_reproducible_commands(self):
        proc = subprocess.run([sys.executable, CLI, "--help"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("review_order.py --db", proc.stdout)

    def test_unknown_order_rejected(self):
        # 单号不明拒绝
        proc = self.run_cli("show", "NOPE", expect_ok=False)
        self.assertIn("单号不明", proc.stderr)

    def test_stale_version_rejected(self):
        # 旧版本拒绝
        proc = self.run_cli("confirm", "P03", "--version", "9", "--operator", "甲", expect_ok=False)
        self.assertIn("拒绝", proc.stderr)

    def test_cross_db_rejected(self):
        # 跨库拒绝：另一库（有表结构但无 P03）不认该单
        other = self.db_path.parent / "other.db"
        oc = sqlite3.connect(other, isolation_level=None)
        reservations.sellable(oc, "SKU001")  # 建 reservations/stock_moves 表结构（空库）
        oc.close()
        proc = subprocess.run([sys.executable, CLI, "--db", str(other), "show", "P03"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("单号不明", proc.stderr)

    def test_missing_operator_rejected(self):
        # 无权限：confirm 缺 --operator 拒绝（模糊输入「好」同样无捷径）
        proc = subprocess.run([sys.executable, CLI, "--db", str(self.db_path),
                               "confirm", "P03", "--version", "1"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)

    def test_missing_db_not_fallback(self):
        # 缺库不回落默认库
        proc = subprocess.run([sys.executable, CLI, "--db", str(self.db_path.parent / "nope.db"), "list"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()