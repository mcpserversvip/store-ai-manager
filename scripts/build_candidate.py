#!/usr/bin/env python3
"""按显式清单构建可重建候选包：运行件与测试件分列，生成 SHA-256 清单与分节清单。

  python3 scripts/build_candidate.py --out data/candidates/K
  python3 scripts/build_candidate.py --out data/candidates/K-lite --manifest config/allowlist.txt

类型与目录限制不可放宽：仅仓库内普通文件；拒绝 .env、密钥、数据库、任何符号链接、
既有目标与缺失必需文件（先拒后建目录，不留半成品）。
旧安装器（scripts/install_board.py）仍只做初装；本脚本不安装、不写板。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

# 显式清单（本卡负责人接入新模块时在此增补）：runtime = 板端与电脑运行件。
RUNTIME = (
    "src/__init__.py", "src/camera.py", "src/db.py", "src/store_tools.py", "src/work_db.py", "src/store_data.py",
    "src/clients/__init__.py", "src/clients/feishu.py", "src/clients/minicpm.py",
    "src/modules/__init__.py", "src/modules/attendance.py", "src/modules/inventory.py",
    "src/modules/ledger.py", "src/modules/patrol.py",
    "board/main.py", "board/app.yaml", "board/icon.png",
    "scripts/__init__.py", "scripts/attendance.py", "scripts/build_candidate.py",
    "scripts/check_capture.py", "scripts/patrol_once.py", "scripts/review_ledger.py",
    "scripts/store_tools.py",
    "config/store.yaml", "config/rules.yaml", "config/inventory.yaml",
    "config/o5_harness.draft.json",
    "requirements.txt", "LICENSE",
)
# 校验件：单测、合成样张与两组算例，供解包后回归。
TESTS = (
    "tests/test_attendance.py", "tests/test_capture.py", "tests/test_candidate.py",
    "tests/test_delivery.py", "tests/test_device_client.py", "tests/test_ledger.py",
    "tests/test_patrol.py", "tests/test_store_tools.py", "tests/test_work_db.py",
    "tests/fixtures/zaoshi/A01.jpg", "tests/fixtures/zaoshi/A02.jpg",
    "docs/examples/replay_restock.py", "docs/examples/replay_stall.py",
)
DEFAULT_MANIFEST = (("runtime", RUNTIME), ("test", TESTS))
# 候选 X（实验）增量：核心 K 之外的实验模块（V02 + J02 依赖同步）
LAB_RUNTIME = (
    "src/jobs.py", "src/capture_worker.py", "src/lab_tools.py",
    "src/stock.py", "src/reservations.py",
    "board/lab.py", "config/o5_lab.json",
)
LAB_TESTS = (
    "tests/test_camera_owner.py", "tests/test_jobs.py", "tests/test_capture_worker.py",
    "tests/test_lab_tools.py", "tests/test_lab_entry.py",
    "tests/test_stock.py", "tests/test_reservations.py", "tests/test_voice_order.py",
)
CANDIDATE_X_MANIFEST = (("runtime", RUNTIME + LAB_RUNTIME), ("test", TESTS + LAB_TESTS))
# 候选 S（最小业务路径，J03）：候选 X + L01/M01/J01/J03 业务模块、配置与联调单测
STALL_RUNTIME = (
    "src/receipt_flow.py", "src/reconcile.py",
    "config/stall_demo.yaml",
    "scripts/check_stock.py", "scripts/review_order.py", "scripts/seed_stall.py",
)
STALL_TESTS = (
    "tests/test_receipt_flow.py", "tests/test_reconcile.py",
    "tests/test_review_order.py", "tests/test_stall_flow.py",
)
CANDIDATE_S_MANIFEST = (
    ("runtime", RUNTIME + LAB_RUNTIME + STALL_RUNTIME),
    ("test", TESTS + LAB_TESTS + STALL_TESTS),
)
CANDIDATE_MANIFESTS = {
    "K": DEFAULT_MANIFEST,
    "X": CANDIDATE_X_MANIFEST,
    "S": CANDIDATE_S_MANIFEST,
}

# 硬红线：与 .gitignore 的密钥与隐私规则对齐，永不进包
FORBIDDEN_NAMES = {".env"}
FORBIDDEN_SUFFIXES = {".db", ".key", ".pem", ".sqlite", ".sqlite3"}
FORBIDDEN_PREFIXES = ("data/", "assets/roster/", "assets/frames/", ".git/", "docs/pineacam-docs/")


class BuildError(RuntimeError):
    """候选包构建拒绝：类型、目录、存在性或缺文件违规。"""


def _classify(rel: str) -> str:
    return "test" if rel.startswith(("tests/", "docs/examples/")) else "runtime"


def _validate(rel: str, base: Path) -> Path:
    """单文件准入：仓库内、普通文件、非链接、非密钥、非隐私目录。"""
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise BuildError(f"拒绝越界路径：{rel}")
    text = rel.replace("\\", "/")
    if Path(text).name in FORBIDDEN_NAMES or Path(text).suffix.lower() in FORBIDDEN_SUFFIXES:
        raise BuildError(f"拒绝密钥或数据库文件进包：{rel}")
    if text.startswith(FORBIDDEN_PREFIXES):
        raise BuildError(f"拒绝隐私或快照目录进包：{rel}")
    source = base / text
    if source.is_symlink():
        raise BuildError(f"拒绝符号链接进包：{rel}")
    if not source.is_file():
        raise BuildError(f"缺少必需文件：{rel}")
    return source


def load_manifest(manifest_path) -> list:
    """--manifest 核准路径表：一行一个相对路径，# 注释；分节按路径前缀判定。"""
    entries = []
    for line in Path(manifest_path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    if not entries:
        raise BuildError("核准路径表为空")
    return entries


def _source_head(base: Path) -> str:
    try:
        result = subprocess.run(["git", "-C", str(base), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def build(out, manifest=None, base=_ROOT, candidate="K") -> dict:
    """构建候选包。两次空目录构建的 SHA256SUMS 与 MANIFEST.json 逐字节一致。

    candidate：K=核心保底（内建全清单），X=实验（K + 实验模块增量），S=最小业务路径（X + L01/M01/J01/J03）。
    """
    out = Path(out)
    if out.exists():
        raise BuildError(f"目标目录已存在，拒绝覆盖：{out}")
    if not out.parent.is_dir():
        raise BuildError(f"目标目录不存在：{out.parent}")
    if manifest is None:
        if candidate not in CANDIDATE_MANIFESTS:
            raise BuildError(f"未知候选档位：{candidate}")
        chosen = CANDIDATE_MANIFESTS[candidate]
        entries = [(kind, rel) for kind, rels in chosen for rel in rels]
    else:
        entries = [(_classify(rel), rel) for rel in load_manifest(manifest)]
    entries.sort(key=lambda item: (item[0], item[1]))  # 排序保证清单顺序与构建一致
    sources = [(kind, rel, _validate(rel, base)) for kind, rel in entries]  # 缺文件先拒
    out.mkdir()
    try:
        lines, sections = [], {"runtime": [], "test": []}
        for kind, rel, source in sources:
            data = source.read_bytes()
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
            sections[kind].append(rel)
        (out / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (out / "MANIFEST.json").write_text(json.dumps(
            {"runtime": sections["runtime"], "test": sections["test"],
             "candidate": candidate, "source": _source_head(base)},
            ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)  # 只清本次产物
        raise
    return {"out": str(out), "files": len(lines),
            "sha256": hashlib.sha256((out / "SHA256SUMS").read_bytes()).hexdigest()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, type=Path, help="新候选目录；既有目标直接拒绝")
    parser.add_argument("--manifest", type=Path,
                        help="核准路径表（一行一个相对路径）；缺省用内置全量清单")
    parser.add_argument("--candidate", choices=("K", "X", "S"), default="K",
                        help="K=核心保底，X=实验（K + 实验模块增量），S=最小业务路径（X + 单据/盘点/复核/演示准备）")
    args = parser.parse_args(argv)
    try:
        result = build(args.out, manifest=args.manifest, candidate=args.candidate)
    except BuildError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
