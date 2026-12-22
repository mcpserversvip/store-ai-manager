"""持久任务库基础：显式路径连接工厂、增量版本迁移、一致性备份。

边界（接口与真值 §4 T01 契约）：
- 仅 init() 能创建新实验库；connect() 永不建文件，缺库一律失败。
- 迁移事务化且幂等；未知更高版本、损坏文件、错误目录一律拒绝，绝不覆盖或重置。
- 本模块不读写旧 db.DB_PATH 全局——旧入口沿用进程级路径，各线程持有独立连接。
- 业务模块新表经 _steps 增量步骤追加（T02 jobs 表等随后），版本号只增不减。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

VERSION = 1               # 当前 schema 版本；迁移只增不减
_BUSY_TIMEOUT_MS = 3000   # 有限 busy 超时：争用即快速失败，不无限挂起


class WorkDBError(RuntimeError):
    """版本、目录、损坏与存在性冲突的统一业务异常。"""


def _steps(from_version: int) -> list:
    """增量迁移步骤：每步为幂等 SQL。新模块在此追加并把 VERSION 提升。"""
    steps = []
    if from_version < 1:
        steps.append("CREATE TABLE IF NOT EXISTS work_meta("
                     "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        steps.append("INSERT OR REPLACE INTO work_meta(key, value) "
                     "VALUES('schema_version', '1')")
    # from_version < 2：T02 在此追加 jobs 表，同时 VERSION=2
    return steps


def _connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        # 强制读文件头：损坏文件在连接建立时即被拦截，而不是泄漏到后续查询
        conn.execute("PRAGMA schema_version")
        if not readonly:
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    except sqlite3.Error as exc:
        raise WorkDBError(f"数据库损坏或无法打开（{type(exc).__name__}）：{path}") from exc
    return conn


def _require_file(path) -> Path:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"数据库不存在，拒绝创建（请先 init）：{target}")
    return target


def connect(path, readonly: bool = False) -> sqlite3.Connection:
    """显式路径连接工厂：每个调用方独立持有，缺库一律失败，绝不触碰旧全局路径。"""
    return _connect(_require_file(Path(path)), readonly=readonly)


def _current_version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='work_meta'").fetchone()
    if not has_meta:
        return 0  # 旧库（db.conn() 建立）：视为无版本，迁移补齐
    row = conn.execute("SELECT value FROM work_meta WHERE key='schema_version'").fetchone()
    if row is None:
        raise WorkDBError("work_meta 缺少 schema_version，拒绝猜测版本")
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        raise WorkDBError("schema_version 不是整数，拒绝迁移")


def init(path) -> Path:
    """显式创建新实验库并迁移到当前版本。目标已存在或目录错误即拒绝，绝不覆盖。"""
    target = Path(path)
    if not target.parent.is_dir():
        raise WorkDBError(f"目标目录不存在，拒绝创建：{target.parent}")
    try:
        handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise WorkDBError(f"实验库已存在，拒绝覆盖：{target}") from exc
    os.close(handle)
    try:
        migrate(target)
    except BaseException:
        target.unlink(missing_ok=True)  # 只清理本次半成品
        raise
    return target


def migrate(path) -> dict:
    """增量版本迁移：事务化、幂等。未知更高版本与损坏文件一律拒绝。"""
    target = _require_file(Path(path))
    with closing(_connect(target, readonly=False)) as conn:
        version = _current_version(conn)
        if version > VERSION:
            raise WorkDBError(f"库版本 {version} 高于当前 {VERSION}，拒绝降级")
        steps = _steps(version)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for step in steps:
                conn.execute(step)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"path": str(target), "from": version,
                "to": VERSION if steps else version, "applied": len(steps)}


def backup(path, new_path) -> Path:
    """sqlite3 backup API 一致性备份。拒绝覆盖既有目标与错误目录。"""
    source = _require_file(Path(path))
    target = Path(new_path)
    if target.exists():
        raise WorkDBError(f"备份目标已存在，拒绝覆盖：{target}")
    if not target.parent.is_dir():
        raise WorkDBError(f"目标目录不存在：{target.parent}")
    with closing(_connect(source, readonly=True)) as src:
        dst = sqlite3.connect(target, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        try:
            src.backup(dst)
        finally:
            dst.close()
    return target
