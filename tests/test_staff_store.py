"""员工花名册持久化增删改查、Web 工作台 CRUD 与 O5 语音增改/禁删边界回归测试。"""
from __future__ import annotations

import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from board import pineakeeper, pineakeeper_ui, pineakeeper_web
from src import staff_store


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class StaffStoreAndVoiceWebTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = pineakeeper.ensure_persistent_db(self.root / "stall.db")

    def tearDown(self):
        self.td.cleanup()

    def test_staff_store_crud_seed_once_and_no_resurrection_after_delete(self):
        # 1. 首次建库自动导入 store.yaml 中的示例员工 S001
        rows0 = staff_store.list_staff(self.db_path)
        self.assertEqual(len(rows0), 1)
        self.assertEqual(rows0[0]["id"], "S001")

        # 2. 新增员工（自动分配 S002，再新增自定义工号 S008）
        s2 = staff_store.add_staff(self.db_path, name="张三", role="店长", phone="13800001111", note="早班")
        self.assertEqual(s2["id"], "S002")
        self.assertEqual(s2["role"], "店长")
        s8 = staff_store.add_staff(self.db_path, name="李四", staff_id="s008", role="库管")
        self.assertEqual(s8["id"], "S008")

        # 重名与重工号拦截
        with self.assertRaises(ValueError):
            staff_store.add_staff(self.db_path, name="张三")
        with self.assertRaises(ValueError):
            staff_store.add_staff(self.db_path, name="王五", staff_id="S002")

        # 3. 模糊查询
        q_res = staff_store.list_staff(self.db_path, q="库管")
        self.assertEqual([r["id"] for r in q_res], ["S008"])

        # 4. 按现用姓名修改 + 按工号修改
        u1 = staff_store.update_staff(self.db_path, "员工一", name="赵六", role="财务")
        self.assertEqual(u1["id"], "S001")
        self.assertEqual(u1["name"], "赵六")
        self.assertEqual(u1["role"], "财务")

        u2 = staff_store.update_staff(self.db_path, "S002", phone="13900002222", note="全天")
        self.assertEqual(u2["name"], "张三")
        self.assertEqual(u2["phone"], "13900002222")

        # 5. 删除 S001 后再次 ensure_persistent_db 绝不会复活默认示例员工
        deleted = staff_store.delete_staff(self.db_path, "S001")
        self.assertEqual(deleted["id"], "S001")
        pineakeeper.ensure_persistent_db(self.db_path)
        ids_after = [r["id"] for r in staff_store.list_staff(self.db_path)]
        self.assertEqual(ids_after, ["S002", "S008"])

    def test_web_console_staff_full_crud_and_device_roster_sync(self):
        events: list[str] = []
        ui_state = pineakeeper_ui.PineaKeeperState(self.db_path)
        self.assertEqual([p["id"] for p in ui_state.roster], ["S001"])

        def on_change(reason: str) -> None:
            events.append(reason)
            if reason == "staff_updated" or reason.startswith("staff_deleted:"):
                ui_state.reload_roster()

        ctrl = pineakeeper_web.WebConsoleController(
            self.db_path,
            port=0,
            get_device_status=lambda: {"enrolled_staff_ids": ["S002"]},
            on_data_change=on_change,
        )
        info = ctrl.start()
        base = f"http://127.0.0.1:{info['port']}"
        try:
            # 扫码登录 Web 工作台
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect())
            token = info["qr_url"].split("token=", 1)[1]
            try:
                opener.open(f"{base}/?token={token}", timeout=3)
            except urllib.error.HTTPError as redir:
                self.assertEqual(redir.code, 302)
            authed = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

            def post_json(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with authed.open(req, timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 页面包含员工管理页签与仅限网页端删除说明
            with authed.open(f"{base}/", timeout=3) as r:
                html = r.read().decode("utf-8")
            self.assertIn('data-view="staff"', html)
            self.assertIn("删除员工仅支持在网页工作台操作", html)

            # 1. 新增员工
            add_res = post_json("/api/staff", {"name": "陈大明", "role": "店长", "phone": "13700001234"})
            self.assertTrue(add_res["ok"])
            sid = add_res["staff"]["id"]
            self.assertEqual(sid, "S002")
            self.assertIn("S002", [p["id"] for p in ui_state.roster])

            # 2. 查询员工列表含人脸状态与筛选
            with authed.open(f"{base}/api/staff", timeout=3) as r:
                lst = json.loads(r.read().decode("utf-8"))
            self.assertEqual(lst["enrolled_face_ids"], ["S002"])
            self.assertEqual(len(lst["staff"]), 2)

            with authed.open(f"{base}/api/staff?q=%E9%99%88%E5%A4%A7%E6%98%8E", timeout=3) as r:
                lst_q = json.loads(r.read().decode("utf-8"))
            self.assertEqual([s["id"] for s in lst_q["staff"]], ["S002"])

            # 3. 修改员工
            upd_res = post_json(f"/api/staff/{sid}/update", {"name": "陈小明", "note": "负责早市"})
            self.assertTrue(upd_res["ok"])
            self.assertEqual(upd_res["staff"]["name"], "陈小明")
            self.assertEqual(ui_state.staff_name_by_id("S002"), "陈小明")

            # 4. Web 端删除员工
            del_res = post_json(f"/api/staff/{sid}/delete", {"confirm": True})
            self.assertTrue(del_res["ok"])
            self.assertIn("staff_deleted:S002", events)
            self.assertEqual([p["id"] for p in ui_state.roster], ["S001"])
        finally:
            ctrl.stop()

    def test_o5_voice_allows_add_update_query_and_strictly_blocks_delete(self):
        # 1. O5 工具清单含查询/新增/修改，绝对不含任何删除员工工具
        fake_vendor = self.root / "vendor_staff"
        fake_vendor.mkdir()
        (fake_vendor / "config.example.json").write_text(
            json.dumps({
                "foreground": {"mode": "video"},
                "foregroundMemory": {},
                "background": {},
                "video": {},
                "audio": {},
                "tools": {"custom": {"http": []}},
            }),
            encoding="utf-8",
        )
        cfg = pineakeeper.build_headless_o5_config(port=8001, vendor_dir=fake_vendor)
        tool_names = {t["name"] for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("list_staff_members", tool_names)
        self.assertIn("add_staff_member", tool_names)
        self.assertIn("update_staff_member", tool_names)
        self.assertFalse(any("delete" in n and "staff" in n for n in tool_names))
        self.assertFalse(any("delete" in r and "staff" in r for r in pineakeeper.CHESTNUT_ROUTES))
        self.assertIn("严禁语音删除员工", cfg["foreground"]["taskPrompt"])
        self.assertIn("网页工作台", cfg["foreground"]["taskPrompt"])

        # 2. 通过本地回环 HTTP 实测 O5 语音工具新增、修改、查询，且删除路径返回 404
        srv = pineakeeper.make_observable_lab_server(self.db_path, port=0)
        srv.auth.grant(60)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def call_tool(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            r_add = call_tool("/tools/add_staff_member", {"name": "刘备", "role": "店长", "phone": "13611112222"})
            self.assertTrue(r_add["ok"])
            self.assertEqual(r_add["staff"]["id"], "S002")
            self.assertIn("刘备", r_add["answer"])

            r_upd = call_tool("/tools/update_staff_member", {"target": "刘备", "role": "老板", "note": "负责采购"})
            self.assertTrue(r_upd["ok"])
            self.assertEqual(r_upd["staff"]["role"], "老板")

            r_lst = call_tool("/tools/list_staff_members", {})
            self.assertTrue(r_lst["ok"])
            self.assertEqual(r_lst["count"], 2)
            self.assertIn("刘备", r_lst["answer"])

            # 任何尝试通过 O5 语音回环调用删除接口均返回 404
            with self.assertRaises(urllib.error.HTTPError) as ctx404:
                call_tool("/tools/delete_staff_member", {"staff_id": "S002"})
            self.assertEqual(ctx404.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
