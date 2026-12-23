"""B02 候选包构建回归：两次构建一致、解包副本回归、准入红线。只用临时目录，禁联网。

解包副本回归用 CANDIDATE_NESTED=1 防止包内测试再嵌套递归。
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import unittest

from scripts import build_candidate as builder

ROOT = Path(builder.__file__).resolve().parents[1]


class CandidateBuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def _manifest_file(self, name, *lines):
        path = self.folder / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_two_builds_produce_identical_manifests(self):
        # 验收：两次空目录构建的文件清单一致（逐字节）
        a, b = self.folder / "K-a", self.folder / "K-b"
        builder.build(a)
        builder.build(b)
        self.assertEqual((a / "SHA256SUMS").read_bytes(), (b / "SHA256SUMS").read_bytes())
        self.assertEqual((a / "MANIFEST.json").read_bytes(), (b / "MANIFEST.json").read_bytes())

    def test_manifest_covers_required_paths(self):
        # 验收：清单覆盖 src/camera.py、clients 及新增模块；摘要逐条可复算
        out = Path(builder.build(self.folder / "K")["out"])
        manifest = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
        runtime, test = set(manifest["runtime"]), set(manifest["test"])
        for required in ("src/camera.py", "src/clients/feishu.py", "src/clients/minicpm.py",
                         "src/modules/patrol.py", "src/work_db.py", "board/main.py",
                         "scripts/check_capture.py", "requirements.txt", "LICENSE"):
            self.assertIn(required, runtime)
        self.assertNotIn("scripts/install_board.py", runtime)  # 旧安装器仍只做初装，不进包
        for rel in runtime | test:
            self.assertTrue((out / rel).is_file(), rel)
        for line in (out / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            checksum, rel = line.split("  ", 1)
            self.assertEqual(hashlib.sha256((out / rel).read_bytes()).hexdigest(), checksum)

    @unittest.skipIf(os.environ.get("CANDIDATE_NESTED") == "1",
                     "已在候选副本内运行，外层已覆盖回归，防止嵌套递归")
    def test_extracted_copy_passes_regression(self):
        # 验收：解包副本跑全套离线回归并核对入口导入
        out = Path(builder.build(self.folder / "K")["out"])
        env = {**os.environ, "CANDIDATE_NESTED": "1"}
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
            cwd=out, capture_output=True, text=True, env=env, timeout=600)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("OK", result.stderr)
        for example in ("docs/examples/replay_restock.py", "docs/examples/replay_stall.py"):
            result = subprocess.run([sys.executable, "-B", example], cwd=out,
                                    capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-500:])
        for module in ("src.camera", "src.db", "src.work_db", "src.store_tools",
                       "src.clients.feishu", "src.clients.minicpm",
                       "src.modules.attendance", "src.modules.ledger", "src.modules.patrol",
                       "scripts.patrol_once", "scripts.attendance", "scripts.review_ledger",
                       "scripts.store_tools", "scripts.check_capture", "scripts.build_candidate"):
            result = subprocess.run([sys.executable, "-B", "-c", f"import {module}"],
                                    cwd=out, capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, f"{module}: {result.stderr[-300:]}")

    @unittest.skipIf(os.environ.get("CANDIDATE_NESTED") == "1",
                     "已在候选副本内运行，外层已覆盖回归，防止嵌套递归")
    def test_extracted_candidate_x_passes_regression(self):
        # 验收：候选 X 解包副本能独立通过全部实验与核心回归，无缺失依赖
        out = Path(builder.build(self.folder / "X", candidate="X")["out"])
        env = {**os.environ, "CANDIDATE_NESTED": "1"}
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
            cwd=out, capture_output=True, text=True, env=env, timeout=600)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("OK", result.stderr)
        for module in ("src.stock", "src.reservations", "src.lab_tools", "board.lab"):
            result = subprocess.run([sys.executable, "-B", "-c", f"import {module}"],
                                    cwd=out, capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, f"{module}: {result.stderr[-300:]}")

    def _fake_base(self):
        base = self.folder / "fake-repo"
        (base / "src").mkdir(parents=True)
        (base / "src" / "ok.py").write_text("ok = 1\n", encoding="utf-8")
        (base / ".env").write_text("SECRET=***\n", encoding="utf-8")
        (base / "data.db").write_bytes(b"SQLite format 3\x00fake")
        (base / "outside.txt").write_text("outside\n", encoding="utf-8")
        (base / "link.py").symlink_to(base / "outside.txt")
        return base

    def test_rejects_secret_db_symlink_missing_and_existing(self):
        # 反例：假 .env、假 db、包外链接不进包；缺必需文件与既有目标拒绝且不留半成品
        base = self._fake_base()
        ok = self._manifest_file("ok.txt", "src/ok.py")
        result = builder.build(self.folder / "out-ok", manifest=ok, base=base)
        self.assertTrue((Path(result["out"]) / "src" / "ok.py").is_file())
        for index, bad in enumerate((".env", "data.db", "link.py")):
            manifest = self._manifest_file(f"bad{index}.txt", bad)
            with self.assertRaises(builder.BuildError):
                builder.build(self.folder / f"out-bad{index}", manifest=manifest, base=base)
            self.assertFalse((self.folder / f"out-bad{index}").exists())
        manifest = self._manifest_file("missing.txt", "src/ok.py", "src/gone.py")
        with self.assertRaises(builder.BuildError):
            builder.build(self.folder / "out-missing", manifest=manifest, base=base)
        self.assertFalse((self.folder / "out-missing").exists())
        with self.assertRaises(builder.BuildError):  # 既有目标拒绝覆盖
            builder.build(self.folder / "out-ok", manifest=ok, base=base)

    def test_rejects_outside_paths_and_privacy_dirs(self):
        for index, bad in enumerate(("../escape.py", "/etc/passwd", "data/store.db",
                                     "assets/roster/x.jpg", "docs/pineacam-docs/x.md")):
            manifest = self._manifest_file(f"esc{index}.txt", bad)
            with self.assertRaises(builder.BuildError):
                builder.build(self.folder / f"out-esc{index}", manifest=manifest, base=ROOT)

    def test_partial_manifest_subset_builds(self):
        # 验收：--manifest 核准路径表支持部分功能组合独立构建，限制不放宽
        manifest = self._manifest_file("partial.txt", "src/camera.py", "tests/test_capture.py")
        out = Path(builder.build(self.folder / "K-lite", manifest=manifest)["out"])
        names = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(names["runtime"], ["src/camera.py"])
        self.assertEqual(names["test"], ["tests/test_capture.py"])
        self.assertEqual(len((out / "SHA256SUMS").read_text(encoding="utf-8").splitlines()), 2)

    def test_import_has_no_side_effects(self):
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             f"import sys; sys.path.insert(0, {str(ROOT)!r}); import scripts.build_candidate"],
            capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b"")

    def test_cli_exit_codes(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = builder.main(["--out", str(self.folder / "cli-K")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "ok")
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = builder.main(["--out", str(self.folder / "cli-K")])  # 既有目标
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
