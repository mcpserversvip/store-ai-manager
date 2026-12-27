#!/usr/bin/env python3
"""将「松果掌柜（PineaKeeper）」独立安装或升级到 MaixCAM2 桌面（/maixapp/apps/pineakeeper）。

安全边界：
- 仅管理自有目录 /maixapp/apps/pineakeeper 与 app.info 中的 [pineakeeper] 段；
- 绝不修改原厂应用或早先演示应用 zaoshi_manager；
- 修改 app.info 前自动备份至 /root/pineakeeper-app.info.before-<时间戳>。
"""
from __future__ import annotations

import argparse
import configparser
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APPS = Path("/maixapp/apps")
APP_ID = "pineakeeper"

PACKAGE_FILES = (
    "board/__init__.py",
    "board/pineakeeper.py",
    "board/pineakeeper_render.py",
    "board/pineakeeper_ui.py",
    "board/pineakeeper_web.py",
    "board/review_view.py",
    "config/catalog.yaml",
    "config/inventory.yaml",
    "config/o5_lab.json",
    "config/rules.yaml",
    "config/stall_demo.yaml",
    "config/store.yaml",
    "scripts/__init__.py",
    "scripts/review_order.py",
    "src/__init__.py",
    "src/board_hw.py",
    "src/camera.py",
    "src/capture_worker.py",
    "src/chestnut_ops.py",
    "src/face_id.py",
    "src/feishu_notify.py",
    "src/imu_guard.py",
    "src/clients/__init__.py",
    "src/clients/feishu.py",
    "src/clients/minicpm.py",
    "src/db.py",
    "src/jobs.py",
    "src/lab_tools.py",
    "src/offline_tts.py",
    "src/modules/__init__.py",
    "src/modules/attendance.py",
    "src/modules/inventory.py",
    "src/modules/ledger.py",
    "src/modules/patrol.py",
    "src/receipt_flow.py",
    "src/reconcile.py",
    "src/reservations.py",
    "src/staff_store.py",
    "src/stock.py",
    "src/store_tools.py",
    "src/store_data.py",
    "src/patrol_pin.py",
    "src/wake_word.py",
    "src/weather_store.py",
    "src/work_db.py",
    "LICENSE",
)

LAUNCHER_MAIN = """#!/usr/bin/env python3
import os, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
os.chdir(HERE)

from board.pineakeeper import main

if __name__ == "__main__":
    raise SystemExit(main())
"""


def install(*, upgrade: bool = False) -> None:
    dest = APPS / APP_ID
    registry = APPS / "app.info"
    if not Path("/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs").is_file():
        raise SystemExit("未找到原厂 O5 Harness（/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs）")
    if os.path.lexists(dest) and not upgrade:
        raise SystemExit(f"{dest} 已存在；如需升级自有应用请加 --upgrade")

    previous = registry.read_bytes()
    items = configparser.ConfigParser(interpolation=None)
    items.read_string(previous.decode("utf-8"))
    if APP_ID in items and not upgrade:
        raise SystemExit(f"app.info 已有 [{APP_ID}]；如需升级请加 --upgrade")

    with tempfile.TemporaryDirectory(dir=APPS, prefix=".pineakeeper-") as temp:
        stage = Path(temp)
        package = stage / APP_ID
        package.mkdir()
        shutil.copy2(ROOT / "board" / "pineakeeper_app.yaml", package / "app.yaml")
        shutil.copy2(ROOT / "board" / "icon.png", package / "icon.png")
        (package / "main.py").write_text(LAUNCHER_MAIN, encoding="utf-8")
        os.chmod(package / "main.py", 0o755)
        (package / "board").mkdir(exist_ok=True)
        (package / "board" / "__init__.py").write_text("", encoding="utf-8")

        for rel in PACKAGE_FILES:
            src = ROOT / rel
            if not src.is_file():
                if rel == "board/__init__.py":
                    continue
                raise SystemExit(f"缺少必需打包文件：{rel}")
            dst = package / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        # 首次升级保留原有本机词典，后续由持久目录维护。
        old_catalog = dest / "config" / "catalog.yaml"
        if upgrade and old_catalog.is_file():
            shutil.copy2(old_catalog, package / "config" / "catalog.yaml")

        subprocess.run([sys.executable, str(APPS / "gen_app_info.py"), str(stage)], check=True)
        generated = (stage / "app.info").read_text(encoding="utf-8")
        section = generated[generated.index(f"[{APP_ID}]"):].strip()

        text = previous.decode("utf-8")
        # 若已有 [pineakeeper] 段则先摘除，再统一置顶到 [basic] 段之后（桌面第 1 位）
        if APP_ID in items:
            marker = f"[{APP_ID}]"
            start = text.index(marker)
            next_idx = text.find("\n[", start + len(marker))
            if next_idx == -1:
                text = text[:start].rstrip("\n") + "\n"
            else:
                text = text[:start].rstrip("\n") + "\n\n" + text[next_idx:].lstrip("\n")

        basic_marker = "[basic]"
        if basic_marker in text:
            b_start = text.index(basic_marker)
            b_next = text.find("\n[", b_start + len(basic_marker))
            if b_next == -1:
                proposed_text = text.rstrip("\n") + "\n\n" + section + "\n"
            else:
                proposed_text = (
                    text[:b_next].rstrip("\n")
                    + "\n\n"
                    + section
                    + "\n\n"
                    + text[b_next:].lstrip("\n")
                )
        else:
            proposed_text = section + "\n\n" + text.lstrip("\n")
        proposed = proposed_text.encode("utf-8")

        verify = configparser.ConfigParser(interpolation=None)
        verify.read_string(proposed.decode("utf-8"))
        if verify[APP_ID]["exec"] != "main.py":
            raise SystemExit("app.info 校验失败：exec 不为 main.py")

        backup = Path("/root") / ("pineakeeper-app.info.before-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        with backup.open("xb") as out:
            out.write(previous)
        print(f"已备份原 app.info 至 {backup}")

        new_index = stage / "updated.info"
        new_index.write_bytes(proposed)
        shutil.copymode(registry, new_index)

        old_backup_dir = None
        if os.path.lexists(dest):
            old_backup_dir = stage / f"{APP_ID}.old"
            dest.rename(old_backup_dir)
        package.rename(dest)
        try:
            os.replace(new_index, registry)
        except BaseException:
            dest.rename(package)
            if old_backup_dir is not None:
                old_backup_dir.rename(dest)
            raise
        print(f"已安装「松果掌柜（{APP_ID}）」至 {dest}，未修改原厂应用与 zaoshi_manager")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="安装/升级松果掌柜（PineaKeeper）至 MaixCAM2 桌面")
    ap.add_argument("--upgrade", action="store_true", help="允许升级已安装的自有 pineakeeper 应用")
    ns = ap.parse_args()
    install(upgrade=ns.upgrade)
