"""MaixPy 相机独占与自动释放。导入时不初始化设备或加载网络客户端。"""
from contextlib import contextmanager
import os
from pathlib import Path

_BUSY = Path("/maixapp/modelbest/run/busy")


@contextmanager
def camera_session(width: int = 640, height: int = 480, pixel_format=None):
    """只移除自己创建的 busy 标记。遇到其他应用占用时停止，避免抢占相机。"""
    from maix import camera
    owner = str(os.getpid())
    mark = _BUSY.parent.is_dir()
    if mark:
        with _BUSY.open("x", encoding="ascii") as handle:
            handle.write(owner)
    try:
        cam = camera.Camera(width, height) if pixel_format is None else camera.Camera(width, height, pixel_format)
        try:
            cam.read()
            cam.read()
            yield cam
        finally:
            cam.close()
    finally:
        if mark and _BUSY.is_file() and _BUSY.read_text(encoding="ascii").strip() == owner:
            _BUSY.unlink(missing_ok=True)
