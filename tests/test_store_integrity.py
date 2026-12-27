"""Cross-entry regression tests with temporary SQLite files and no live services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from board import pineakeeper as app, pineakeeper_ui as ui, pineakeeper_web as web
from board.pineakeeper_render import ModernRenderer
from src import chestnut_ops as ops, db, feishu_notify, imu_guard, receipt_flow, store_data, store_tools
from src.modules import patrol, attendance

LINE = dict(customer="甲", region="内江", variety="勾七", qty=200, unit="斤", amount=1600)


class StoreIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = app.ensure_persistent_db(self.root / "test.db")

    def sale(self, *lines, **kwargs):
        return ops.create_draft(self.path, kind="sale", lines=list(lines) or [LINE], **kwargs)

    def confirm(self, draft, allow=False):
        return ops.confirm_draft(self.path, draft["draft_id"], version=draft["version"], allow_duplicates=allow)

    def sales(self):
        return web.query_overview(self.path)["confirmed_sales_yuan"]

    def test_two_clients_cannot_silently_duplicate(self):
        a, b = self.sale(), self.sale()
        gate = threading.Barrier(2)

        def post(d):
            gate.wait(timeout=5)
            try:
                self.confirm(d, allow=True)
                return None
            except ops.ClarificationNeeded:
                return d["draft_id"]

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(post, (a, b)))
        self.assertEqual(results.count(None), 1)
        self.assertEqual(self.sales(), 1600)
        pending = ops.list_pending_drafts(self.path)[0]
        self.assertTrue(pending["has_duplicates"])
        self.assertEqual(pending["version"], 2)
        self.confirm(pending, allow=True)
        self.assertTrue(self.confirm(pending)["idempotent"])
        self.assertEqual(self.sales(), 3200)

    def test_duplicate_in_batch_and_final_shortage(self):
        d = self.sale(LINE, LINE)
        self.assertEqual(d["duplicate_line_nos"], [2])
        with self.assertRaises(ops.ClarificationNeeded):
            self.confirm(d)
        self.assertEqual(self.sales(), 0)
        r = self.confirm(d, allow=True)
        self.assertEqual([x["need_pickup"] for x in r["shortages"]], [400])

    def test_direct_web_entry_stops_for_review(self):
        ops.add_ledger_entry(self.path, **LINE)
        with self.assertRaises(ops.ClarificationNeeded):
            ops.add_ledger_entry(self.path, **LINE)
        self.assertEqual(self.sales(), 1600)
        self.assertTrue(ops.list_pending_drafts(self.path)[0]["has_duplicates"])

    def test_restock_rechecks_actual_balance(self):
        self.confirm(self.sale())
        a, b = [ops.draft_shortage_restock(self.path)["draft"] for _ in range(2)]
        self.confirm(a)
        with self.assertRaisesRegex(ops.StallOpError, "欠库"):
            self.confirm(b, allow=True)
        self.assertEqual(ops.query_stock_summary(self.path)["items"][0]["balance"], 0)

    def test_idempotent_request_and_stale_version(self):
        a = self.sale(request_key="sale-1")
        self.assertEqual(self.sale(request_key="sale-1")["draft_id"], a["draft_id"])
        with self.assertRaises(ops.StallOpError):
            self.sale(dict(LINE, amount=12), request_key="sale-1")
        did = a["draft_id"]
        b = ops.edit_draft_line(self.path, did, line_no=1, amount=1800, expected_version=1)
        with self.assertRaises(ops.StallOpError):
            ops.edit_draft_line(self.path, did, line_no=1, amount=2000, expected_version=1)
        with self.assertRaises(ops.StallOpError):
            self.confirm(a)
        with self.assertRaises(ops.StallOpError):
            ops.confirm_draft(self.path, did)
        self.assertEqual(self.sales(), 0)
        self.confirm(b)
        self.assertEqual(self.sales(), 1800)

    def test_conflicting_amount_and_explicit_price(self):
        a = self.sale(dict(LINE, qty=100, unit_price=10, amount=1200))
        b = ops.edit_draft_line(self.path, a["draft_id"], line_no=1, qty=120)
        self.assertFalse(b["has_hard_problems"])
        self.assertEqual(b["lines"][0]["unit_price_yuan"], 10)
        self.assertEqual(b["total_amount_cents"], 120000)
        c = ops.edit_draft_line(self.path, a["draft_id"], line_no=1, amount=1400)
        self.assertTrue(c["has_hard_problems"])

    def test_display_average_is_never_used_to_price_new_quantity(self):
        a = self.sale(dict(LINE, qty=150, amount=400))
        b = ops.edit_draft_line(self.path, a["draft_id"], line_no=1, qty=300)
        self.assertEqual(b["total_amount_cents"], 80000)
        self.assertEqual(ops.normalize_line(dict(LINE, amount="1.005"), kind="sale")["amount_cents"], 101)

    def test_price_units(self):
        kg = dict(variety="勾七", qty=10, unit="公斤", unit_price=10)
        self.assertEqual(self.sale(dict(kg, price_basis="元/公斤"))["total_amount_yuan"], 100)
        self.assertEqual(self.sale(dict(kg, price_basis="元/斤"))["total_amount_yuan"], 200)
        bags = dict(kg, qty=2, unit="袋", bag_weight_jin=50, amount=20)
        self.assertTrue(self.sale(dict(bags, price_basis="元/斤"))["has_hard_problems"])
        self.assertFalse(self.sale(dict(bags, price_basis="元/袋"))["has_hard_problems"])
        with self.assertRaises(ops.ClarificationNeeded):
            self.sale(dict(bags, amount=None))

    def test_ocr_warning_survives_edit_and_speech_failure(self):
        state = ui.PineaKeeperState(self.path)
        speaker = Mock(side_effect=OSError("offline"))
        scan = ops.scan_document_to_draft

        def fake_scan(*args, **kwargs):
            return scan(*args, **kwargs, extractor=lambda _: {
                "lines": [dict(LINE, qty=150, amount=400)], "ocr_score": 0.2})

        with patch.object(ops, "scan_document_to_draft", fake_scan):
            app.process_receipt(state, self.root, b"image", (1600, 900), self.path, Mock(), speaker)
        self.assertIn("已保存", state.receipt_last_msg)
        speaker.assert_called_once()
        self.assertFalse(list(self.root.glob("*.jpg")))
        d, = ops.list_pending_drafts(self.path)
        b = ops.edit_draft_line(self.path, d["draft_id"], line_no=1, customer="乙")
        self.assertTrue(any("Jev" in w for w in b["warnings"]))

    def test_voice_http_receipt_and_retry(self):
        with app.make_observable_lab_server(self.path, port=0) as srv:
            worker = threading.Thread(target=srv.serve_forever, daemon=True)
            worker.start()

            def post(route, payload):
                with closing(HTTPConnection(*srv.server_address, timeout=5)) as client:
                    client.request("POST", "/tools/" + route, json.dumps(payload).encode(),
                                   {"Content-Type": "application/json"})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.load(response)

            try:
                draft = post("draft_sale_order", {"lines": [
                    dict(LINE, customer=str(i), qty=150, amount=400) for i in range(8)]})
                self.assertTrue(draft["truncated"])
                self.assertFalse(post("confirm_draft", {})["ok"])
                args = {k: draft[k] for k in ("draft_id", "version")}
                with patch.object(feishu_notify, "push_shortage_alert_async") as send:
                    self.assertTrue(post("confirm_draft", args)["ok"])
                    self.assertTrue(post("confirm_draft", args)["idempotent"])
                    send.assert_called_once()
                self.assertEqual(self.sales(), 3200)
            finally:
                srv.shutdown()
                worker.join(2)

    def test_multi_customer_sync(self):
        d = self.sale(dict(LINE, amount=650), dict(LINE, customer="乙", amount=400))
        pending = store_tools.query(self.path, "/tools/pending", {}, [])
        self.assertEqual(pending["pending_count"], 1)
        self.assertEqual(pending["drafts"][0]["version"], d["version"])
        self.confirm(d)
        self.assertEqual(ui.read_dashboard_metrics(self.path)["confirmed_count"], 2)
        self.assertEqual(web.query_overview(self.path)["confirmed_sale_orders"], 2)
        ops.update_ledger_entry(self.path, 1, kind="pickup")
        ops.update_ledger_entry(self.path, 1, customer="丙")
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT amount FROM ledger").fetchall(), [(400,)])
            c.execute("DELETE FROM ledger")
            c.commit()
        self.assertEqual(store_tools.query(self.path, "/tools/ledger", {}, [])["confirmed_sales_yuan"], 400)

    def test_review_unmapped_records_before_changing_history(self):
        self.confirm(self.sale())
        self.assertEqual(store_data.audit(self.path), {"sale_lines": 1, "issues": []})
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("UPDATE ledger SET amount=1")
        self.assertEqual(len(store_data.audit(self.path)["issues"]), 1)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("UPDATE ledger SET amount=1600")
            c.execute("DELETE FROM ledger_meta")
        report = store_data.audit(self.path)
        self.assertEqual(len(report["issues"]), 2)
        app.ensure_persistent_db(self.path)
        with self.assertRaises(ops.StallOpError):
            ops.update_ledger_entry(self.path, 1, customer="乙")
        with self.assertRaises(ops.StallOpError):
            ops.delete_ledger_entry(self.path, 1)
        self.assertEqual(store_data.audit(self.path), report)
        self.assertEqual(self.sales(), 1600)
        self.assertEqual(ops.repair_legacy_ledger_sync(self.path), 1)
        self.assertFalse(store_data.audit(self.path)["issues"])

    def test_ledger_totals_and_complete_export(self):
        self.confirm(self.sale(*[dict(LINE, customer=str(i), qty=1, amount=1) for i in range(5001)]))
        totals = {}
        self.assertEqual(len(web.query_ledger_rows(self.path, totals=totals)), 300)
        self.assertEqual(totals, {"count": 5001, "sales_cents": 500100})
        self.assertEqual(len(web.query_ledger_rows(self.path, offset=4800)), 201)
        self.assertEqual(sum(map(len, web._ledger_batches(self.path, limit=None))), 5001)

    def test_daily_shortage_after_eight_items(self):
        self.confirm(ops.create_draft(self.path, kind="pickup", lines=[
            dict(variety=f"SKU{i:02}", qty=1, unit="斤") for i in range(8)]))
        self.confirm(self.sale(dict(LINE, variety="SKU09")))
        fields = feishu_notify.build_daily_report_fields(self.path)[1]
        self.assertIn("SKU09", fields["2A 欠库提醒"])

    def test_backup_restore_and_demo_reset(self):
        self.confirm(self.sale())
        with self.assertRaises(ops.StallOpError):
            ops.reset_demo_data(self.path)
        demo = app.ensure_persistent_db(store_data.demo_for(self.path))
        ops.add_ledger_entry(demo, **dict(LINE, amount=500))
        with patch.dict(os.environ, {"FEISHU_WEBHOOK": "synthetic"}):
            self.assertFalse(feishu_notify.load_config(demo)["enabled"])
        name = ops.reset_demo_data(demo)["backup"]
        restored = store_data.snapshot(demo.parent / "backups" / name, self.root / "restore.db")
        self.assertEqual(web.query_overview(restored)["confirmed_sales_yuan"], 500)
        self.assertEqual(web.query_overview(demo)["confirmed_sales_yuan"], 0)
        with self.assertRaises(FileExistsError):
            store_data.snapshot(demo, self.path)
        self.assertEqual(self.sales(), 1600)

    def test_simulated_attendance_cannot_block_real_signup(self):
        moment = datetime(2026, 12, 26, 5, 20, tzinfo=ops.SHANGHAI)
        state = ui.PineaKeeperState(self.path, roster=[dict(id="T01", name="甲")], now_fn=lambda: moment)
        state.attendance_person_count = 1
        self.assertTrue(state.execute_attendance_punch(sim_mode="sim_in")["result"]["recorded"])
        self.assertTrue(state.has_staff_punched_today("T01"))
        result = state.execute_attendance_punch(sim_mode="real")["result"]
        self.assertTrue(result["recorded"])
        self.assertEqual(result["clock_time"], "05:20:00")
        self.assertIn("06:30", attendance.window_text())

    def test_attendance_boundaries_and_spoken_windows(self):
        self.assertEqual(attendance.window_text(), "签到为04:45至06:30，签退为17:00至17:30")
        kwargs = dict(present=True, confirmed=True, roster=[dict(id="T01", name="甲")])
        with receipt_flow.use_db(self.path):
            morning = attendance.punch("T01", now=datetime(2026, 12, 26, 6, 15), **kwargs)
            afternoon = attendance.punch("T01", now=datetime(2026, 12, 26, 16, 45), **kwargs)
        self.assertTrue(morning["recorded"])
        self.assertEqual(afternoon["reason"], "outside_window")

    def test_concurrent_database_paths(self):
        other = app.ensure_persistent_db(self.root / "other.db")
        gate = threading.Barrier(2)
        def read(path):
            with receipt_flow.use_db(path):
                gate.wait(timeout=5)
                with closing(db.conn()) as c:
                    actual = c.execute("PRAGMA database_list").fetchone()[2]
                return Path(actual)
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(read, [other, self.path])), [other.resolve(), self.path.resolve()])

    def test_tamper_does_not_suppress_first_intrusion(self):
        at = datetime(2026, 12, 26, 23, 15, tzinfo=ops.SHANGHAI)
        tamper = imu_guard.record_tamper_event(self.path, "test", now=at)
        with receipt_flow.use_db(self.path), patch.object(patrol, "_observe", return_value=(True, "test")):
            result = patrol.check_once(lambda: "frame", now=at)
            self.assertEqual(result["status"], "alert")
            self.assertNotEqual(result["alert_id"], tamper["alert_id"])
            self.assertEqual(patrol.check_once(lambda: "frame", now=at)["status"], "ongoing")

    def test_qr_and_patrol_timeout(self):
        now = [10.]
        auth = web.WebAuthManager(clock=lambda: now[0])
        self.assertTrue(auth.login_with_token(auth.qr_token))
        self.assertIsNone(auth.login_with_token(auth.qr_token))
        auth.rotate()
        now[0] += 180
        self.assertIsNone(auth.login_with_token(auth.qr_token))
        state = ui.PineaKeeperState(self.path, clock=lambda: now[0])
        state.patrol_pin.setup("384957")
        state.page = "patrol"
        state.disarm_patrol_verified(staff_id="T01")
        self.assertEqual(ModernRenderer().render(state).size, (640, 480))
        now[0] += 31
        self.assertTrue(state.expire_pin())
        self.assertFalse(state.pin_stage)
        self.assertEqual(state.page, "patrol")

    def test_upgrade_migrates_legacy_schema_once_and_preserves_custom_catalog(self):
        from scripts import install_pineakeeper as installer
        legacy = self.root / "previous.db"
        with closing(sqlite3.connect(legacy)) as conn:
            conn.executescript(ops._SCHEMA)
        saved = store_data.backup_before_upgrade(legacy)
        self.assertTrue(saved.is_file())
        app.ensure_persistent_db(legacy)
        self.assertIsNone(store_data.backup_before_upgrade(legacy))
        with closing(sqlite3.connect(saved)) as conn:
            self.assertNotIn("request_key", {r[1] for r in conn.execute("pragma table_info(stall_drafts)")})
        apps = self.root / "apps"
        dest = apps / installer.APP_ID
        (dest / "config").mkdir(parents=True)
        (dest / "config/catalog.yaml").write_text("catalog: {base_unit: 斤, local: true}")
        (apps / "app.info").write_text("[basic]\nname=test\n[pineakeeper]\nexec=main.py\n")
        harness = self.root / "harness"
        harness.touch()

        def fake_path(path):
            if path == "/root":
                return self.root
            if str(path).endswith("/o5-harness-rs"):
                return harness
            return Path(path)

        def generate(args, check):
            (Path(args[-1]) / "app.info").write_text("[pineakeeper]\nexec=main.py\n")

        with patch.object(installer, "Path", fake_path), patch.object(installer, "APPS", apps), \
                patch.object(installer.subprocess, "run", generate):
            installer.install(upgrade=True)
        self.assertTrue(ops.load_catalog(dest / "config/catalog.yaml")["local"])
        self.assertTrue((dest / "src/patrol_pin.py").is_file())
        self.assertTrue((dest / "src/store_data.py").is_file())

    def test_stock_preview_error_does_not_reverse_receipt(self):
        draft = self.sale()
        with patch.object(ops, "query_stock_summary", side_effect=sqlite3.OperationalError("busy")):
            self.assertTrue(self.confirm(draft)["ok"])
        self.assertEqual(self.sales(), 1600)
        self.assertTrue(self.confirm(draft)["idempotent"])
