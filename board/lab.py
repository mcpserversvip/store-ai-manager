#!/usr/bin/env python3
"""独立实验入口（候选 X）：单启动器管理原生包装器、相机权限、工作线程与 HTTP。

边界（V02 卡片 + 接口与真值 §4 V01/V02 行）：
- --db 独立任务库、--ledger 只读账本库、--mode split 或 audio（默认 split）；只在用户主动开启后运行。
- 配置纯音频、视频关闭；合并原厂配置仅覆盖允许字段（原演示配置与厂原件零改动）。
- 配置与原声日志进隔离目录；拍照需一次本地授权（CaptureAuth.grant，不经 HTTP）。
- 原始忙碌标记不能证明相机空闲——相机权限走 C03 authorize 上下文；采集是分时模式下的按需动作（V03），
  本启动器只建好队列与授权基础设施，不轮询采集。
- 端口冲突、设备归属不明 → 中止（LaunchError），不静默降级；禁止重跑初装器、禁止同时抢屏、禁止双播放器。
"""
from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "src").is_dir() else HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import capture_worker, jobs, lab_tools, work_db
from src.camera import authorize

APP = Path("/maixapp/modelbest/current/apps/map_omni_cam2")
ALLOWED_FIELDS = ("taskPrompt", "voice", "mode")   # 合并原厂配置时仅覆盖这些字段


class LaunchError(RuntimeError):
    """端口冲突、设备归属不明或模式非法——中止或切分时，不静默降级。"""


def _set_path(config: dict, dotted, value) -> None:
    node = config
    keys = dotted.split(".")
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = value


def build_lab_config(lab_config_path, vendor_config_path=None) -> dict:
    """合并实验配置：仅覆盖允许字段 + 强制安全 posture；厂原件与演示配置零改动。

    vendor_config_path 为 None 时直接返回实验配置（离线测试用）；生产合并原厂 config.example.json。
    """
    config = json.loads(Path(lab_config_path).read_text(encoding="utf-8"))
    if vendor_config_path is not None:
        vendor = json.loads(Path(vendor_config_path).read_text(encoding="utf-8"))
        base = json.loads(json.dumps(vendor))       # 深拷贝，绝不改厂原件
        for field in ALLOWED_FIELDS:
            if field in config.get("foreground", {}):
                base.setdefault("foreground", {})[field] = config["foreground"][field]
        base["tools"]["custom"] = config["tools"]["custom"]   # 实验五工具
        config = base
    # 强制安全 posture：视频关、自动会话关、记忆关、后台关、无密钥
    _set_path(config, "video.enabled", False)
    _set_path(config, "foreground.autoStartSession", False)
    _set_path(config, "foregroundMemory.enabled", False)
    _set_path(config, "background.enabled", False)
    _set_path(config, "foreground.apiKey", "")
    return config


def _prepare_work_db(db_path) -> None:
    """独立任务库：缺库即失败（启动器绝不静默建库）；确保 jobs 与 capture_schedule 表就位。"""
    conn = work_db.connect(db_path)
    try:
        jobs.ensure_schema(conn)
        capture_worker.ensure_schema(conn)
    finally:
        conn.close()


def launch(db_path, ledger_path, mode="split", *, run_wrapper, port=0,
           auth=None, isolated_root=None, config_path=None):
    """单启动器生命周期：隔离目录 → 独立库 → HTTP 工作线程 → 相机授权 → 包装器 → 退出回收。

    run_wrapper(config_path, mode, log_path, ledger_path) 为可注入原生包装器运行器：
    测试传替身，生产传 runpy 原厂 main.py。仅应用退出后回收自己资源（HTTP 服务线程）。
    端口冲突或模式非法 → LaunchError（中止或切分时），不静默降级。
    """
    if mode not in ("split", "audio"):
        raise LaunchError(f"mode 仅允许 split 或 audio，收到 {mode}")
    auth = auth if auth is not None else lab_tools.CaptureAuth()
    config_path = Path(config_path) if config_path else ROOT / "config" / "o5_lab.json"
    isolated = Path(isolated_root) if isolated_root else Path.cwd() / "lab-isolated"
    isolated.mkdir(parents=True, exist_ok=True)
    config_file = isolated / "lab.json"
    log_file = isolated / "voice.log"

    config = build_lab_config(config_path)
    config_file.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    _prepare_work_db(db_path)   # 缺库即失败，不静默建库

    try:
        server = lab_tools.make_lab_server(ledger_path, db_path, auth=auth, port=port)
    except OSError as exc:
        raise LaunchError(f"端口冲突，中止或切分时：{exc}") from exc
    http_thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    try:
        http_thread.start()
        with authorize(f"zaoshi-lab:{os.getpid()}"):
            run_wrapper(str(config_file), mode, str(log_file), str(ledger_path),
                        server.server_address)
    finally:
        # 仅应用退出后回收自己资源：停 HTTP 服务线程并关闭服务
        server.shutdown()
        http_thread.join(timeout=2)
        server.server_close()
    return {"mode": mode, "db": str(db_path), "ledger": str(ledger_path),
            "isolated": str(isolated), "config": str(config_file), "log": str(log_file)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="独立任务库路径（须已 init）")
    parser.add_argument("--ledger", required=True, type=Path, help="只读三工具的账本库")
    parser.add_argument("--mode", choices=("split", "audio"), default="split", help="分时或纯音频")
    parser.add_argument("--port", type=int, default=8001, help="实验 HTTP 端口（仅回环）")
    parser.add_argument("--headless", action="store_true", help="无屏纯语音启动原生包装器（避免与桌面 launcher 抢显示）")
    parser.add_argument("--grant-seconds", type=float, default=0, help="受信任本地入口显式开启抓拍授权窗口时长（秒），默认不开启")
    args = parser.parse_args(argv)

    def run_wrapper(config_path, mode, log_path, ledger_path, server_address):
        # 生产包装器读配置里的工具 URL（端口 8001），server_address 仅测试替身使用
        # 原生 o5-harness-rs 仅接受 audio/omni/video，分时(split)下以纯音频(audio)启动
        wrapper_mode = "audio" if mode == "split" else mode
        os.environ["O5_HARNESS_CONFIG"] = config_path
        os.chdir(APP)
        argv_cmd = [str(APP / "main.py"), "--config", config_path, "--mode", wrapper_mode,
                    "--log-file", log_path]
        if args.headless:
            argv_cmd.append("--headless")
        sys.argv = argv_cmd
        runpy.run_path(str(APP / "main.py"), run_name="__main__")

    auth = None
    if args.grant_seconds > 0:
        auth = lab_tools.CaptureAuth()
        auth.grant(args.grant_seconds)

    try:
        result = launch(args.db, args.ledger, args.mode, run_wrapper=run_wrapper,
                        port=args.port, auth=auth)
    except (LaunchError, work_db.WorkDBError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
