import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from board.main import build_config
from scripts.store_tools import seed_demo
from src import db
from src.modules.ledger import stage_page, confirm_entry, cancel_entry
from src.store_tools import ROOT, make_server, today


class StoreToolsTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "test ?#.db"
        seed_demo(self.path)
        self.server = make_server(self.path, demo=True, port=0)
        self.addCleanup(self.server.server_close)
        self.worker = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.shutdown)

    def post(self, route, args=None, code=200):
        with closing(HTTPConnection(*self.server.server_address, timeout=3)) as client:
            client.request("POST", "/tools/"+route, json.dumps({} if args is None else args),
                           {"Content-Type":"application/json"})
            resp = client.getresponse()
            self.assertEqual(resp.status, code)
            return json.load(resp)

    def test_demo_approval_and_live_totals(self):
        self.assertEqual(self.post("pending")["pending_count"], 1)
        self.assertEqual(self.post("ledger")["confirmed_sales_yuan"], 240)
        with patch.object(db, "DB_PATH", self.path):
            confirm_entry(2)
            for no in ("B01", "B02"):
                r = stage_page([dict(item="测试", qty=1, unit="件", price=4, amount=4)],
                               doc_no=no, direction="purchase")
                (confirm_entry if no == "B01" else cancel_entry)(r["ids"][0])
        self.assertEqual(self.post("pending")["pending_count"], 0)
        self.assertEqual(self.post("ledger")["confirmed_sales_yuan"], 320)
        self.assertEqual(self.post("ledger", {"keyword":"示例"})["confirmed_count"], 2)
        self.assertEqual(self.post("ledger", {"date":"2020-01-01"})["recent"], [])
        self.assertEqual(self.post("ledger", {"keyword":"'"})["recent"], [])

    def test_missing_and_corrupt_do_not_report_zero(self):
        self.path.unlink()
        result = self.post("pending", code=503)
        self.assertFalse(result["ok"])
        self.assertNotIn("pending_count", result)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"broken")
        self.assertFalse(self.post("pending", code=503)["ok"])

    def test_read_only_routes_and_validation(self):
        before = self.path.read_bytes()
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.post("pending", {"date":today()}, 400)
        self.post("ledger", {"date":"2026-02-30"}, 400)
        self.post("ledger", {"keyword":False}, 400)
        self.post("ledger", {"keyword":"x"*4096}, 400)
        self.post("confirm", {"id":2}, 404)
        self.post("pending")
        self.post("inventory")
        self.post("ledger")
        self.assertEqual(before, self.path.read_bytes())
        with self.assertRaises(FileExistsError):
            seed_demo(self.path)

    def test_latest_per_sku_preserves_unknown(self):
        self.assertEqual(self.post("inventory")["items"][0]["visible_qty"], 2)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("INSERT INTO inventory_snapshots(ts,sku_id,est_qty) VALUES('2098','SKU001',NULL)")
            c.execute("INSERT INTO inventory_snapshots(ts,sku_id,est_qty) VALUES('2099','SKU002',0)")
        self.server.catalog.append(dict(id="SKU002", name="第二款", unit="袋", reorder_threshold=5))
        self.assertIsNone(self.post("inventory", {"sku":"SKU001"})["items"][0]["visible_qty"])
        self.assertEqual(self.post("inventory", {"sku":"第二款"})["items"][0]["visible_qty"], 0)
        self.assertEqual(self.post("inventory", {"sku":"没有此货"})["items"], [])

    def test_legacy_database(self):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("DROP TABLE ledger_meta")
        self.assertIsNone(self.post("ledger")["confirmed_sales_yuan"])
        self.assertEqual(self.post("pending")["pending_count"], 1)

    def test_distinguish_missing_partial_and_confirmed_zero(self):
        self.assertIsNone(self.post("ledger", {"keyword":"没有此货"})["confirmed_sales_yuan"])
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("INSERT INTO ledger(date,item,amount) VALUES(?, '旧账', 150)", (today(),))
        self.assertIsNone(self.post("ledger", {"keyword":"旧账"})["confirmed_sales_yuan"])
        mixed = self.post("ledger")
        self.assertEqual(mixed["confirmed_sales_yuan"], 240)
        self.assertIn("1笔未分类", mixed["answer"])
        with patch.object(db, "DB_PATH", self.path):
            p = stage_page([dict(item="采购品", qty=1, unit="件", price=4, amount=4)],
                           doc_no="I01", direction="purchase")
            confirm_entry(p["ids"][0])
        self.assertEqual(self.post("ledger", {"keyword":"采购品"})["confirmed_sales_yuan"], 0)

    def test_draft_matches_registered_endpoints(self):
        base = json.loads((ROOT / "config/o5_harness.draft.json").read_text())
        base["audio"]["extra"] = "preserved"
        temp = self.path.parent / "config.example.json"
        temp.write_text(json.dumps(base))
        output = build_config(temp.parent)
        self.assertFalse(output["foregroundMemory"]["enabled"])
        self.assertFalse(output["foreground"]["autoStartSession"])
        self.assertEqual(output["foreground"]["mode"], "audio")
        self.assertEqual(output["audio"]["extra"], "preserved")
        for tool in output["tools"]["custom"]["http"]:
            self.assertTrue(tool["url"].startswith("http://127.0.0.1:8000/tools/"))
            self.assertTrue(self.post(tool["url"].split("/")[-1])["ok"])
