"""J03 最小业务路径集成回归（真实 SQLite + 真实回环 HTTP + 跨进程 CLI + 替身采集/替身模型）。

假模型声明：
- 本测试的采集器（fake_720p_collector）与单据/盘点识别器（recognizer/counter）均为离线替身，
  不触真实相机、不联网、不调用真实 MAP/O5；真实相机与语音实测留待 M02/J04。
- 候选 S 脱离源码回归使用 CANDIDATE_NESTED=1 防止候选包内再递归构建。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from board import lab
from scripts import build_candidate, seed_stall
from scripts.store_tools import seed_demo
from src import capture_worker, db, jobs, lab_tools, reconcile, reservations, stock, store_tools, work_db

ROOT = Path(__file__).resolve().parents[1]
LAB_CONFIG = ROOT / "config" / "o5_lab.json"
SHANGHAI = timezone(timedelta(hours=8))


def _post_json(addr, path: str, payload: dict) -> tuple:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with closing(HTTPConnection(*addr, timeout=5)) as conn:
        conn.request("POST", path, body, {"Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))


class StallFlowIntegrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _run_cli(self, script_rel: str, *args: str, cwd: Path = ROOT, env=None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(cwd / script_rel), *args],
            cwd=cwd, capture_output=True, text=True, env=env, timeout=120,
        )

    def test_end_to_end_stall_flow_and_reopen_session(self):
        # 核心验收（假模型/替身采集，真实 SQLite + 真实回环 HTTP + 跨进程 CLI）：
        # A01/A02 已交付核准 → 新鲜复点 → P03 草稿 → 本机确认 → 可售 0 → 重开会话仍可查；原桌面演示仍是 1/240/2。
        stall_db = self.folder / "stall.db"
        seeded = self._run_cli("scripts/seed_stall.py", "--db", str(stall_db))
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        seed_info = json.loads(seeded.stdout)
        self.assertTrue(seed_info["synthetic"])
        self.assertTrue(seed_info["need_live_recount"])
        self.assertEqual(seed_info["on_hand"], 2)
        self.assertEqual(seed_info["available"], 2)
        self.assertEqual(seed_info["confirmed_sales_yuan"], 320.0)
        self.assertEqual(seed_info["pending_count"], 0)
        db_id = seed_info["db_id"]
        self.assertEqual(lab.read_db_id(stall_db), db_id)

        # 尚未重拍货位前，verify_stall_readiness 必须标出 missing_snapshot（呼应“现场仍须重拍货位”）
        before_recount = lab.verify_stall_readiness(stall_db)
        self.assertFalse(before_recount["ready_to_promise"])
        self.assertIn("missing_snapshot", before_recount["reasons"])

        seen_sizes = []

        def fake_720p_collector(size):
            seen_sizes.append(size)
            return b"\xff\xd8\xff\xe0FAKE-720P-SHELF-2BOX\xff\xd9"

        session1_obs = {}
        auth1 = lab_tools.CaptureAuth()
        auth1.grant(120)

        def session1_wrapper(config_path, mode, log_path, ledger_path, addr):
            # 1) 登记货位复点任务（request_capture shelf）
            st, r_cap = _post_json(addr, "/tools/request_capture", {"kind": "shelf"})
            self.assertEqual(st, 200)
            job_id = r_cap["job_id"]
            session1_obs["job_id"] = job_id

            # 2) 分时执行 C02 1280x720 替身取景 + M01 盘点适配器（替身模型见 2 箱）
            job_res = lab.process_capture_job(
                stall_db, job_id=job_id,
                collector=fake_720p_collector,
                shelf_counter=lambda _img: {"visible": 2, "region_ok": True, "sku_ok": True},
                temp_root=self.folder / "tmp_jobs",
            )
            self.assertEqual(job_res["state"], "succeeded")
            self.assertEqual(seen_sizes, [(1280, 720)])

            # 3) 查询任务结果
            st, r_job = _post_json(addr, "/tools/query_job", {"job_id": job_id})
            self.assertEqual(st, 200)
            self.assertEqual(r_job["state"], "succeeded")
            payload = json.loads(r_job["result"])["candidates"]
            self.assertEqual(payload["reason_code"], reconcile.RC_RESTOCK)
            self.assertEqual(payload["suggest_qty"], 4)
            self.assertTrue(payload["synthetic_model"])

            # 复点完成后，同库进入可承诺就绪态
            ready = lab.verify_stall_readiness(stall_db)
            self.assertTrue(ready["ready_to_promise"], ready)
            self.assertEqual(ready["on_hand"], 2)
            self.assertEqual(ready["available"], 2)

            # 4) 询价 & 起草 P03 留货两箱（草稿不占货，可售仍为 2）
            st, r_st0 = _post_json(addr, "/tools/stock_status", {"sku": "SKU001"})
            self.assertEqual(st, 200)
            self.assertEqual((r_st0["on_hand"], r_st0["reserved"], r_st0["available"]), (2, 0, 2))

            st, r_draft = _post_json(addr, "/tools/draft_reservation", {
                "sku": "SKU001", "qty": 2, "unit": "箱",
                "order_ref": "P03", "channel": "phone", "delivery": "下午发物流",
            })
            self.assertEqual(st, 200)
            self.assertEqual(r_draft["reservation"]["state"], "draft")
            self.assertEqual(r_draft["reservation"]["version"], 1)

            st, r_st1 = _post_json(addr, "/tools/stock_status", {"sku": "SKU001"})
            self.assertEqual(st, 200)
            self.assertEqual((r_st1["on_hand"], r_st1["reserved"], r_st1["available"]), (2, 0, 2))

            # 5) 本机人工复核确认（跨进程调用真实 CLI scripts/review_order.py）
            listed = self._run_cli("scripts/review_order.py", "--db", str(stall_db), "list")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(json.loads(listed.stdout)["count"], 1)

            confirmed = self._run_cli(
                "scripts/review_order.py", "--db", str(stall_db),
                "confirm", "P03", "--version", "1", "--operator", "店员甲",
            )
            self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
            self.assertEqual(json.loads(confirmed.stdout)["state"], "confirmed")

            # 6) 确认后复查：实有 2、已留 2、可售 0、销售恒 320、待核 0
            st, r_st2 = _post_json(addr, "/tools/stock_status", {"sku": "SKU001"})
            self.assertEqual(st, 200)
            self.assertEqual((r_st2["on_hand"], r_st2["reserved"], r_st2["available"]), (2, 2, 0))

            st, r_led = _post_json(addr, "/tools/ledger", {})
            self.assertEqual(st, 200)
            self.assertEqual(r_led["confirmed_sales_yuan"], 320.0)
            self.assertEqual(r_led["confirmed_count"], 2)

            st, r_pen = _post_json(addr, "/tools/pending", {})
            self.assertEqual(st, 200)
            self.assertEqual(r_pen["pending_count"], 0)

            # 7) 同号网单重放 P03 无重复占货；现场 P04 追加 1 箱确认被拒（防超卖）
            st, r_replay = _post_json(addr, "/tools/draft_reservation", {
                "sku": "SKU001", "qty": 2, "unit": "箱",
                "order_ref": "P03", "channel": "online",
            })
            self.assertEqual(st, 200)
            self.assertTrue(r_replay["reservation"]["idempotent"])

            st, r_p04 = _post_json(addr, "/tools/draft_reservation", {
                "sku": "SKU001", "qty": 1, "unit": "箱",
                "order_ref": "P04", "channel": "walkin",
            })
            self.assertEqual(st, 200)
            p04_confirm = self._run_cli(
                "scripts/review_order.py", "--db", str(stall_db),
                "confirm", "P04", "--version", "1", "--operator", "店员甲",
            )
            self.assertNotEqual(p04_confirm.returncode, 0)
            self.assertIn("可售不足", p04_confirm.stderr)

        res1 = lab.launch(
            stall_db, None, "split",
            run_wrapper=session1_wrapper, port=0, auth=auth1,
            isolated_root=self.folder / "iso1", config_path=LAB_CONFIG,
            expected_db_id=db_id,
        )
        self.assertEqual(res1["db"], res1["ledger"])
        self.assertEqual(res1["capture_size"], "1280x720")

        # 8) 重开全新会话 2（绑定同库 + expected_db_id），仍可查到实有 2 / 已留 2 / 可售 0 / 销售 320 / job1 succeeded
        session2_obs = {}

        def session2_wrapper(config_path, mode, log_path, ledger_path, addr):
            _, session2_obs["stock"] = _post_json(addr, "/tools/stock_status", {"sku": "SKU001"})
            _, session2_obs["ledger"] = _post_json(addr, "/tools/ledger", {})
            _, session2_obs["pending"] = _post_json(addr, "/tools/pending", {})
            _, session2_obs["job"] = _post_json(addr, "/tools/query_job", {"job_id": session1_obs["job_id"]})

        lab.launch(
            stall_db, None, "split",
            run_wrapper=session2_wrapper, port=0,
            isolated_root=self.folder / "iso2", config_path=LAB_CONFIG,
            expected_db_id=db_id,
        )
        self.assertEqual(
            (session2_obs["stock"]["on_hand"], session2_obs["stock"]["reserved"], session2_obs["stock"]["available"]),
            (2, 2, 0),
        )
        self.assertEqual(session2_obs["ledger"]["confirmed_sales_yuan"], 320.0)
        self.assertEqual(session2_obs["pending"]["pending_count"], 0)
        self.assertEqual(session2_obs["job"]["state"], "succeeded")

        # 9) 原桌面演示（seed_demo）仍不受影响：1 待核 / 240 元 / 上次可见 2 箱
        demo_db = self.folder / "desktop_demo.db"
        seed_demo(demo_db)
        import yaml
        catalog = yaml.safe_load(store_tools.INVENTORY.read_text(encoding="utf-8"))["inventory"]["skus"]
        d_pending = store_tools.query(demo_db, "/tools/pending", {}, catalog, demo=True)
        d_ledger = store_tools.query(demo_db, "/tools/ledger", {}, catalog, demo=True)
        d_inv = store_tools.query(demo_db, "/tools/inventory", {}, catalog, demo=True)
        self.assertEqual(d_pending["pending_count"], 1)
        self.assertEqual(d_ledger["confirmed_sales_yuan"], 240.0)
        self.assertEqual(d_inv["items"][0]["visible_qty"], 2)

    def test_counterexample_two_unconfirmed_receipts_detected(self):
        # 反例：两笔草稿未核 → 盘点适配器必判“先核单”，不建议补货，且就绪核查拒绝承诺
        unconf_db = self.folder / "unconfirmed.db"
        info = seed_stall.seed_stall_db(unconf_db, confirm_receipts=False)
        self.assertEqual(info["pending_count"], 2)
        self.assertEqual(info["confirmed_sales_yuan"], 0)

        conn = work_db.connect(unconf_db)
        sub = capture_worker.enqueue(conn, "ce:unconf:shelf", "shelf", {}, active=True)
        conn.commit()
        conn.close()

        res = lab.process_capture_job(
            unconf_db, job_id=sub["job_id"],
            collector=lambda _s: b"\xff\xd8FAKE\xff\xd9",
            shelf_counter=lambda _img: {"visible": 2, "region_ok": True, "sku_ok": True},
        )
        self.assertEqual(res["state"], "succeeded")
        cand = json.loads(res["result"])["candidates"]
        self.assertEqual(cand["reason_code"], reconcile.RC_PENDING_RECEIPT)
        self.assertIsNone(cand["suggest_qty"])

        ready = lab.verify_stall_readiness(unconf_db)
        self.assertFalse(ready["ready_to_promise"])
        self.assertIn("pending_receipts", ready["reasons"])
        self.assertEqual(ready["pending_count"], 2)

    def test_counterexample_missing_delivery_events_detected(self):
        # 反例：缺少 A01/A02 交付事件（已核销售 320 元但实有仍 6，画面只见 2）→ 必须发现账实差异 DISCREPANCY
        nodeliv_db = self.folder / "no_delivery.db"
        info = seed_stall.seed_stall_db(nodeliv_db, record_deliveries=False)
        self.assertEqual(info["on_hand"], 6)
        self.assertEqual(info["confirmed_sales_yuan"], 320.0)

        conn = work_db.connect(nodeliv_db)
        sub = capture_worker.enqueue(conn, "ce:nodeliv:shelf", "shelf", {}, active=True)
        conn.commit()
        conn.close()

        res = lab.process_capture_job(
            nodeliv_db, job_id=sub["job_id"],
            collector=lambda _s: b"\xff\xd8FAKE\xff\xd9",
            shelf_counter=lambda _img: {"visible": 2, "region_ok": True, "sku_ok": True},
        )
        self.assertEqual(res["state"], "succeeded")
        cand = json.loads(res["result"])["candidates"]
        self.assertEqual(cand["reason_code"], reconcile.RC_DISCREPANCY)
        self.assertIsNone(cand["suggest_qty"])

        ready = lab.verify_stall_readiness(nodeliv_db)
        self.assertFalse(ready["ready_to_promise"])
        self.assertIn("stock_discrepancy", ready["reasons"])

    def test_counterexample_restart_wrong_db_detected(self):
        # 反例：重启后连接错库（另一个隔离库或未带 db_id 的演示库）→ LaunchError 拒绝
        db_a = self.folder / "db_a.db"
        db_b = self.folder / "db_b.db"
        info_a = seed_stall.seed_stall_db(db_a)
        seed_stall.seed_stall_db(db_b)

        with self.assertRaises(lab.LaunchError) as ctx:
            lab.launch(
                db_b, None, "split",
                run_wrapper=lambda *a: self.fail("连错库不应启动包装器"),
                port=0, isolated_root=self.folder / "iso_wrong",
                config_path=LAB_CONFIG, expected_db_id=info_a["db_id"],
            )
        self.assertIn("重启后连接错库", str(ctx.exception))

        # 缺失账本库也必须拒绝，绝不静默建库或回落默认库
        missing_ledger = self.folder / "missing_ledger.db"
        with self.assertRaises(lab.LaunchError):
            lab.launch(
                db_a, missing_ledger, "split",
                run_wrapper=lambda *a: self.fail("缺账本不应启动"),
                port=0, isolated_root=self.folder / "iso_miss",
                config_path=LAB_CONFIG,
            )
        self.assertFalse(missing_ledger.exists())

    def test_counterexample_worker_threads_no_db_crosstalk(self):
        # 反例：两个工作线程并发执行不同隔离库的单据+盘点任务，绝不串库，且全局 db.DB_PATH 复原
        orig_global_db = db.DB_PATH
        db_a = self.folder / "worker_a.db"
        db_b = self.folder / "worker_b.db"
        seed_stall.seed_stall_db(db_a)
        seed_stall.seed_stall_db(db_b, record_deliveries=False)  # 库 B 实有 6，与库 A 实有 2 区分

        for target, prefix in ((db_a, "A"), (db_b, "B")):
            conn = work_db.connect(target)
            capture_worker.enqueue(conn, f"req:{prefix}:receipt", "receipt", {}, active=True)
            capture_worker.enqueue(conn, f"req:{prefix}:shelf", "shelf", {}, active=False)
            conn.commit()
            conn.close()

        barrier = threading.Barrier(2)
        errors = []

        def run_worker(target: Path, doc_tag: str, vis: int):
            try:
                barrier.wait(timeout=5)
                r1 = lab.process_capture_job(
                    target,
                    collector=lambda _s: b"\xff\xd8REC\xff\xd9",
                    receipt_recognizer=lambda _img: {
                        "doc_no": doc_tag,
                        "ocr_score": 0.91,
                        "rows": [{"item": f"品{doc_tag}", "qty": 1, "unit": "箱", "price": 80, "amount": 80}],
                    },
                )
                r2 = lab.process_capture_job(
                    target,
                    collector=lambda _s: b"\xff\xd8SHF\xff\xd9",
                    shelf_counter=lambda _img: {"visible": vis, "region_ok": True, "sku_ok": True},
                )
                self.assertEqual(r1["state"], "succeeded")
                self.assertEqual(r2["state"], "succeeded")
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_worker, args=(db_a, "DOC-ONLY-A", 2))
        t2 = threading.Thread(target=run_worker, args=(db_b, "DOC-ONLY-B", 6))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(db.DB_PATH, orig_global_db)

        # 核实两库单据号与盘点可见数互不污染
        for target, expected_doc, forbidden_doc, expected_vis in (
            (db_a, "DOC-ONLY-A", "DOC-ONLY-B", 2),
            (db_b, "DOC-ONLY-B", "DOC-ONLY-A", 6),
        ):
            conn = sqlite3.connect(target)
            docs = {r[0] for r in conn.execute("SELECT doc_no FROM ledger_meta").fetchall()}
            snap_vis = conn.execute("SELECT visible FROM stock_snapshots ORDER BY id DESC LIMIT 1").fetchone()[0]
            conn.close()
            self.assertIn(expected_doc, docs)
            self.assertNotIn(forbidden_doc, docs)
            self.assertEqual(snap_vis, expected_vis)

    def test_counterexample_fault_injection_rollback_no_residue(self):
        # 反例：故障注入回滚——建库故障清半成品、盘点提交故障零脏快照、预留确认故障零残留预留
        # 1) seed_stall 写入中途故障 → 抛出异常且目标库文件不存在
        broken_db = self.folder / "broken_seed.db"
        with self.assertRaises(RuntimeError):
            seed_stall.seed_stall_db(
                broken_db,
                fault_hook=lambda stage: (_ for _ in ()).throw(RuntimeError("injected-seed-fault"))
                if stage == "during_stock_moves" else None,
            )
        self.assertFalse(broken_db.exists())

        # 2) process_capture_job 快照提交前注入异常 → 任务 failed，stock_snapshots 零残留
        ok_db = self.folder / "fault_job.db"
        seed_stall.seed_stall_db(ok_db)
        conn = work_db.connect(ok_db)
        sub = capture_worker.enqueue(conn, "ce:fault:shelf", "shelf", {}, active=True)
        conn.commit()
        conn.close()

        res = lab.process_capture_job(
            ok_db, job_id=sub["job_id"],
            collector=lambda _s: b"\xff\xd8FAULT\xff\xd9",
            shelf_counter=lambda _img: {"visible": 2, "region_ok": True, "sku_ok": True},
            fault_hook=lambda stage: (_ for _ in ()).throw(RuntimeError("injected-snap-fault"))
            if stage == "before_snapshot_commit" else None,
        )
        self.assertEqual(res["state"], "failed")
        self.assertEqual(json.loads(res["result"])["error"], "RuntimeError")
        c = sqlite3.connect(ok_db)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM stock_snapshots").fetchone()[0], 0)
        c.close()

        # 3) reservations 事务中途故障 → 回滚无残留预留
        rconn = sqlite3.connect(ok_db, timeout=10, isolation_level=None)
        rconn.row_factory = sqlite3.Row
        reservations.draft_reservation(rconn, "P-FAULT", "SKU001", 2, "箱", operator="voice-draft")
        with patch.object(reservations, "sellable", side_effect=RuntimeError("injected-resv-fault")):
            with self.assertRaises(RuntimeError):
                reservations.confirm_reservation(
                    rconn, "P-FAULT", version=1, idempotency_key="pf:v1", operator="店员甲"
                )
        row = rconn.execute("SELECT state FROM reservations WHERE order_ref='P-FAULT'").fetchone()
        self.assertEqual(row["state"], "draft")
        self.assertEqual(reservations.sellable(rconn, "SKU001"), 2)
        rconn.close()

    def test_counterexample_seed_refuses_existing_db_and_default_db(self):
        # 反例：不能在已有库重置演示数据；默认 data/store.db 路径亦拒绝
        existing = self.folder / "already_here.db"
        seed_stall.seed_stall_db(existing)
        before_sha = hashlib.sha256(existing.read_bytes()).hexdigest()

        again = self._run_cli("scripts/seed_stall.py", "--db", str(existing))
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("已存在", again.stderr)
        self.assertEqual(hashlib.sha256(existing.read_bytes()).hexdigest(), before_sha)

        with self.assertRaises(seed_stall.SeedError):
            seed_stall.seed_stall_db(ROOT / "data" / "store.db")

    @unittest.skipIf(os.environ.get("CANDIDATE_NESTED") == "1",
                     "已在候选副本内运行，外层已覆盖候选 S 解包回归，防止嵌套递归")
    def test_candidate_s_detached_from_source_runs_successfully(self):
        # 验收：生成候选 S（两次构建逐字节一致），在脱离源码的独立目录运行 seed_stall / check_stock / review_order / unittest 全过
        s_a, s_b = self.folder / "S-a", self.folder / "S-b"
        build_candidate.build(s_a, candidate="S")
        build_candidate.build(s_b, candidate="S")
        self.assertEqual((s_a / "SHA256SUMS").read_bytes(), (s_b / "SHA256SUMS").read_bytes())
        self.assertEqual((s_a / "MANIFEST.json").read_bytes(), (s_b / "MANIFEST.json").read_bytes())

        manifest = json.loads((s_a / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["candidate"], "S")
        for required in (
            "board/lab.py", "config/stall_demo.yaml", "config/o5_lab.json",
            "src/receipt_flow.py", "src/reconcile.py", "src/stock.py", "src/reservations.py",
            "scripts/seed_stall.py", "scripts/check_stock.py", "scripts/review_order.py",
        ):
            self.assertIn(required, manifest["runtime"])
        self.assertIn("tests/test_stall_flow.py", manifest["test"])

        # 脱离主仓源码：清空 PYTHONPATH，cwd 指向独立解包目录 s_a
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        clean_env["CANDIDATE_NESTED"] = "1"
        detached_db = self.folder / "detached_stall.db"

        p_seed = self._run_cli("scripts/seed_stall.py", "--db", str(detached_db), cwd=s_a, env=clean_env)
        self.assertEqual(p_seed.returncode, 0, p_seed.stderr)
        self.assertEqual(json.loads(p_seed.stdout)["on_hand"], 2)

        p_stock = self._run_cli("scripts/check_stock.py", "--db", str(detached_db), "status", cwd=s_a, env=clean_env)
        self.assertEqual(p_stock.returncode, 0, p_stock.stderr)
        self.assertEqual(json.loads(p_stock.stdout)["on_hand"], 2)

        p_ord = self._run_cli("scripts/review_order.py", "--db", str(detached_db), "list", cwd=s_a, env=clean_env)
        self.assertEqual(p_ord.returncode, 0, p_ord.stderr)
        self.assertEqual(json.loads(p_ord.stdout)["count"], 0)

        p_help = self._run_cli("board/lab.py", "--help", cwd=s_a, env=clean_env)
        self.assertEqual(p_help.returncode, 0, p_help.stderr)

        p_tests = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
            cwd=s_a, capture_output=True, text=True, env=clean_env, timeout=600,
        )
        self.assertEqual(p_tests.returncode, 0, p_tests.stderr[-2000:])
        self.assertIn("OK", p_tests.stderr)


if __name__ == "__main__":
    unittest.main()
