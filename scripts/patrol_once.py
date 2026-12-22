#!/usr/bin/env python3
"""执行一次闭店巡检。仅本地保留结果，--send / --speak 按需启用，视觉请求会上传图片至 MAP。

  python3 scripts/patrol_once.py --camera
  python3 scripts/patrol_once.py --night --image one.jpg --confirm-image two.jpg
  python3 scripts/patrol_once.py --db data/patrol_demo.db --retry-alert 1 --send
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

_ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(_ROOT))

from src.camera import camera_session


def _camera_frame(target: Path) -> str:
    with camera_session() as cam:
        if hasattr(cam, "skip_frames"):
            cam.skip_frames(20)  # 等待 MaixCAM AE/AWB 收敛，避免首帧过曝
        jpeg = cam.read().to_jpeg(90).to_bytes()
    if not jpeg:
        raise RuntimeError("相机未返回图像")
    target.write_bytes(jpeg)
    return str(target)


def _frames(args, temp: Path):
    """第一帧为阳性时才会请求第二帧，两次采集之间不占用相机。"""
    if args.image:
        yield str(args.image)
        if args.confirm_image:
            yield str(args.confirm_image)
    else:
        yield _camera_frame(temp / "first.jpg")
        time.sleep(1)
        yield _camera_frame(temp / "second.jpg")


def main(argv=None) -> int:
    from src import db
    from src.modules import patrol

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera", action="store_true", help="MaixPy 拍摄入口")
    source.add_argument("--image", type=Path, help="使用已获授权的本地图片")
    source.add_argument("--retry-alert", type=int, help="仅补发指定告警，不再调用视觉模型")
    parser.add_argument("--confirm-image", type=Path, help="第二张独立拍摄的入口图片")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--night", action="store_true", help="模拟闭店时段")
    timing.add_argument("--day", action="store_true", help="模拟营业时段")
    parser.add_argument("--send", action="store_true", help="发送真实飞书通知")
    parser.add_argument("--speak", action="store_true", help="实际播放播报音频")
    parser.add_argument("--wav", type=Path, help="配合 --speak 播放预生成音频，省略则调用 VoxCPM2")
    parser.add_argument("--db", type=Path, help="默认实机使用 store.db，图片或时段模拟使用 patrol_demo.db")
    args = parser.parse_args(argv)
    if args.confirm_image and not args.image:
        parser.error("--confirm-image 需提供 --image")
    if args.wav and not args.speak:
        parser.error("--wav 需同时传入 --speak")
    if args.retry_alert is not None and (not (args.send or args.speak) or args.day or args.night):
        parser.error("重试请指定 --send 或 --speak，不能指定时段")
    if (args.image and args.confirm_image and args.image.exists()
            and args.confirm_image.exists() and args.image.samefile(args.confirm_image)):
        parser.error("复拍必须使用另一张图片")
    simulate = args.day or args.night or args.image is not None
    if simulate and args.db and args.db.resolve() == db.DB_PATH.resolve():
        parser.error("模拟时段或本地图片须使用独立演示库")
    original = db.DB_PATH
    channel = dict(send=args.send, speak=args.speak, wav=str(args.wav) if args.wav else None)
    database = args.db or (_ROOT / "data" / "patrol_demo.db" if simulate else original)
    try:
        db.DB_PATH = database
        if args.retry_alert is not None:
            result = patrol.deliver(args.retry_alert, **channel)
        else:
            with tempfile.TemporaryDirectory() as temp:
                frames = _frames(args, Path(temp))
                result = patrol.check_once(
                    frames.__next__, is_night=args.night if args.night or args.day else None, **channel,
                )
    finally:
        db.DB_PATH = original
    print(json.dumps(dict(result, database=database.name), ensure_ascii=False))
    failed = (result["status"] == "unknown" or result.get("feishu") in ("failed", "running")
              or result.get("voice") in ("playback_failed", "synthesis_failed", "running"))
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(json.dumps({"status": "error", "error": type(exc).__name__}), file=sys.stderr)
        sys.exit(1)
