"""T01 持久任务库回归：显式创建、幂等迁移、一致性备份、缺库不建。

只用临时目录，禁联网；旧库经 db.conn() + ledger 模块合成（一笔已确认、一笔待核）。
"""
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from src import db, work_db
from src.modules import ledger


class WorkDbTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def legacy_db(self, name="legacy.db"):
        """旧路径库：db.conn() schema + 一笔已确认 240、一笔待核 80 的销售单。"""
        path = self.folder / name
        with patch.object(db, "DB_PATH", path):
            first = ledger.stage_page(
                [{"item": "示例商品A", "qty": 3, "unit": "箱", "price": 80, "amount": 240}],
                doc_no="A01", date="2026-12-22")
            ledger.confirm_entry(first["ids"][0])
            ledger.stage_page(
                [{"item": "示例商品A", "qty": 1, "unit": "箱", "price": 80, "amount": 80}],
                doc_no="A02", date="2026-12-22")
        return path

    def rows(self, path):
        with closing(work_db.connect(path, readonly=True)) as c:
            return [tuple(r) for r in c.execute(
                "SELECT l.id, m.direction, CAST(ROUND(l.amount*100) AS INTEGER), l.needs_review "
                "FROM ledger l JOIN ledger_meta m ON m.ledger_id=l.id ORDER BY l.id")]

    def version(self, path):
        with closing(work_db.connect(path, readonly=True)) as c:
            return c.execute("SELECT value FROM work_meta WHERE key='schema_version'").fetchone()[0]

    def test_init_explicit_and_refusals(self):
        path = self.folder / "work.db"
        work_db.init(path)
        self.assertTrue(path.is_file())
        self.assertEqual(self.version(path), "1")
        with self.assertRaises(work_db.WorkDBError):  # 已存在：拒绝覆盖
            work_db.init(path)
        with self.assertRaises(work_db.WorkDBError):  # 错误目录：拒绝创建
            work_db.init(self.folder / "missing" / "work.db")
        self.assertFalse((self.folder / "missing").exists())

    def test_migration_twice_preserves_legacy_rows(self):
        # 验收：旧版库带一笔已确认、一笔待核，连续迁移两次，原 ID、方向、金额和状态不变
        path = self.legacy_db()
        before = self.rows(path)
        self.assertEqual(len(before), 2)
        self.assertEqual(before[0][3], 0)  # A01 已确认
        self.assertEqual(before[1][3], 1)  # A02 待核
        first = work_db.migrate(path)
        second = work_db.migrate(path)
        self.assertEqual((first["from"], first["applied"]), (0, 2))
        self.assertEqual((second["from"], second["applied"]), (1, 0))  # 幂等：第二次空转
        self.assertEqual(self.rows(path), before)
        # 关连接重开能读取（work_db 连接独立于旧全局路径）
        self.assertEqual(self.version(path), "1")
        with closing(work_db.connect(path, readonly=True)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 2)
        # 旧表仍属旧路径 schema，work_db 只新增 work_meta
        with closing(work_db.connect(path, readonly=True)) as c:
            names = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"attendance", "ledger", "ledger_meta", "alerts", "work_meta"} <= names)

    def test_missing_db_readonly_never_created(self):
        # 验收：缺库只读不创建——两种模式都失败且文件不出现
        missing = self.folder / "absent.db"
        for readonly in (True, False):
            with self.assertRaises((FileNotFoundError, work_db.WorkDBError)):
                work_db.connect(missing, readonly=readonly)
            self.assertFalse(missing.exists())
        with self.assertRaises(FileNotFoundError):
            work_db.migrate(missing)
        with self.assertRaises(FileNotFoundError):
            work_db.backup(missing, self.folder / "b.db")

    def test_parallel_dbs_never_cross_write(self):
        # 验收：两个并行临时库不能串写；线程独立连接，旧全局路径不变
        a, b = self.folder / "a.db", self.folder / "b.db"
        work_db.init(a)
        work_db.init(b)
        for path, tag in ((a, "A"), (b, "B")):
            with closing(work_db.connect(path)) as c, c:
                c.execute("CREATE TABLE marker(tag TEXT)")
                c.execute("INSERT INTO marker VALUES(?)", (tag,))
        with closing(work_db.connect(a, readonly=True)) as c:
            self.assertEqual([r[0] for r in c.execute("SELECT tag FROM marker")], ["A"])
        with closing(work_db.connect(b, readonly=True)) as c:
            self.assertEqual([r[0] for r in c.execute("SELECT tag FROM marker")], ["B"])
        sentinel = db.DB_PATH
        errors = []

        def worker(path):
            try:
                with closing(work_db.connect(path)) as c, c:
                    c.execute("INSERT INTO marker VALUES('thread')")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(p,)) for p in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertIs(db.DB_PATH, sentinel)  # 旧全局路径零改动
        for path, own in ((a, "A"), (b, "B")):
            with closing(work_db.connect(path, readonly=True)) as c:
                self.assertEqual(sorted(r[0] for r in c.execute("SELECT tag FROM marker")),
                                 sorted([own, "thread"]))

    def test_corrupt_file_refused_untouched(self):
        # 反例：损坏文件拒绝覆盖或重置，原字节不动
        path = self.folder / "broken.db"
        path.write_bytes(b"this is not a sqlite database" * 8)
        before = path.read_bytes()
        with self.assertRaises(work_db.WorkDBError):
            work_db.migrate(path)
        with self.assertRaises(work_db.WorkDBError):
            work_db.connect(path)
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_higher_version_refused(self):
        # 反例：未知更高版本拒绝迁移，数据原样
        path = self.folder / "future.db"
        work_db.init(path)
        with closing(work_db.connect(path)) as c, c:
            c.execute("UPDATE work_meta SET value='99' WHERE key='schema_version'")
        with self.assertRaises(work_db.WorkDBError):
            work_db.migrate(path)
        self.assertEqual(self.version(path), "99")

    def test_midway_failure_rolls_back(self):
        # 反例：模拟半途失败——事务回滚，work_meta 不留半成品，旧行完好，恢复后可迁移
        path = self.legacy_db()
        before = self.rows(path)
        real_connect = work_db._connect

        class FailOnInsert:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *args):
                if "INSERT OR REPLACE INTO work_meta" in sql:
                    raise RuntimeError("模拟半途失败")
                return self.conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def flaky(target, *, readonly):
            return FailOnInsert(real_connect(target, readonly=readonly))

        with patch.object(work_db, "_connect", new=flaky):
            with self.assertRaises(RuntimeError):
                work_db.migrate(path)
        with closing(work_db.connect(path, readonly=True)) as c:
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("work_meta", names)  # DDL 随事务回滚
        self.assertEqual(self.rows(path), before)
        result = work_db.migrate(path)  # 恢复后迁移成功
        self.assertEqual(result["applied"], 2)

    def test_backup_consistent_and_refusals(self):
        path = self.folder / "work.db"
        work_db.init(path)
        with closing(work_db.connect(path)) as c, c:
            c.execute("CREATE TABLE marker(tag TEXT)")
            c.execute("INSERT INTO marker VALUES('saved')")
        target = self.folder / "backup.db"
        work_db.backup(path, target)
        with closing(work_db.connect(target, readonly=True)) as c:
            self.assertEqual([r[0] for r in c.execute("SELECT tag FROM marker")], ["saved"])
            self.assertEqual(self.version(target), "1")
        with self.assertRaises(work_db.WorkDBError):  # 目标存在：拒绝覆盖
            work_db.backup(path, target)
        with self.assertRaises(work_db.WorkDBError):  # 错误目录
            work_db.backup(path, self.folder / "missing" / "b.db")


if __name__ == "__main__":
    unittest.main()
