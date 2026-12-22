"""T02 拍摄任务持久编号回归：同号重放、认领互斥、版本原子、失联恢复、有限结果。

只用 work_db 临时库与多线程连接，禁联网；不触真实相机与任务执行。
"""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from src import jobs, work_db


class JobsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "work.db"
        work_db.init(self.path)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self.conn = work_db.connect(self.path)
        jobs.ensure_schema(self.conn)
        self.addCleanup(self.conn.close)

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def reopen(self):
        """模拟进程重启：关旧连接、开新连接读同库。"""
        self.conn.close()
        self.conn = work_db.connect(self.path)
        self.addCleanup(self.conn.close)

    def count(self, table="jobs"):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def row(self, job_id):
        return dict(self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())

    def test_submit_replay_and_conflict(self):
        # 验收：同请求并发/重复提交返回同一 ID；异内容报冲突
        payload = {"sku": "SKU001", "qty": 2}
        first = jobs.submit(self.conn, "REQ-1", "receipt", payload)
        self.assertEqual((first["state"], first["version"], first["replayed"]), ("queued", 1, False))
        again = jobs.submit(self.conn, "REQ-1", "receipt", dict(payload))
        self.assertEqual((again["job_id"], again["replayed"]), (first["job_id"], True))
        # 键序不同内容相同 → 规范化摘要命中同一任务
        same = jobs.submit(self.conn, "REQ-1", "receipt", {"qty": 2, "sku": "SKU001"})
        self.assertEqual(same["job_id"], first["job_id"])
        # 同号异内容 → 冲突，原任务不动
        with self.assertRaises(jobs.JobError):
            jobs.submit(self.conn, "REQ-1", "receipt", {"sku": "SKU001", "qty": 3})
        self.assertEqual(self.count(), 1)

    def test_submit_validation(self):
        # 反例：伪造类型、非法请求号、非 dict payload 一律拒绝
        for bad_id in ("", "   ", "x" * 65, None, 123):
            with self.assertRaises(jobs.JobError):
                jobs.submit(self.conn, bad_id, "receipt", {})
        for bad_kind in ("smoke_fire", "RECEIPT", "", None):
            with self.assertRaises(jobs.JobError):
                jobs.submit(self.conn, "REQ-K", bad_kind, {})
        with self.assertRaises(jobs.JobError):
            jobs.submit(self.conn, "REQ-P", "receipt", "not-a-dict")
        self.assertEqual(self.count(), 0)

    def test_claim_once_and_version_atomicity(self):
        # 验收：两个执行者只认领一次；错版本拒绝
        job = jobs.submit(self.conn, "REQ-C", "shelf", {"area": "entrance"})
        jid = job["job_id"]
        claimed = jobs.claim(self.conn, jid, 1)
        self.assertEqual((claimed["state"], claimed["version"]), ("running", 2))
        with self.assertRaises(jobs.JobError):  # 第二个执行者：已 running
            jobs.claim(self.conn, jid, 1)
        with self.assertRaises(jobs.JobError):  # 版本过期
            jobs.claim(self.conn, jid, 2)
        self.assertEqual(self.row(jid)["version"], 2)

    def test_finish_once_and_late_callback_rejected(self):
        # 反例：错版本、已结束重复回写、迟到旧回调不覆盖较新结果
        job = jobs.submit(self.conn, "REQ-F", "receipt", {"sku": "SKU001"})
        jid = job["job_id"]
        jobs.claim(self.conn, jid, 1)
        done = jobs.finish(self.conn, jid, 2, "succeeded", {"frames": 1, "bytes": 2048})
        self.assertEqual((done["state"], done["version"]), ("succeeded", 3))
        self.assertIn("frames", done["result"])
        with self.assertRaises(jobs.JobError):  # 终态后重复回写
            jobs.finish(self.conn, jid, 3, "failed", {"reason": "late"})
        with self.assertRaises(jobs.JobError):  # 迟到旧回调：版本过期
            jobs.finish(self.conn, jid, 2, "failed", {"reason": "stale"})
        with self.assertRaises(jobs.JobError):  # 非终态拒绝
            jobs.finish(self.conn, jid, 3, "queued")
        self.assertEqual(self.row(jid)["state"], "succeeded")

    def test_recover_running_to_needs_review_no_reshoot(self):
        # 验收：失联任务恢复为待核且不自动重拍；queued 从未执行保持可认领
        running = jobs.submit(self.conn, "REQ-R", "receipt", {})
        queued = jobs.submit(self.conn, "REQ-Q", "shelf", {})
        jobs.claim(self.conn, running["job_id"], 1)
        self.reopen()  # 模拟进程死亡与重启
        summary = jobs.recover(self.conn)
        self.assertEqual(summary["recovered"], [running["job_id"]])
        self.assertEqual(summary["kept_queued"], 1)
        row = self.row(running["job_id"])
        self.assertEqual(row["state"], "needs_review")
        self.assertIn("executor_lost", row["result"])
        with self.assertRaises(jobs.JobError):  # needs_review 不可认领 → 不自动重拍
            jobs.claim(self.conn, running["job_id"], row["version"])
        claimed = jobs.claim(self.conn, queued["job_id"], 1)
        self.assertEqual(claimed["state"], "running")

    def test_restart_persistence_and_retry_by_request_id(self):
        # 验收：完成后进程重启仍可查；重试用已知请求号查原结果，不新建任务
        job = jobs.submit(self.conn, "REQ-P2", "receipt", {"sku": "SKU001"})
        jobs.claim(self.conn, job["job_id"], 1)
        jobs.finish(self.conn, job["job_id"], 2, "succeeded", {"frames": 1})
        self.reopen()  # 关连接重开（等价重启）
        row = jobs.get(self.conn, job["job_id"])
        self.assertEqual((row["state"], row["version"]), ("succeeded", 3))
        self.assertIn("frames", row["result"])
        replay = jobs.submit(self.conn, "REQ-P2", "receipt", {"sku": "SKU001"})
        self.assertEqual((replay["job_id"], replay["replayed"]), (job["job_id"], True))
        self.assertEqual(self.count(), 1)

    def test_payload_never_stored_and_result_bounded(self):
        # 反例：任务表不含客户音频或 Base64——payload 只存摘要；超大结果截断
        marker = "BASE64AUDIO" + "A" * 5000
        job = jobs.submit(self.conn, "REQ-S", "receipt", {"audio": marker, "sku": "SKU001"})
        row = dict(self.conn.execute("SELECT * FROM jobs WHERE job_id=?",
                                     (job["job_id"],)).fetchone())
        for value in row.values():
            self.assertNotIn(marker[:128], str(value))
        jobs.claim(self.conn, job["job_id"], 1)
        jobs.finish(self.conn, job["job_id"], 2, "succeeded", {"frames": 1, "note": "x" * 900})
        result = jobs.get(self.conn, job["job_id"])["result"]
        self.assertLessEqual(len(result), jobs.RESULT_LIMIT)  # 超大结果截断为有限摘要
        self.assertIn("frames", result)

    def test_concurrent_submit_same_request_same_id(self):
        # 验收：同请求并发提交返回同一 ID（四线程独立连接）
        results, errors = [], []

        def worker():
            conn = work_db.connect(self.path)
            try:
                results.append(jobs.submit(conn, "REQ-X", "receipt", {"sku": "SKU001"}))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len({r["job_id"] for r in results}), 1)
        self.assertEqual(self.count(), 1)

    def test_cancel_queued_task(self):
        # 排队可显式取消为 cancelled；cancelled 为终态：不可认领、不可重复取消、不在恢复范围
        job = jobs.submit(self.conn, "REQ-XL", "shelf", {})
        cancelled = jobs.cancel(self.conn, job["job_id"], 1)
        self.assertEqual((cancelled["state"], cancelled["version"]), ("cancelled", 2))
        with self.assertRaises(jobs.JobError):
            jobs.claim(self.conn, job["job_id"], 2)
        with self.assertRaises(jobs.JobError):
            jobs.cancel(self.conn, job["job_id"], 2)
        self.assertEqual(jobs.recover(self.conn)["recovered"], [])


if __name__ == "__main__":
    unittest.main()
