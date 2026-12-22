"""拍摄任务持久编号：短事务状态机、版本原子比较递增、失联恢复转待核不自动重拍。

边界（接口与真值 §4 T02 契约）：
- submit/claim/finish/get/recover/cancel 均接收显式连接（work_db.connect 取得），本模块不触碰旧 db.DB_PATH 全局。
- jobs 表由本模块幂等创建（ensure_schema）；业务请求号由受信任入口分配；payload 只存规范化摘要。
- 状态机 queued→running→succeeded/failed/needs_review；排队可显式取消为 cancelled。
- 只允许一次认领和一次终态写入；迟到的旧回调（版本过期）不覆盖较新结果；任务表不含客户音频或 Base64。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

KINDS = ("receipt", "shelf")                          # 仅固定业务类型，伪造类型一律拒绝
TERMINAL_WRITE = ("succeeded", "failed", "needs_review")  # finish 可写的终态
CANCELLED = "cancelled"
RESULT_LIMIT = 512                                    # 有限结果摘要（字符），超出截断

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  job_id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('receipt','shelf')),
  payload_digest TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','needs_review','cancelled')),
  version INTEGER NOT NULL DEFAULT 1,
  result TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
"""


class JobError(ValueError):
    """任务状态机与参数校验的统一业务异常。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(payload) -> str:
    """规范化参数摘要：固定键序 JSON + SHA-256，同号异内容可被发现。"""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _bounded_result(result):
    """有限结果摘要：固定键序 JSON 后按长度截断；不存原始音频或超大文本。"""
    if result is None:
        return None
    text = (result if isinstance(result, str)
            else json.dumps(result, sort_keys=True, ensure_ascii=False, default=str))
    return text[:RESULT_LIMIT]


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表（短事务）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_SCHEMA)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _transaction(conn, fn):
    """短写事务：BEGIN IMMEDIATE → fn → COMMIT；异常回滚，不留半成品。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = fn(conn)
        conn.execute("COMMIT")
        return result
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def get(conn: sqlite3.Connection, job_id) -> dict:
    """返回最新状态与版本；跨会话查询与重试用查都走这里。"""
    row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        raise JobError(f"任务不存在：{job_id}")
    return dict(row)


def submit(conn: sqlite3.Connection, request_id, kind: str, payload) -> dict:
    """业务请求号由受信任入口分配。同号同内容重放返回原任务；同号异内容报冲突。"""
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 64:
        raise JobError("request_id 须为受信任入口分配的非空短文本（≤64）")
    if kind not in KINDS:
        raise JobError(f"kind 仅允许 {'/'.join(KINDS)}，伪造类型拒绝")
    if not isinstance(payload, dict):
        raise JobError("payload 须为 dict")
    digest = _digest(payload)

    def write(c):
        row = c.execute("SELECT job_id, request_id, kind, state, version, created_at, updated_at, "
                        "payload_digest FROM jobs WHERE request_id=?", (request_id,)).fetchone()
        if row is not None:
            if row["payload_digest"] != digest:
                raise JobError("同一请求号内容不同，拒绝覆盖原任务")
            return {"job_id": row["job_id"], "request_id": row["request_id"], "kind": row["kind"],
                    "state": row["state"], "version": row["version"],
                    "created_at": row["created_at"], "updated_at": row["updated_at"],
                    "replayed": True}
        cursor = c.execute(
            "INSERT INTO jobs(request_id, kind, payload_digest, state, version, created_at, updated_at) "
            "VALUES(?,?,?,'queued',1,?,?)",
            (request_id, kind, digest, _now(), _now()))
        row = c.execute("SELECT job_id, request_id, kind, state, version, created_at, updated_at "
                        "FROM jobs WHERE job_id=?", (cursor.lastrowid,)).fetchone()
        return dict(row, replayed=False)

    return _transaction(conn, write)


def claim(conn: sqlite3.Connection, job_id, version) -> dict:
    """原子认领：仅 queued 且版本一致才成功；两个执行者只认领一次。"""
    def write(c):
        row = c.execute("SELECT state, version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobError(f"任务不存在：{job_id}")
        if row["state"] != "queued":
            raise JobError(f"仅 queued 可认领（当前 {row['state']}）")
        if row["version"] != version:
            raise JobError("版本不一致，拒绝认领")
        changed = c.execute("UPDATE jobs SET state='running', version=version+1, updated_at=? "
                            "WHERE job_id=? AND version=?", (_now(), job_id, version))
        if changed.rowcount != 1:
            raise JobError("并发认领冲突")
        return get(c, job_id)
    return _transaction(conn, write)


def finish(conn: sqlite3.Connection, job_id, version, state: str, result=None) -> dict:
    """终态写入：仅允许一次；版本过期（迟到旧回调）与终态后重复回写都拒绝。"""
    if state not in TERMINAL_WRITE:
        raise JobError(f"终态仅允许 {'/'.join(TERMINAL_WRITE)}")
    summary = _bounded_result(result)

    def write(c):
        row = c.execute("SELECT state, version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobError(f"任务不存在：{job_id}")
        if row["version"] != version:
            raise JobError("版本不一致，迟到的旧回调不覆盖较新结果")
        if row["state"] in (*TERMINAL_WRITE, CANCELLED):
            raise JobError("已结束任务拒绝重复回写")
        if row["state"] != "running":
            raise JobError(f"仅 running 可写终态（当前 {row['state']}）")
        changed = c.execute("UPDATE jobs SET state=?, result=?, version=version+1, updated_at=? "
                            "WHERE job_id=? AND version=?", (state, summary, _now(), job_id, version))
        if changed.rowcount != 1:
            raise JobError("并发写入冲突")
        return get(c, job_id)
    return _transaction(conn, write)


def cancel(conn: sqlite3.Connection, job_id, version) -> dict:
    """显式取消排队任务。cancelled 为终态：不可认领、不可写终态、不进入恢复范围。"""
    def write(c):
        row = c.execute("SELECT state, version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobError(f"任务不存在：{job_id}")
        if row["state"] != "queued":
            raise JobError("仅 queued 可取消")
        if row["version"] != version:
            raise JobError("版本不一致，拒绝取消")
        changed = c.execute("UPDATE jobs SET state='cancelled', version=version+1, updated_at=? "
                            "WHERE job_id=? AND version=?", (_now(), job_id, version))
        if changed.rowcount != 1:
            raise JobError("并发取消冲突")
        return get(c, job_id)
    return _transaction(conn, write)


def recover(conn: sqlite3.Connection) -> dict:
    """执行者丢失/重启：running 且回执不明转 needs_review，可查询、不自动重拍。

    queued 任务从未执行、无副作用，保持 queued 仍可认领；终态与已取消不处理。
    """
    def write(c):
        running = c.execute("SELECT job_id, version FROM jobs WHERE state='running'").fetchall()
        queued = c.execute("SELECT COUNT(*) AS n FROM jobs WHERE state='queued'").fetchone()["n"]
        for row in running:
            changed = c.execute(
                "UPDATE jobs SET state='needs_review', result=?, version=version+1, updated_at=? "
                "WHERE job_id=? AND version=?",
                ('{"reason": "executor_lost", "note": "回执不明，不自动重拍"}',
                 _now(), row["job_id"], row["version"]))
            if changed.rowcount != 1:
                raise JobError("并发恢复冲突")
        return {"recovered": [r["job_id"] for r in running], "kept_queued": queued}
    return _transaction(conn, write)
