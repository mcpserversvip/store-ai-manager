#!/usr/bin/env python3
"""Install the separate demo launcher from a staged project on MaixCAM2."""
from __future__ import annotations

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
APP_ID = "zaoshi_manager"


def install():
    dest = APPS / APP_ID
    registry = APPS / "app.info"
    if os.path.lexists(dest):
        raise SystemExit(f"{dest} 已存在，未覆盖")
    if not Path("/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs").is_file():
        raise SystemExit("未找到 O5 Harness")
    previous = registry.read_bytes()
    items = configparser.ConfigParser(interpolation=None)
    items.read_string(previous.decode())
    if APP_ID in items:
        raise SystemExit("已有同名注册项")
    with tempfile.TemporaryDirectory(dir=APPS, prefix=".zaoshi-") as temp:
        stage = Path(temp)
        package = stage / APP_ID
        package.mkdir()
        for name in ("app.yaml", "main.py", "icon.png"):
            shutil.copy2(ROOT / "board" / name, package)
        for name in ("scripts/__init__.py", "scripts/store_tools.py", "src/__init__.py",
                     "src/db.py", "src/store_tools.py", "src/modules/__init__.py",
                     "src/modules/ledger.py", "config/inventory.yaml",
                     "config/o5_harness.draft.json", "LICENSE"):
            (package / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, package / name)
        # Generate only our own entry. Never regenerate or reorder vendor records.
        subprocess.run([sys.executable, str(APPS / "gen_app_info.py"), str(stage)], check=True)
        generated = (stage / "app.info").read_text()
        section = generated[generated.index("[" + APP_ID + "]"):]
        proposed = previous.rstrip(b"\n") + b"\n\n" + section.encode()
        verify = configparser.ConfigParser(interpolation=None)
        verify.read_string(proposed.decode())
        if verify.sections() != [*items.sections(), APP_ID] or verify[APP_ID]["exec"] != "main.py":
            raise SystemExit("应用列表校验失败")
        backup = Path("/root") / ("zaoshi-app.info.before-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        with backup.open("xb") as out:
            out.write(previous)
        print(f"原应用目录索引备份 {backup}")
        new_index = stage / "updated.info"
        new_index.write_bytes(proposed)
        shutil.copymode(registry, new_index)
        if registry.read_bytes() != previous or os.path.lexists(dest):
            raise SystemExit("应用目录已变更，停止安装")
        package.rename(dest)
        try:
            os.replace(new_index, registry)
        except BaseException:
            dest.rename(package)
            raise
        print(f"已安装 {APP_ID}，未修改默认配置，未启动会话")


if __name__ == "__main__":
    install()
