"""松果掌柜（PineaKeeper）设备受控网页工作台与纯 Python QR 码引擎回归测试。"""
from __future__ import annotations

import http.cookiejar
import json
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui, pineakeeper_web
from src import chestnut_ops


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PineaKeeperWebTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = pineakeeper.ensure_persistent_db(self.root / "stall.db")
        self.cat_path = self.root / "catalog.yaml"
        shutil.copy2(chestnut_ops.CATALOG_PATH, self.cat_path)

    def tearDown(self):
        self.td.cleanup()

    def test_pure_python_qr_matrix_dimensions_and_finder(self):
        for sample in (
            "http://192.0.2.101:8088",
            "http://192.0.2.101:8088/?token=" + "x" * 16,
            "http://192.168.100.200:8088/?token=" + "a" * 32,
        ):
            mat = pineakeeper_web.encode_qr_matrix(sample)
            n = len(mat)
            self.assertIn(n, (25, 29, 33, 37, 41))
            self.assertTrue(all(len(row) == n for row in mat))
            # 左上角 7x7 定位块外框为黑
            for i in range(7):
                self.assertTrue(mat[0][i])
                self.assertTrue(mat[6][i])
                self.assertTrue(mat[i][0])
                self.assertTrue(mat[i][6])

    def test_auth_manager_pin_lockout_qr_token_and_rotate(self):
        now = [100.0]
        auth = pineakeeper_web.WebAuthManager(clock=lambda: now[0])
        pin1, tok1 = auth.pin, auth.qr_token
        self.assertEqual(len(pin1), 6)
        self.assertTrue(pin1.isdigit())

        # 连续 5 次输错触发 60 秒锁定
        for _ in range(4):
            ok, msg = auth.login_with_pin("000000" if pin1 != "000000" else "999999")
            self.assertFalse(ok)
        ok5, msg5 = auth.login_with_pin("000000" if pin1 != "000000" else "999999")
        self.assertFalse(ok5)
        self.assertIn("锁定", msg5)

        # 锁定期间即使输入正确口令也被拦截
        ok_locked, _ = auth.login_with_pin(pin1)
        self.assertFalse(ok_locked)

        # 61 秒后解锁并成功登录
        now[0] += 61.0
        ok_good, sid = auth.login_with_pin(pin1)
        self.assertTrue(ok_good)
        self.assertTrue(auth.is_valid_session(sid))

        # 扫码令牌登录有效
        sid2 = auth.login_with_token(tok1)
        self.assertIsNotNone(sid2)
        self.assertEqual(auth.active_sessions(), 2)

        # 换新口令立即注销全部旧会话
        pin2, tok2 = auth.rotate()
        self.assertFalse(auth.is_valid_session(sid))
        self.assertFalse(auth.is_valid_session(sid2))
        self.assertEqual(auth.active_sessions(), 0)
        self.assertNotEqual(tok1, tok2)
        self.assertEqual(len(pin2), 6)

    def test_auth_manager_pin_one_time_and_three_minute_expiry(self):
        now = [500.0]
        auth = pineakeeper_web.WebAuthManager(clock=lambda: now[0])
        pin1 = auth.pin

        # 初始状态为 active，剩余 180 秒
        st0 = auth.pin_status()
        self.assertEqual(st0["pin_state"], "active")
        self.assertEqual(st0["pin_remaining_sec"], 180)

        # 第一次使用成功登录 → 口令立即标记已使用失效
        ok1, sid1 = auth.login_with_pin(pin1)
        self.assertTrue(ok1)
        self.assertTrue(auth.is_valid_session(sid1))
        st_used = auth.pin_status()
        self.assertEqual(st_used["pin_state"], "used")
        self.assertTrue(st_used["pin_used"])
        self.assertEqual(st_used["pin_remaining_sec"], 0)

        # 第二次再用同一个口令必须被拒绝，要求刷新换新口令
        ok2, err2 = auth.login_with_pin(pin1)
        self.assertFalse(ok2)
        self.assertIn("已使用", err2)

        # 刷新换新口令后恢复 active，且超过 3 分钟（180s）未使用自动过期失效
        pin2, _ = auth.rotate()
        self.assertEqual(auth.pin_status()["pin_state"], "active")
        now[0] += 181.0
        st_exp = auth.pin_status()
        self.assertEqual(st_exp["pin_state"], "expired")
        self.assertEqual(st_exp["pin_remaining_sec"], 0)
        ok_exp, err_exp = auth.login_with_pin(pin2)
        self.assertFalse(ok_exp)
        self.assertIn("3 分钟", err_exp)

        # 再次换新口令后，在有效期内可正常单次登录
        pin3, _ = auth.rotate()
        now[0] += 60.0
        self.assertEqual(auth.pin_status()["pin_remaining_sec"], 120)
        ok3, sid3 = auth.login_with_pin(pin3)
        self.assertTrue(ok3)
        self.assertTrue(auth.is_valid_session(sid3))
        ok3_again, _ = auth.login_with_pin(pin3)
        self.assertFalse(ok3_again)

    def test_auth_manager_session_30min_idle_timeout_and_reauth_requires_new_pin(self):
        now = [1000.0]
        auth = pineakeeper_web.WebAuthManager(clock=lambda: now[0])
        self.assertEqual(auth.session_idle_timeout, 1800.0)
        pin1 = auth.pin

        ok, sid = auth.login_with_pin(pin1)
        self.assertTrue(ok)
        self.assertEqual(auth.active_sessions(), 1)

        # 20 分钟内操作一次，滑动续期 30 分钟
        now[0] += 1200.0
        self.assertTrue(auth.is_valid_session(sid, touch=True))
        self.assertEqual(auth.active_sessions(), 1)

        # 再次闲置 25 分钟（1500s < 1800s），非触碰探活不会续期
        now[0] += 1500.0
        self.assertTrue(auth.is_valid_session(sid, touch=False))

        # 再过 6 分钟（累计闲置 31 分钟 >= 1800s），会话自动过期，在线人数归零
        now[0] += 360.0
        self.assertEqual(auth.active_sessions(), 0)
        self.assertFalse(auth.is_valid_session(sid))

        # 旧口令已使用失效，必须刷新换新口令重新登录认证
        ok_old, msg_old = auth.login_with_pin(pin1)
        self.assertFalse(ok_old)
        self.assertIn("已使用", msg_old)

        pin2, _ = auth.rotate()
        ok_new, sid_new = auth.login_with_pin(pin2)
        self.assertTrue(ok_new)
        self.assertTrue(auth.is_valid_session(sid_new))
        self.assertEqual(auth.active_sessions(), 1)

    def test_home_and_web_buttons_reflect_online_user_count(self):
        state = pineakeeper_ui.PineaKeeperState(self.db_path)
        renderer = pineakeeper_render.ModernRenderer()

        # 关闭状态显示 网页:关
        state.page = "home"
        btn_off = next(b for b in state.current_buttons() if b.id == "go_web")
        self.assertEqual(btn_off.label, "网页:关")

        # 开启且 0 人在线 -> 网页:0人；2 人在线 -> 网页:2人
        state.web_status = {
            "running": True, "host_ip": "192.0.2.101", "port": 8088,
            "url": "http://192.0.2.101:8088", "qr_url": "http://192.0.2.101:8088/?token=abcd",
            "pin": "123456", "active_sessions": 0, "pin_state": "active", "pin_remaining_sec": 120,
        }
        btn_0 = next(b for b in state.current_buttons() if b.id == "go_web")
        self.assertEqual(btn_0.label, "网页:0人")
        self.assertEqual(renderer.render(state).size, (640, 480))

        state.web_status = {**state.web_status, "active_sessions": 2}
        btn_2 = next(b for b in state.current_buttons() if b.id == "go_web")
        self.assertEqual(btn_2.label, "网页:2人")
        self.assertEqual(renderer.render(state).size, (640, 480))

        # 网页控制子页的关闭按钮与刷新按钮也同步显示在线人数
        state.page = "web"
        btog = next(b for b in state.current_buttons() if b.id == "web_toggle")
        bref = next(b for b in state.current_buttons() if b.id == "web_refresh")
        self.assertIn("2 人", btog.sublabel)
        self.assertIn("2 人", bref.sublabel)
        self.assertEqual(renderer.render(state).size, (640, 480))

    def test_web_console_e2e_qr_login_crud_export_catalog_and_reset(self):
        from src import store_data
        self.db_path = pineakeeper.ensure_persistent_db(store_data.demo_for(self.db_path))
        changes: list[str] = []
        buf = pineakeeper.ScreenMirrorBuffer()
        st_ui = pineakeeper_ui.PineaKeeperState(self.db_path)
        buf.update(pineakeeper_render.ModernRenderer().render(st_ui))

        ctrl = pineakeeper_web.WebConsoleController(
            self.db_path,
            port=0,
            mirror_buf=buf,
            catalog_path=self.cat_path,
            get_voice_state=lambda: "online",
            on_data_change=changes.append,
        )
        # 默认关闭
        self.assertFalse(ctrl.is_running())

        info = ctrl.start()
        self.assertTrue(info["running"])
        port = info["port"]
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. 未登录访问受保护 API 返回 401
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                urllib.request.urlopen(f"{base}/api/overview", timeout=3)
            self.assertEqual(ctx401.exception.code, 401)

            # 2. 手机扫码免输口令自动登录（GET /?token=... -> 302 + Set-Cookie）
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect())
            token = info["qr_url"].split("token=", 1)[1]
            try:
                opener.open(f"{base}/?token={token}", timeout=3)
                self.fail("expected 302 redirect")
            except urllib.error.HTTPError as redir:
                self.assertEqual(redir.code, 302)
                self.assertEqual(redir.headers.get("Location"), "/")
            self.assertTrue(any(c.name == "pk_session" for c in jar))

            # 3. 已登录访问主页与总览
            authed = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            with authed.open(f"{base}/", timeout=3) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("松果掌柜 · Web 工作台", html)

            def post_json(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with authed.open(req, timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 4. 登记 1B 库房取货并直接确认（8 袋 × 100 斤迁西大标）
            p_res = post_json("/api/drafts", {
                "kind": "pickup",
                "lines": [{"variety": "迁西板栗", "grade": "大标", "qty": 8, "unit": "袋", "bag_weight_jin": 100}],
                "auto_confirm": True,
            })
            self.assertTrue(p_res["ok"])

            # 5. 先建一笔销售草稿 → 编辑改错 → 确认入账
            d_res = post_json("/api/drafts", {
                "kind": "sale",
                "customer": "老王",
                "lines": [{"variety": "迁西板栗", "grade": "大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 850}],
                "auto_confirm": False,
            })
            did = d_res["draft"]["draft_id"]
            u_res = post_json(f"/api/drafts/{did}/update", {
                "version": d_res["draft"]["version"],
                "customer": "老王",
                "lines": [{"variety": "迁西板栗", "grade": "大标", "qty": 6, "unit": "袋", "bag_weight_jin": 50, "amount": 900}],
            })
            self.assertAlmostEqual(u_res["draft"]["total_amount_yuan"], 900.0)
            c_res = post_json(f"/api/drafts/{did}/confirm", {"version": u_res["draft"]["version"]})
            self.assertTrue(c_res["ok"])

            # 6. 校验总览、流水与 CSV 导出（UTF-8 BOM）
            with authed.open(f"{base}/api/overview", timeout=3) as r:
                ov = json.loads(r.read().decode("utf-8"))
            self.assertAlmostEqual(ov["confirmed_sales_yuan"], 900.0)
            self.assertAlmostEqual(ov["stock_items"][0]["balance"], 500.0)

            with authed.open(f"{base}/api/export.csv", timeout=3) as r:
                csv_bytes = r.read()
            self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
            csv_txt = csv_bytes.decode("utf-8-sig")
            self.assertIn("迁西板栗", csv_txt)
            self.assertIn("900.00", csv_txt)

            # 7. 品种词典新增品种并保存
            with authed.open(f"{base}/api/catalog", timeout=3) as r:
                cat = json.loads(r.read().decode("utf-8"))["catalog"]
            cat["varieties"].append({"id": "YL", "name": "油栗", "aliases": ["油板栗"], "default_bag_color": "黑袋", "notes": "测试新品"})
            s_cat = post_json("/api/catalog", {"catalog": cat})
            self.assertEqual(len(s_cat["catalog"]["varieties"]), 8)
            self.assertIn("catalog_updated", changes)

            # 8. 只读日志与实时镜像帧
            with authed.open(f"{base}/api/logs", timeout=3) as r:
                logs = json.loads(r.read().decode("utf-8"))
            self.assertIn("attendance", logs)
            self.assertIn("patrol_checks", logs)
            with authed.open(f"{base}/mirror/frame.jpg", timeout=3) as r:
                self.assertTrue(r.read().startswith(b"\xff\xd8"))

            # 9. 清空演示数据防误删校验
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                post_json("/api/demo/reset", {"confirm_text": "随便写"})
            self.assertEqual(ctx_bad.exception.code, 400)
            rst = post_json("/api/demo/reset", {"confirm_text": "清空演示数据"})
            self.assertTrue(rst["ok"])
            with authed.open(f"{base}/api/overview", timeout=3) as r:
                ov2 = json.loads(r.read().decode("utf-8"))
            self.assertAlmostEqual(ov2["confirmed_sales_yuan"], 0.0)
            self.assertEqual(ov2["stock_items"], [])

            # 10. 设备端换新口令后，旧会话立刻失效（401）
            ctrl.rotate_credentials()
            with self.assertRaises(urllib.error.HTTPError) as ctx_kicked:
                authed.open(f"{base}/api/overview", timeout=3)
            self.assertEqual(ctx_kicked.exception.code, 401)
        finally:
            ctrl.stop()
            self.assertFalse(ctrl.is_running())

    def test_device_ui_web_page_and_qr_render(self):
        state = pineakeeper_ui.PineaKeeperState(self.db_path)
        ctrl = pineakeeper_web.WebConsoleController(self.db_path, port=0, catalog_path=self.cat_path)
        state.callbacks["web_toggle"] = ctrl.toggle
        state.callbacks["web_rotate"] = ctrl.rotate_credentials
        state.callbacks["web_status"] = ctrl.status
        renderer = pineakeeper_render.ModernRenderer()

        try:
            # 主页点顶栏【网页端】进入控制页
            btn_web = next(b for b in state.current_buttons() if b.id == "go_web")
            r = state.tap(btn_web.rect.x + 10, btn_web.rect.y + 10)
            self.assertEqual(r["page"], "web")
            im_off = renderer.render(state)
            self.assertEqual(im_off.size, (640, 480))

            # 点【开启网页服务】→ 渲染含 QR 码与 6 位口令的页面（覆盖 active / used / expired 三种状态）
            btn_tog = next(b for b in state.current_buttons() if b.id == "web_toggle")
            r2 = state.tap(btn_tog.rect.x + 10, btn_tog.rect.y + 10)
            self.assertTrue(r2["running"])
            self.assertEqual(len(state.web_status["pin"]), 6)
            self.assertEqual(state.web_status["pin_state"], "active")
            im_on = renderer.render(state)
            self.assertEqual(im_on.size, (640, 480))

            state.web_status = {**state.web_status, "pin_state": "used", "pin_used": True, "pin_remaining_sec": 0}
            self.assertEqual(renderer.render(state).size, (640, 480))
            state.web_status = {**state.web_status, "pin_state": "expired", "pin_used": False, "pin_remaining_sec": 0}
            self.assertEqual(renderer.render(state).size, (640, 480))
        finally:
            ctrl.stop()

    def test_web_attendance_staff_name_and_ledger_crud_fast_filters(self):
        """验证 Web 考勤明细展示员工姓名、流水账本增删改查、日期/品种/规格快筛及主页/Web 销售口径一致。"""
        import sqlite3
        import urllib.parse
        from datetime import date, timedelta
        from src import staff_store

        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()

        # 将 S001 改名为示例店员，并写入一条考勤记录与一条打卡尝试记录
        staff_store.update_staff(self.db_path, "S001", name="示例店员")
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS attendance_attempts(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT, clock_time TEXT, staff_id TEXT,
                    direction TEXT, status TEXT, reason TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO attendance(date, staff_id, staff_name, direction, clock_time, status, confidence) "
                "VALUES (?, 'S001', '', 'in', ? || ' 05:10:00', 'normal', 0.92)",
                (today, today),
            )
            conn.execute(
                "INSERT INTO attendance_attempts(date, clock_time, staff_id, direction, status, reason) "
                "VALUES (?, ? || ' 09:00:00', 'S001', 'in', 'blocked', 'outside_window')",
                (today, today),
            )
            conn.commit()

        changes: list[str] = []
        ctrl = pineakeeper_web.WebConsoleController(
            self.db_path,
            port=0,
            catalog_path=self.cat_path,
            on_data_change=changes.append,
        )
        info = ctrl.start()
        base = f"http://127.0.0.1:{info['port']}"
        try:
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

            def get_json(path: str) -> dict:
                with authed.open(f"{base}{path}", timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 1. 页面包含姓名列与流水筛选/新增控件
            with authed.open(f"{base}/", timeout=3) as r:
                html = r.read().decode("utf-8")
            self.assertIn("<th>姓名</th>", html)
            self.assertIn("ledger-variety", html)
            self.assertIn("ledger-grade", html)
            self.assertIn("ledger-edit-dlg", html)
            self.assertIn("ledger-del-dlg", html)

            # 2. 考勤明细与打卡尝试均带员工姓名 示例店员
            logs = get_json(f"/api/logs?date={today}")
            self.assertEqual(logs["attendance"][0]["staff_id"], "S001")
            self.assertEqual(logs["attendance"][0]["staff_name"], "示例店员")
            self.assertEqual(logs["attendance_attempts"][0]["staff_name"], "示例店员")

            # 3. 流水账本新增：今天取货 500 斤 + 今天两笔销售 + 昨天一笔销售
            r_pick = post_json("/api/ledger", {
                "biz_date": today, "kind": "pickup", "variety": "迁西板栗", "grade": "大标",
                "qty": 5, "unit": "袋", "bag_weight_jin": 100, "amount": 0,
            })
            self.assertTrue(r_pick["ok"])
            r_s1 = post_json("/api/ledger", {
                "biz_date": today, "kind": "sale", "variety": "迁西板栗", "grade": "大标",
                "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 600, "customer": "老王",
            })
            self.assertTrue(r_s1["ok"])
            r_s2 = post_json("/api/ledger", {
                "biz_date": today, "kind": "sale", "variety": "勾七板栗", "grade": "",
                "qty": 100, "unit": "斤", "amount": 800, "customer": "李三哥",
            })
            self.assertTrue(r_s2["ok"])
            r_yest = post_json("/api/ledger", {
                "biz_date": yesterday, "kind": "sale", "variety": "迁西板栗", "grade": "小标",
                "qty": 50, "unit": "斤", "amount": 350, "customer": "张姐",
            })
            self.assertTrue(r_yest["ok"])
            self.assertIn("ledger_updated", changes)

            # 4. 快速筛选：日期范围 / 品种 / 规格（含未分标 __NONE__）/ 导出 CSV
            res_today = get_json(f"/api/ledger?date_from={today}&date_to={today}")
            self.assertEqual(len(res_today["rows"]), 3)
            self.assertIn("迁西板栗", res_today["varieties"])
            self.assertIn("勾七板栗", res_today["varieties"])

            q_var = urllib.parse.urlencode({"variety": "迁西板栗", "grade": "大标", "kind": "sale"})
            res_vg = get_json(f"/api/ledger?{q_var}")
            self.assertEqual(len(res_vg["rows"]), 1)
            self.assertEqual(res_vg["rows"][0]["customer"], "老王")

            q_none = urllib.parse.urlencode({"date_from": today, "date_to": today, "grade": "__NONE__"})
            res_none = get_json(f"/api/ledger?{q_none}")
            self.assertEqual(len(res_none["rows"]), 1)
            self.assertEqual(res_none["rows"][0]["variety_name"], "勾七板栗")

            q_yest = urllib.parse.urlencode({"date_from": yesterday, "date_to": yesterday})
            res_yest = get_json(f"/api/ledger?{q_yest}")
            self.assertEqual(len(res_yest["rows"]), 1)
            self.assertAlmostEqual(res_yest["rows"][0]["amount_yuan"], 350.0)

            with authed.open(f"{base}/api/export.csv?{q_var}", timeout=3) as r:
                csv_txt = r.read().decode("utf-8-sig")
            self.assertIn("老王", csv_txt)
            self.assertNotIn("李三哥", csv_txt)

            # 5. 编辑流水（将 r_s1 从 2袋50斤 600元 改为 3袋50斤 900元），验证库存与主页/Web 销售额同步
            mid1 = r_s1["entry"]["move_id"]
            r_upd = post_json(f"/api/ledger/{mid1}/update", {
                "biz_date": today, "kind": "sale", "variety": "迁西板栗", "grade": "大标",
                "qty": 3, "unit": "袋", "bag_weight_jin": 50, "amount": 900, "customer": "老王改",
            })
            self.assertTrue(r_upd["ok"])
            self.assertAlmostEqual(r_upd["entry"]["amount_yuan"], 900.0)
            self.assertAlmostEqual(abs(r_upd["entry"]["delta_base_qty"]), 150.0)

            ov_after_upd = get_json("/api/overview")
            home_after_upd = pineakeeper_ui.read_dashboard_metrics(self.db_path, today)
            self.assertAlmostEqual(ov_after_upd["confirmed_sales_yuan"], 1700.0)
            self.assertAlmostEqual(home_after_upd["confirmed_sales_yuan"], 1700.0)
            qx = next(it for it in ov_after_upd["stock_items"] if it["variety_name"] == "迁西板栗" and it["grade"] == "大标")
            self.assertAlmostEqual(qx["balance"], 350.0)  # 500 - 150

            # 6. 删除流水 r_s2（800元），验证主页/Web 同步降为 900元 且勾七欠库消失（仅剩昨日小标 -50斤），再删昨日后欠库归零
            mid2 = r_s2["entry"]["move_id"]
            r_del = post_json(f"/api/ledger/{mid2}/delete", {})
            self.assertTrue(r_del["ok"])
            ov_after_del = get_json("/api/overview")
            home_after_del = pineakeeper_ui.read_dashboard_metrics(self.db_path, today)
            self.assertAlmostEqual(ov_after_del["confirmed_sales_yuan"], 900.0)
            self.assertAlmostEqual(home_after_del["confirmed_sales_yuan"], 900.0)
            self.assertFalse(any(it["variety_name"] == "勾七板栗" for it in ov_after_del["stock_items"]))
            self.assertEqual(ov_after_del["shortage_count"], 1)

            mid_y = r_yest["entry"]["move_id"]
            self.assertTrue(post_json(f"/api/ledger/{mid_y}/delete", {})["ok"])
            self.assertEqual(get_json("/api/overview")["shortage_count"], 0)
        finally:
            ctrl.stop()

    def test_web_region_draft_ledger_filter_search_edit_and_csv(self):
        """验证 Web 端草稿/流水的地区展示、按地区筛选、按地区搜索、修改地区及 CSV 导出。"""
        import urllib.parse
        from datetime import date

        today = date.today().isoformat()
        ctrl = pineakeeper_web.WebConsoleController(
            self.db_path, port=0, catalog_path=self.cat_path,
        )
        info = ctrl.start()
        base = f"http://127.0.0.1:{info['port']}"
        try:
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

            def get_json(path: str) -> dict:
                with authed.open(f"{base}{path}", timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            with authed.open(f"{base}/", timeout=3) as r:
                html = r.read().decode("utf-8")
            self.assertIn("ledger-region", html)
            self.assertIn("<th>地区</th>", html)
            self.assertIn("lg-region", html)

            # 1. 待核草稿带地区创建 -> 修改地区 -> 确认入账
            dr = post_json("/api/drafts", {
                "kind": "sale", "region": "内江", "customer": "老王",
                "lines": [{"variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800}],
                "auto_confirm": False,
            })
            did = dr["draft"]["draft_id"]
            self.assertEqual(dr["draft"]["region"], "内江")
            upd_dr = post_json(f"/api/drafts/{did}/update", {
                "version": dr["draft"]["version"],
                "region": "绵阳", "customer": "老王",
                "lines": [{"variety": "勾七板栗", "qty": 100, "unit": "斤", "amount": 800}],
            })
            self.assertEqual(upd_dr["draft"]["region"], "绵阳")
            self.assertTrue(post_json(f"/api/drafts/{did}/confirm", {"version": upd_dr["draft"]["version"]})["ok"])

            # 2. 直接新增两条流水：唐山老王 + 未填地区张姐
            r_ts = post_json("/api/ledger", {
                "biz_date": today, "kind": "sale", "region": "唐山", "customer": "老王",
                "variety": "迁西板栗", "grade": "大标", "qty": 50, "unit": "斤", "amount": 450,
            })
            self.assertTrue(r_ts["ok"])
            r_empty = post_json("/api/ledger", {
                "biz_date": today, "kind": "sale", "region": "", "customer": "张姐",
                "variety": "冰板栗", "qty": 30, "unit": "斤", "amount": 360,
            })
            self.assertTrue(r_empty["ok"])

            # 3. 地区下拉列表、精准按地区筛选、未填地区筛选、搜索地区、CSV 导出
            res_all = get_json(f"/api/ledger?date_from={today}&date_to={today}")
            self.assertEqual(set(res_all["regions"]), {"绵阳", "唐山"})

            res_ts = get_json("/api/ledger?" + urllib.parse.urlencode({"region": "唐山"}))
            self.assertEqual(len(res_ts["rows"]), 1)
            self.assertEqual(res_ts["rows"][0]["region"], "唐山")
            self.assertEqual(res_ts["rows"][0]["customer"], "老王")

            res_none = get_json("/api/ledger?" + urllib.parse.urlencode({"date_from": today, "date_to": today, "region": "__NONE__"}))
            self.assertEqual(len(res_none["rows"]), 1)
            self.assertEqual(res_none["rows"][0]["customer"], "张姐")

            res_q = get_json("/api/ledger?" + urllib.parse.urlencode({"q": "绵阳"}))
            self.assertEqual(len(res_q["rows"]), 1)
            self.assertEqual(res_q["rows"][0]["region"], "绵阳")

            with authed.open(f"{base}/api/export.csv?" + urllib.parse.urlencode({"region": "唐山"}), timeout=3) as r:
                csv_txt = r.read().decode("utf-8-sig")
            self.assertIn("地区", csv_txt)
            self.assertIn("唐山", csv_txt)
            self.assertNotIn("绵阳", csv_txt)

            # 4. 编辑流水的地区（唐山 -> 承德）
            mid_ts = r_ts["entry"]["move_id"]
            r_u = post_json(f"/api/ledger/{mid_ts}/update", {"region": "承德"})
            self.assertTrue(r_u["ok"])
            self.assertEqual(r_u["entry"]["region"], "承德")
            res_cd = get_json("/api/ledger?" + urllib.parse.urlencode({"region": "承德"}))
            self.assertEqual(len(res_cd["rows"]), 1)
            self.assertEqual(res_cd["rows"][0]["move_id"], mid_ts)

            # 5. 待核草稿自动标出今日重复项并支持 Web 一键删重复条 API
            dup_dr = post_json("/api/drafts", {
                "kind": "sale",
                "lines": [
                    {"region": "承德", "customer": "老王", "variety": "迁西板栗", "grade": "大标", "qty": 50, "unit": "斤", "amount": 450},
                    {"region": "保定", "customer": "小赵", "variety": "勾七板栗", "qty": 40, "unit": "斤", "amount": 320},
                ],
                "auto_confirm": False,
            })
            self.assertTrue(dup_dr["draft"]["has_duplicates"])
            self.assertEqual(dup_dr["draft"]["duplicate_line_nos"], [1])
            ddid = dup_dr["draft"]["draft_id"]
            dedup_res = post_json(f"/api/drafts/{ddid}/remove-duplicates", {"version": dup_dr["draft"]["version"]})
            self.assertTrue(dedup_res["ok"])
            self.assertEqual(dedup_res["removed_dup_count"], 1)
            self.assertFalse(dedup_res["draft"]["has_duplicates"])
            self.assertEqual(len(dedup_res["draft"]["lines"]), 1)
            self.assertEqual(dedup_res["draft"]["lines"][0]["region"], "保定")
        finally:
            ctrl.stop()


if __name__ == "__main__":
    unittest.main()
