#!/usr/bin/env python3
"""独立高清取帧探针：仅显式执行时运行，经 camera_session 实测尺寸、耗时与释放结果。

  python3 scripts/check_capture.py --size 1280x720 --repeat 3
  python3 scripts/check_capture.py --size 1920x1080 --repeat 1 --out /tmp/probe-shots

默认不存画面、不联网；--out 只接受新目录（拒绝覆盖既有目标）；
任一帧失败立即中止并非零退出，相机由 camera_session 全路径释放。
已有 busy 标记时不初始化相机、不删他人标记。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

SIZES = ((1280, 720), (1920, 1080))


def parse_size(text: str) -> tuple:
    parts = str(text).lower().split("x")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError("size 须为 WxH 格式，如 1280x720")
    size = (int(parts[0]), int(parts[1]))
    if size not in SIZES:
        allowed = " 或 ".join(f"{w}x{h}" for w, h in SIZES)
        raise ValueError(f"size 仅允许 {allowed}，收到 {text}")
    return size


def probe(width: int, height: int, repeat: int, out) -> list:
    """执行 repeat 次取帧，返回逐帧实测。任一格失败即中止；本次创建的输出目录随失败清理。"""
    from src.camera import camera_session  # 延迟导入：模块级无设备依赖

    directory = Path(out) if out is not None else None
    created = False
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=False)  # 仅新目录；既有目标直接拒绝
        created = True
    results = []
    try:
        for index in range(1, repeat + 1):
            started = time.monotonic()
            with camera_session(width, height) as cam:
                if hasattr(cam, "skip_frames"):
                    cam.skip_frames(20)
                frame = cam.read()
                if frame is None:
                    raise ValueError("相机返回空帧")
                measured_w = frame.width() if callable(frame.width) else frame.width
                measured_h = frame.height() if callable(frame.height) else frame.height
                captured = time.monotonic()
                jpeg = frame.to_jpeg(90).to_bytes()
            finished = time.monotonic()  # with 退出即释放：close 与 busy 清理已在 camera_session 内完成
            if not jpeg:
                raise ValueError("编码结果为空")
            entry = {"index": index, "requested": f"{width}x{height}",
                     "width": measured_w, "height": measured_h,
                     "capture_ms": round((captured - started) * 1000, 1),
                     "encode_ms": round((finished - captured) * 1000, 1),
                     "jpeg_bytes": len(jpeg), "released": True}
            if directory is not None:
                target = directory / f"capture-{index}.jpg"
                with target.open("xb") as handle:  # 排他创建：拒绝同名覆盖
                    handle.write(jpeg)
                entry["saved"] = target.name
            results.append(entry)
    except BaseException:
        if created:
            shutil.rmtree(directory, ignore_errors=True)  # 只清本次产物
        raise
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--size", required=True, help="取帧尺寸，仅允许 1280x720 或 1920x1080")
    parser.add_argument("--repeat", type=int, default=1, help="取帧次数，1 到 20")
    parser.add_argument("--out", type=Path, help="把 JPEG 样张存入新目录；默认不存画面")
    args = parser.parse_args(argv)
    if not 1 <= args.repeat <= 20:
        parser.error("--repeat 须在 1 到 20 之间")
    try:
        width, height = parse_size(args.size)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        results = probe(width, height, args.repeat, args.out)
    except Exception as exc:
        # 失败非零退出；错误体只含类型与摘要，绝不打印图像字节
        print(json.dumps({"status": "error", "error": type(exc).__name__,
                          "detail": str(exc)[:200]}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", "requested": f"{width}x{height}", "frames": results},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
