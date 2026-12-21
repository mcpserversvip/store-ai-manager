#!/usr/bin/env python3
"""A separate launcher entry. Start the vendor UI with our demo-only tools."""
from __future__ import annotations

import json
import os
import runpy
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

# Installed package layout: main.py, src/, scripts/, config/. Allow repo-local tests too.
HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "src").is_dir() else HERE.parent
sys.path.insert(0, str(ROOT))

from scripts.store_tools import seed_demo
from src.store_tools import make_server

APP = Path("/maixapp/modelbest/current/apps/map_omni_cam2")


def build_config(vendor=APP):
    """Preserve firmware-specific defaults, without modifying the vendor application."""
    base = json.loads((vendor / "config.example.json").read_text(encoding="utf-8"))
    ours = json.loads((ROOT / "config/o5_harness.draft.json").read_text(encoding="utf-8"))
    for key in ("taskPrompt", "voice", "mode"):
        base["foreground"][key] = ours["foreground"][key]
    base["foreground"].update(autoStartSession=False, apiKey="")
    base["foregroundMemory"].update(enabled=False, prewarm=False)
    base["background"]["enabled"] = False
    base["video"]["enabled"] = False
    base["tools"]["custom"] = ours["tools"]["custom"]
    return base


def main():
    os.umask(0o077)
    with TemporaryDirectory(prefix="zaoshi-") as work:
        path = Path(work) / "demo.db"
        seed_demo(path)
        config = Path(work) / "demo.json"
        config.write_text(json.dumps(build_config(), ensure_ascii=False), encoding="utf-8")
        with make_server(path, demo=True) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                # The native wrapper manages busy, device binding and return to the launcher.
                os.environ["O5_HARNESS_CONFIG"] = str(config)
                os.chdir(APP)
                sys.argv = [str(APP / "main.py"), "--config", str(config), "--mode", "audio",
                            "--log-file", str(Path(work) / "o5.log")]
                runpy.run_path(str(APP / "main.py"), run_name="__main__")
            finally:
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    main()
