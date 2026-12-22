"""T03 拍摄任务工回归：相机先释放再识别、任务文件隔离、失败可查询、队列限长与主动优先。

只用 work_db 临时库、假采集器与假识别器，不触真实相机、不出网。
"""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src import capture_worker, camera, jobs, work_db


class WorkerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "work.db"
        work_db.init(self.path)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self.conn = work_db.connect(self.path)
        jobs.ensure_schema(self.conn)
        capture_worker.ensure_schema(self.conn)
        self.addCleanup(self.conn.close)
        self.temp_root = self.folder / "shots"

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _collect(self, image=b"\xff\xd8jpeg", error=None):
        """假采集器：记录调用与相机释放时点，可注入异常（禁用相机/他人持有/超时）。"""
        state = {"calls": 0, "released": False, "size": None, "error": error}

        def collector(size):
            state["calls"] += 1
            state["size"] = size
            if state["error"] is not None:
                raise state["error"]
            state["released"] = True  # 模拟 camera_session 退出：相机已释放
            return image

        return collector, state

    def _recognize(self, delay=0.0, result=None, error=None, seen=None):
        """假识别器（假模型）：可延迟、可失败、可记录看到的帧。"""
        def recognize(image):
            if seen is not None:
                seen.append(bytes(image))
            if delay:
                time.sleep(delay)
            if error is not None:
                raise error
            return result if result is not None else {"rows": [{"item": "板栗", "qty": 2}]}
        return recognize

    def result_of(self, job_id):
        return jobs.get(self.conn, job_id)["result"]

    def test_slow_recognition_releases_camera_and_queries_complete(self):
        # 验收：测试慢识别期间相机已释放且短查询可以完成（识别在相机会话之外运行）
        job = capture_worker.enqueue(self.conn, "REQ-SLOW", "receipt", {"sku": "SKU001"})
        collector, cstate = self._collect()
        timing = {}
        results = []

        def slow_recognize(image):
            timing["released_during_recognize"] = cstate["released"]  # 识别开始时相机已释放
            time.sleep(0.25)
            return {"rows": [{"item": "板栗"}]}

        def run_worker():
            conn = work_db.connect(self.path)  # worker 线程自建连接（check_same_thread，贴近真实）
            try:
                results.append(capture_worker.run_one(
                    conn, job["job_id"], job["version"], collector, slow_recognize,
                    temp_root=self.temp_root))
            finally:
                conn.close()

        worker = threading.Thread(target=run_worker)
        worker.start()
        time.sleep(0.1)  # 此刻 worker 正在慢识别
        query_conn = work_db.connect(self.path)  # 另一连接的短查询
        started = time.monotonic()
        row = jobs.get(query_conn, job["job_id"])
        elapsed = time.monotonic() - started
        query_conn.close()
        worker.join(timeout=5)
        self.assertTrue(timing["released_during_recognize"])
        self.assertEqual(results[0]["state"], "succeeded")
        self.assertEqual(row["state"], "running")  # 识别期间任务在 running，可查询
        self.assertLess(elapsed, 0.1)  # 短查询未被慢识别阻塞
        self.assertEqual(cstate["size"], capture_worker.SIZES[0])

    def test_two_tasks_no_file_cross_contamination(self):
        # 验收：两任务无交叉文件——临时图按任务隔离，退出即清理
        first = capture_worker.enqueue(self.conn, "REQ-A", "receipt", {"doc": "A"})
        second = capture_worker.enqueue(self.conn, "REQ-B", "shelf", {"sku": "B"})
        listings = {}

        def make_recognizer(tag, job_id):
            def recognize(image):
                listings[tag] = sorted(p.name for p in self.temp_root.iterdir())
                return {"ok": True}
            return recognize

        capture_worker.run_one(self.conn, first["job_id"], first["version"],
                               self._collect(b"\xff\xd8AAA")[0],
                               make_recognizer("A", first["job_id"]), temp_root=self.temp_root)
        capture_worker.run_one(self.conn, second["job_id"], second["version"],
                               self._collect(b"\xff\xd8BBB")[0],
                               make_recognizer("B", second["job_id"]), temp_root=self.temp_root)
        self.assertEqual(listings["A"], [f"job-{first['job_id']}"])  # A 运行时只有 A 的隔离目录
        self.assertEqual(listings["B"], [f"job-{second['job_id']}"])  # B 运行时 A 已清理
        self.assertEqual(list(self.temp_root.iterdir()), [])  # 两任务临时图退出全部清理

    def test_recognition_failure_and_capture_timeout_leave_queryable_state(self):
        # 验收：识别失败、拍摄超时都留下可查状态，且临时图退出清理
        job = capture_worker.enqueue(self.conn, "REQ-FAIL", "receipt", {})
        collector, _ = self._collect()
        result = capture_worker.run_one(self.conn, job["job_id"], job["version"], collector,
                                        self._recognize(error=ValueError("识别爆炸")),
                                        temp_root=self.temp_root)
        self.assertEqual(result["state"], "failed")
        self.assertIn("ValueError", self.result_of(job["job_id"]))
        self.assertEqual(list(self.temp_root.iterdir()), [])  # 失败路径也清理临时图（job 目录已删）
        # 拍摄超时：采集器抛 TimeoutError → 同样可查 failed
        job2 = capture_worker.enqueue(self.conn, "REQ-TIMEOUT", "receipt", {})
        collector2, state2 = self._collect()
        state2["error"] = TimeoutError("拍摄超时")
        result2 = capture_worker.run_one(self.conn, job2["job_id"], job2["version"],
                                         collector2, self._recognize())
        self.assertEqual(result2["state"], "failed")
        self.assertIn("TimeoutError", self.result_of(job2["job_id"]))

    def test_disabled_camera_and_other_holder_no_false_success(self):
        # 反例：禁用相机、已有其他持有者——均不产生假成功，识别器不被调用
        job = capture_worker.enqueue(self.conn, "REQ-DISABLED", "receipt", {})
        collector, state = self._collect()
        state["error"] = RuntimeError("相机已禁用")
        result = capture_worker.run_one(self.conn, job["job_id"], job["version"],
                                        collector, self._recognize())
        self.assertEqual(result["state"], "failed")
        self.assertIn("RuntimeError", self.result_of(job["job_id"]))

        job2 = capture_worker.enqueue(self.conn, "REQ-BUSY", "receipt", {})
        collector2, state2 = self._collect()
        state2["error"] = camera.CameraBusy("设备被进程 4242 占用")
        calls = []

        def spy(image):
            calls.append(image)
            return {"ok": True}

        result2 = capture_worker.run_one(self.conn, job2["job_id"], job2["version"],
                                         collector2, spy)
        self.assertEqual(result2["state"], "failed")
        self.assertIn("CameraBusy", self.result_of(job2["job_id"]))
        self.assertEqual(calls, [])  # 相机不可用 → 识别从未调用，无假成功

    def test_queue_full_rejects_without_submitting(self):
        # 反例：队列满——同类最多一项等待（契约「同类最多一项等待，队满明确拒绝」），
        # 超出拒绝、不产生假成功、零新增落表；不同类不受同类限长影响
        capture_worker.enqueue(self.conn, "REQ-Q0", "receipt", {"n": 0})
        with self.assertRaises(capture_worker.WorkerError):
            capture_worker.enqueue(self.conn, "REQ-Q1", "receipt", {"n": 1})
        capture_worker.enqueue(self.conn, "REQ-SHELF", "shelf", {})  # 另一类不受影响
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE request_id='REQ-Q1'").fetchone()[0], 0)
        # 同号重放不受限长影响（返回原任务，不重复入队）
        replay = capture_worker.enqueue(self.conn, "REQ-Q0", "receipt", {"n": 0})
        self.assertTrue(replay["replayed"])

    def test_no_permission_no_capture(self):
        # 反例：无许可——拒绝拍摄，相机零触碰，不产生假成功
        job = capture_worker.enqueue(self.conn, "REQ-NOAUTH", "receipt", {})
        collector, state = self._collect()
        result = capture_worker.run_one(self.conn, job["job_id"], job["version"],
                                        collector, self._recognize(), authorized=False)
        self.assertEqual(result["state"], "failed")
        self.assertIn("not_authorized", self.result_of(job["job_id"]))
        self.assertEqual(state["calls"], 0)

    def test_empty_image_and_unauthorized_size_no_false_success(self):
        # 反例：空图；验收：按授权尺寸取帧——非白名单尺寸拒绝，相机零触碰
        job = capture_worker.enqueue(self.conn, "REQ-EMPTY", "receipt", {})
        result = capture_worker.run_one(self.conn, job["job_id"], job["version"],
                                        self._collect(image=None)[0], self._recognize())
        self.assertEqual(result["state"], "failed")
        self.assertIn("empty_image", self.result_of(job["job_id"]))

        job2 = capture_worker.enqueue(self.conn, "REQ-SIZE", "receipt", {})
        collector2, state2 = self._collect()
        result2 = capture_worker.run_one(self.conn, job2["job_id"], job2["version"],
                                         collector2, self._recognize(), size=(640, 480))
        self.assertEqual(result2["state"], "failed")
        self.assertIn("unauthorized_size", self.result_of(job2["job_id"]))
        self.assertEqual(state2["calls"], 0)

    def test_active_request_claimed_first_then_fifo(self):
        # 执行：优先主动请求，同级按入队顺序；队列空返回 None
        # 契约「同类最多一项等待」：每类至多一项等待、异类可共存。
        # 关键：主动任务后入队（seq 更大）——纯 FIFO 下它会后排，只有「主动优先」才让它先被认领，
        # 故移除 ORDER BY active DESC 会被本测试捕获（二轮复核变异修复：此前主动任务先入队致断言空转）。
        bg = capture_worker.enqueue(self.conn, "REQ-BG", "shelf", {})                 # 非主动 seq1
        ac = capture_worker.enqueue(self.conn, "REQ-AC", "receipt", {}, active=True)  # 主动 seq2（后入队）
        images = iter([b"\xff\xd81", b"\xff\xd82", b"\xff\xd83", b"\xff\xd84"])

        def collector(size):
            return next(images)

        order = []

        def rec(image):
            order.append(image)
            return {"ok": True}

        capture_worker.claim_next(self.conn, collector, rec)
        # 主动优先：seq2 的主动 receipt 抢在 seq1 非主动 shelf 之前——纯 FIFO 会先认领 shelf
        self.assertEqual(jobs.get(self.conn, ac["job_id"])["state"], "succeeded")
        self.assertEqual(jobs.get(self.conn, bg["job_id"])["state"], "queued")  # 非主动未被提前认领
        capture_worker.claim_next(self.conn, collector, rec)
        self.assertEqual(jobs.get(self.conn, bg["job_id"])["state"], "succeeded")
        # 同级（均非主动）按入队顺序：receipt(seq3) 先于 shelf(seq4)
        bg1 = capture_worker.enqueue(self.conn, "REQ-BG1", "receipt", {})
        bg2 = capture_worker.enqueue(self.conn, "REQ-BG2", "shelf", {})
        capture_worker.claim_next(self.conn, collector, rec)
        self.assertEqual(jobs.get(self.conn, bg1["job_id"])["state"], "succeeded")
        capture_worker.claim_next(self.conn, collector, rec)
        self.assertEqual(jobs.get(self.conn, bg2["job_id"])["state"], "succeeded")
        self.assertEqual(order, [b"\xff\xd81", b"\xff\xd82", b"\xff\xd83", b"\xff\xd84"])
        self.assertIsNone(capture_worker.claim_next(self.conn, collector, rec))

    def test_restart_lost_task_not_reshoot_but_queued_continues(self):
        # 验收：进程重启不偷偷重新拍摄——认领后「死亡」的任务保持 running 待核，
        # 从未执行的 queued 任务仍可被正常认领
        job = capture_worker.enqueue(self.conn, "REQ-RUN", "receipt", {})
        queued = capture_worker.enqueue(self.conn, "REQ-Q2", "shelf", {})  # 异类：同类最多一项等待
        jobs.claim(self.conn, job["job_id"], job["version"])  # 认领后「进程死亡」，未写终态
        self.conn.close()
        self.conn = work_db.connect(self.path)
        self.addCleanup(self.conn.close)
        collector, state = self._collect()
        result = capture_worker.claim_next(self.conn, collector, self._recognize())
        self.assertEqual(result["job_id"], queued["job_id"])  # 只取 queued，不碰失联任务
        self.assertEqual(jobs.get(self.conn, job["job_id"])["state"], "running")
        summary = jobs.recover(self.conn)
        self.assertEqual(summary["recovered"], [job["job_id"]])  # 失联 → needs_review
        self.assertEqual(jobs.get(self.conn, job["job_id"])["state"], "needs_review")
        self.assertEqual(state["calls"], 1)  # 只为 queued 任务拍摄一次，未重拍失联任务

    def test_wrong_version_claim_rejected(self):
        # 反例：错版本——认领拒绝，任务状态原样
        job = capture_worker.enqueue(self.conn, "REQ-VER", "receipt", {})
        with self.assertRaises(jobs.JobError):
            capture_worker.run_one(self.conn, job["job_id"], 99,
                                   self._collect()[0], self._recognize())
        self.assertEqual(jobs.get(self.conn, job["job_id"])["state"], "queued")

    def test_event_order_claim_capture_close_invoke_result(self):
        # 证据：按时间排序的认领、拍摄、关闭、调用、结果事件
        events = []
        job = capture_worker.enqueue(self.conn, "REQ-EVT", "receipt", {})
        original_claim, original_finish = jobs.claim, jobs.finish

        def logged_claim(conn, job_id, version):
            events.append("claim")
            return original_claim(conn, job_id, version)

        def logged_finish(conn, job_id, version, state, result=None):
            events.append("result")
            return original_finish(conn, job_id, version, state, result)

        self._start(patch.object(jobs, "claim", logged_claim))
        self._start(patch.object(jobs, "finish", logged_finish))

        def collector(size):
            events.append("capture")
            events.append("close")  # 采集器返回前相机已释放（camera_session 退出）
            return b"\xff\xd8evt"

        def recognize(image):
            events.append("invoke")
            return {"ok": True}

        result = capture_worker.run_one(self.conn, job["job_id"], job["version"],
                                        collector, recognize)
        self.assertEqual(events, ["claim", "capture", "close", "invoke", "result"])
        self.assertEqual(result["state"], "succeeded")
        self.assertIn("candidates", self.result_of(job["job_id"]))


if __name__ == "__main__":
    unittest.main()
