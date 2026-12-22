"""MaixPy 相机独占与自动释放。导入时不初始化设备或加载网络客户端。

C03 增补（共用启动器原语，由 V02 装配层组合）：
- 进程内单摄互斥：_LOCK 全程持有会话，打开→预热→取帧→关闭→异常清理成对，峰值打开数 1。
- 所有权核验：任何既有 busy 标记一律 CameraBusy（原因分类）；不静默接管、不删他人或陈旧标记。
  PID 相等不足以准入（疑似***或复用）——一律返回忙，调用方改走分时；不做存活探测。
- 进程内授权上下文：authorize() 由共用启动器显式建立，不接受任何 PID、路径或 bypass 参数，
  HTTP 层无法伪造；grant_instance() 提供启动实例核验入口。
"""
from contextlib import contextmanager
import os
import threading
from pathlib import Path

_BUSY = Path("/maixapp/modelbest/run/busy")
_LOCK = threading.Lock()          # 进程内单摄互斥：峰值打开数 1
_GRANT = threading.local()        # 授权上下文：线程隔离，外部参数无法伪造


class CameraBusy(OSError):
    """设备被占用或所有权无法核验——返回忙，调用方改走分时；不代表硬件故障。

    继承 OSError：保持与原裸 FileExistsError（OSError 子类）完全相同的可捕获性——
    attendance punch() 等消费者的 except (ImportError, OSError, …) 照旧优雅降级，
    不让异常穿透成 CLI traceback（C03 返工修复，复核探针发现）。
    """


@contextmanager
def authorize(instance: str):
    """共用启动器的进程内授权上下文：显式声明本实例持有相机权限。

    嵌套或重复授权拒绝；不接受任何 PID、路径或 bypass 开关——HTTP 层无法伪造。
    """
    if not isinstance(instance, str) or not instance.strip() or len(instance) > 64:
        raise ValueError("instance 须为启动器显式声明的短文本标识（≤64）")
    if getattr(_GRANT, "instance", None) is not None:
        raise ValueError("授权上下文已生效：嵌套或重复授权拒绝")
    _GRANT.instance = instance
    try:
        yield
    finally:
        _GRANT.instance = None


def grant_instance():
    """返回当前生效的授权实例标识；无上下文时返回 None——启动器核验启动实例用。"""
    return getattr(_GRANT, "instance", None)


def _verify_owner(owner: str) -> None:
    """核验 busy 标记所有权：任何既有标记一律返回忙；不静默接管、不删除。"""
    try:
        content = _BUSY.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return  # 无标记 → 空闲，进入排他创建路径
    if not content:
        raise CameraBusy("空标记：所有权无法核验，改走分时")
    if content == owner:
        raise CameraBusy("自身 PID 残留标记：PID 相等不足以准入，疑似***或复用，改走分时")
    if content.isdigit():
        raise CameraBusy(f"设备被进程 {content} 占用（不做存活探测）：改走分时")
    raise CameraBusy("原厂/其他格式标记：所有权无法核验，改走分时")


@contextmanager
def camera_session(width: int = 640, height: int = 480, pixel_format=None):
    """打开→预热→取帧→关闭→异常清理成对；独立 CLI 只清自己的标记。

    进程内单摄互斥：全程持有 _LOCK，峰值打开数 1；两线程并抢串行化，
    第二个会话等第一个完全释放后再打开。
    """
    from maix import camera
    owner = str(os.getpid())
    use_marker = _BUSY.parent.is_dir()
    _LOCK.acquire()
    try:
        if use_marker:
            _verify_owner(owner)
            try:
                with _BUSY.open("x", encoding="ascii") as handle:  # 排他创建
                    handle.write(owner)
            except FileExistsError:
                raise CameraBusy("标记被并发创建：改走分时")
        try:
            cam = camera.Camera(width, height) if pixel_format is None else camera.Camera(width, height, pixel_format)
            try:
                cam.read()  # 预热帧 1
                cam.read()  # 预热帧 2
                yield cam
            finally:
                cam.close()  # 异常也关闭
        finally:
            # 只清自己的标记：被替换成其他内容时不动（持有者被替换反例）
            if use_marker and _BUSY.is_file() and _BUSY.read_text(encoding="ascii").strip() == owner:
                _BUSY.unlink(missing_ok=True)
    finally:
        _LOCK.release()
