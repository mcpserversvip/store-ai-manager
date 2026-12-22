"""拍摄任务工：单消费者、相机先释放再识别、临时图按任务隔离并退出清理。

边界（T03 卡片与接口与真值）：
- run_one：认领 → 校验授权与尺寸 → 采集器取帧（相机在采集器内部打开并释放）→ 注入识别器 → 终态写入。
- 识别在相机会话之外运行：慢识别期间相机已释放，短查询（jobs.get）不被阻塞。
- 成功仅返回候选信息；禁用相机、其他持有者、队列满、无许可、空图均不产生假成功。
- 单消费者队列：capture_schedule 表提供主动优先排序与同类排队限长；jobs 表为持久真值。
- 重启不自动重拍：claim_next 只取 queued；失联 running 由 jobs.recover 转 needs_review。
"""
from __future__ import annotations

import shutil
from pathlib import Path
import sqlite3

from src import jobs

SIZES = ((1280, 720), (1920, 1080))   # 授权尺寸（C01 白名单）；实际档位由 C02 现场定，装配层注入
MAX_QUEUED_PER_KIND = 1                # 同类排队限长：同类最多一项等待（契约「接口与真值」C03/T03 行「同类最多一项等待，队满明确拒绝」）

_SCHEDULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_schedule(
  job_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('receipt','shelf')),
  active INTEGER NOT NULL DEFAULT 0,
  seq INTEGER NOT NULL
)
"""


class WorkerError(Exception):
    """队列满、参数非法等预拒绝——不是任务失败，也不产生假成功。"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表（短事务）。capture_schedule 是调度元数据，jobs 表为持久真值。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_SCHEDULE_SCHEMA)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _transaction(conn, fn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = fn(conn)
        conn.execute("COMMIT")
        return result
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _queued_count(conn, kind) -> int:
    """同类排队中任务数：只计 jobs 仍为 queued 的；调度残留行不计入限长。"""
    return conn.execute(
        "SELECT COUNT(*) FROM capture_schedule s JOIN jobs j ON j.job_id = s.job_id "
        "WHERE j.state = 'queued' AND s.kind = ?", (kind,)).fetchone()[0]


def enqueue(conn, request_id, kind, payload, *, active: bool = False) -> dict:
    """入队拍摄任务：业务请求号由受信任入口分配；同类排队超限拒绝（队列满，不假成功）。

    active=True 为主动请求（现场人发起），claim_next 优先处理。
    同号同内容重放返回原任务、不重复入队；同号异内容冲突由 jobs.submit 报出。
    """
    if type(active) is not bool:
        raise WorkerError("active 须为显式布尔")
    if kind not in jobs.KINDS:
        raise jobs.JobError(f"kind 仅允许 {'/'.join(jobs.KINDS)}，伪造类型拒绝")
    if not isinstance(payload, dict):
        raise jobs.JobError("payload 须为 dict")
    existing = conn.execute("SELECT job_id FROM jobs WHERE request_id = ?",
                            (request_id,)).fetchone()
    if existing is None and _queued_count(conn, kind) >= MAX_QUEUED_PER_KIND:
        raise WorkerError(f"队列满：同类（{kind}）排队已达上限 {MAX_QUEUED_PER_KIND}")
    job = jobs.submit(conn, request_id, kind, payload)  # 摘要校验/重放/冲突由 T02 处理
    if job["replayed"]:
        return job
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM capture_schedule").fetchone()[0]
    conn.execute("INSERT INTO capture_schedule(job_id, kind, active, seq) VALUES (?,?,?,?)",
                 (job["job_id"], kind, int(active), seq))
    return dict(job, active=active)


def run_one(conn, job_id, version, collector, recognize, *,
            size=SIZES[0], temp_root=None, authorized=True) -> dict:
    """处理一个任务：认领 → 校验 → 采集 →（相机已释放）→ 识别 → 终态写入。

    返回最新任务状态。任何失败路径都留下可查询的 failed 状态，不产生假成功；
    错误只记类型名，原始错误文本与客户音频、Base64 不进入任务表；
    临时图写入 temp_root/job-<id>/ 隔离目录，退出时清理。
    """
    job = jobs.claim(conn, job_id, version)  # 原子认领：错版本/已 running/待核一律拒绝
    if not authorized:
        return jobs.finish(conn, job_id, job["version"], "failed", {"error": "not_authorized"})
    if tuple(size) not in SIZES:
        return jobs.finish(conn, job_id, job["version"], "failed", {"error": "unauthorized_size"})
    tmp_dir = None
    state, payload = "failed", {"error": "unknown"}
    try:
        image = collector(size)  # 相机在采集器内部打开并释放；禁用/他人持有/超时均抛异常
        if not isinstance(image, (bytes, bytearray)) or not image:
            state, payload = "failed", {"error": "empty_image"}
        else:
            if temp_root is not None:
                tmp_dir = Path(temp_root) / f"job-{job_id}"
                tmp_dir.mkdir(parents=True, exist_ok=False)
                (tmp_dir / "frame.jpg").write_bytes(bytes(image))
            candidates = recognize(image)  # 相机释放后才运行：慢识别不阻塞短查询
            if not isinstance(candidates, dict) or not candidates:
                state, payload = "failed", {"error": "invalid_candidates"}
            else:
                state, payload = "succeeded", {"candidates": candidates}
    except Exception as exc:
        # 禁用相机/其他持有者（CameraBusy）/拍摄超时等——只记错误类型，不记原始文本
        state, payload = "failed", {"error": type(exc).__name__}
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)  # 临时图按任务隔离、退出清理
    return jobs.finish(conn, job_id, job["version"], state, payload)


def claim_next(conn, collector, recognize, *, size=SIZES[0], temp_root=None,
               authorized=True):
    """单消费者：按主动优先、再按入队顺序取一个排队任务，认领并执行一次。

    无排队任务返回 None。执行完毕清理该任务的调度行；失联 running 任务不会被取到
    （join 只匹配 queued），重启后不自动重拍。
    """
    row = conn.execute(
        "SELECT s.job_id FROM capture_schedule s JOIN jobs j ON j.job_id = s.job_id "
        "WHERE j.state = 'queued' ORDER BY s.active DESC, s.seq ASC LIMIT 1").fetchone()
    if row is None:
        return None
    job_id = row["job_id"]
    job = jobs.get(conn, job_id)
    result = run_one(conn, job_id, job["version"], collector, recognize,
                     size=size, temp_root=temp_root, authorized=authorized)
    conn.execute("DELETE FROM capture_schedule WHERE job_id = ?", (job_id,))
    return result
