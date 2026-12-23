#!/usr/bin/env python3
"""独立实验入口（候选 X / S）：单启动器管理原生包装器、相机权限、工作线程、业务适配器与 HTTP。

边界（V02 + J03 卡片 + 接口与真值 §4/§5）：
- 统一显式实验库：--db 指定持久实验库；--ledger 可省（默认与 --db 同一显式库，亦兼容分离账本库）。
  缺库立即中止，绝不静默建库或回落到桌面演示库/默认 data/store.db。
- 重启防错库护栏：支持 --expected-db-id（或 launch expected_db_id），库标识不匹配即 LaunchError 拒绝。
- C02 已选取景：CAPTURE_SIZE = (1280, 720)（720p；1080p 因板端 RGB888 上限不采用）。
- L01 单据与 M01 盘点适配器：process_capture_job 按任务类型路由至 receipt_flow 或 reconcile，
  先释放相机再识别，每线程独立连接并校验 PRAGMA database_list 防工作线程串库；
  未提供外部模型时仅允许显式注入替身或明确走真实本地/MAP 路径，故障回滚不留脏数据。
- 配置纯音频、视频关闭；合并原厂配置仅覆盖允许字段（原演示配置与厂原件零改动）。

候选 S 启动示例（脱离源码目录同样适用）：
  python3 scripts/seed_stall.py --db /tmp/stall/stall.db
  python3 board/lab.py --db /tmp/stall/stall.db --mode split --port 8001 --grant-seconds 180
  python3 scripts/review_order.py --db /tmp/stall/stall.db list
"""
from __future__ import annotations

import argparse
import json
import os
import runpy
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "src").is_dir() else HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import capture_worker, jobs, lab_tools, reservations, stock, work_db
from src.camera import authorize, camera_session

APP = Path("/maixapp/modelbest/current/apps/map_omni_cam2")
ALLOWED_FIELDS = ("taskPrompt", "voice", "mode")   # 合并原厂配置时仅覆盖这些字段
CAPTURE_SIZE = (1280, 720)                         # C02 已选定 720p 档位
_SHANGHAI = timezone(timedelta(hours=8))
_STALL_CONFIG = ROOT / "config" / "stall_demo.yaml"
_LEDGER_DB_LOCK = threading.Lock()                 # 保护 receipt_flow.use_db 全局切换，杜绝多线程串库


class LaunchError(RuntimeError):
    """端口冲突、设备归属不明、重启连错库或模式非法——中止或切分时，不静默降级。"""


def _set_path(config: dict, dotted, value) -> None:
    node = config
    keys = dotted.split(".")
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = value


def _assert_conn_matches_path(conn: sqlite3.Connection, expected_path: Path) -> None:
    """校验 SQLite 连接主库路径与目标显式路径完全一致，杜绝串库。"""
    rows = conn.execute("PRAGMA database_list").fetchall()
    main_file = ""
    for r in rows:
        if r[1] == "main":
            main_file = r[2]
            break
    if not main_file or Path(main_file).resolve() != expected_path.resolve():
        raise LaunchError(f"工作线程连接串库：预期 {expected_path.resolve()}，实际 {main_file}")


def read_db_id(db_path) -> Optional[str]:
    """只读读取显式实验库的 seed_meta.db_id；缺表或无记录返回 None。"""
    p = Path(db_path)
    if not p.is_file():
        return None
    conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='seed_meta'"
        ).fetchone()
        if not has_table:
            return None
        row = conn.execute("SELECT value FROM seed_meta WHERE key='db_id'").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _load_stall_cfg(config_path: Optional[Path] = None) -> dict:
    path = Path(config_path) if config_path else _STALL_CONFIG
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)["stall_demo"]


def _count_pending_receipts(conn: sqlite3.Connection, biz_date: Optional[str] = None) -> int:
    has_ledger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger'"
    ).fetchone()
    if not has_ledger:
        return 0
    if biz_date:
        row = conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE date=? AND needs_review=1", (biz_date,)
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) FROM ledger WHERE needs_review=1").fetchone()
    return int(row[0])


def _stock_breakdown(conn: sqlite3.Connection, sku: str, store_id: str = "default") -> tuple:
    has_moves = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_moves'"
    ).fetchone()
    if not has_moves:
        return 0, 0, 0
    rows = conn.execute(
        "SELECT kind, SUM(qty) AS q FROM stock_moves WHERE sku=? AND store_id=? GROUP BY kind",
        (sku, store_id),
    ).fetchall()
    got = {r[0]: int(r[1]) for r in rows}
    return got.get("opening", 0), got.get("receipt", 0), got.get("delivery", 0)


def _real_camera_collector(size=CAPTURE_SIZE) -> bytes:
    """生产采集器：经 C03 camera_session 打开 → 预热 → 取帧 → 编码 → 释放相机。"""
    w, h = size
    with camera_session(w, h) as cam:
        if hasattr(cam, "skip_frames"):
            cam.skip_frames(20)
        frame = cam.read()
        if frame is None:
            raise ValueError("相机返回空帧")
        jpeg = frame.to_jpeg(90).to_bytes()
    if not jpeg:
        raise ValueError("编码结果为空")
    return jpeg


def make_receipt_adapter(
    db_path,
    *,
    direction: str = "sale",
    recognizer: Optional[Callable[[bytes], dict]] = None,
    doc_no: Optional[str] = None,
    date: Optional[str] = None,
) -> Callable[[bytes], dict]:
    """L01 单据适配器：将采集图像送识别并写入指定显式实验库的草稿表（绝不自动确认）。

    recognizer 为 None 时走 receipt_flow.scan（真实 MAP）；传入替身函数时走 receipt_flow.stage。
    全程加 _LEDGER_DB_LOCK 防止并发工作线程串改 db.DB_PATH。
    """
    target = Path(db_path).resolve()

    def _adapt(image_bytes: bytes) -> dict:
        from src import receipt_flow  # 延迟导入：保持候选 X（无 L01）可独立导入 board.lab
        if not target.is_file():
            raise LaunchError(f"显式实验库不存在：{target}")
        if recognizer is not None:
            extracted = recognizer(image_bytes)
            if not isinstance(extracted, dict) or not extracted.get("rows"):
                raise ValueError("单据识别返回为空或缺少 rows")
            resolved_doc = doc_no or extracted.get("doc_no")
            if not resolved_doc:
                raise ValueError("单据识别缺少 doc_no")
            with _LEDGER_DB_LOCK:
                staged = receipt_flow.stage(
                    extracted["rows"],
                    db_path=target,
                    direction=direction,
                    doc_no=resolved_doc,
                    date=date,
                    score=extracted.get("ocr_score"),
                )
            return {
                "adapter": "receipt_flow",
                "synthetic_model": True,
                "doc_no": staged["doc_no"],
                "ids": staged["ids"],
                "needs_review": staged["needs_review"],
                "duplicate": staged["duplicate"],
                "bytes": len(image_bytes),
            }
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "receipt.jpg"
            img_path.write_bytes(bytes(image_bytes))
            with _LEDGER_DB_LOCK:
                scanned = receipt_flow.scan(
                    str(img_path), db_path=target, direction=direction, doc_no=doc_no, date=date
                )
        return {
            "adapter": "receipt_flow",
            "synthetic_model": False,
            "doc_no": scanned["doc_no"],
            "ids": scanned["ids"],
            "needs_review": scanned["needs_review"],
            "duplicate": scanned["duplicate"],
            "ocr_score": scanned.get("ocr_score"),
            "bytes": len(image_bytes),
        }

    return _adapt


def make_shelf_adapter(
    db_path,
    *,
    sku: Optional[str] = None,
    camera_pos: str = "stall-fixed",
    counter: Optional[Callable[[bytes], dict]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    config_path: Optional[Path] = None,
    biz_date: Optional[str] = None,
    evidence_prefix: str = "EV-SHELF",
    fault_hook: Optional[Callable[[str], None]] = None,
) -> Callable[[bytes], dict]:
    """M01 盘点适配器：读取同库 W01 实物版本与 L01 待核状态，写入快照并返回 reconcile.decide 判断。

    counter 为 None 时走 inventory.count_stock（真实 VLM）；传入替身函数时按返回 {visible, region_ok, sku_ok} 判定。
    写快照在显式短写事务内完成，故障注入时自动 ROLLBACK 不留脏快照。
    """
    target = Path(db_path).resolve()
    cfg = _load_stall_cfg(config_path)
    target_sku = sku or cfg["sku_id"]

    def _adapt(image_bytes: bytes) -> dict:
        from src import reconcile  # 延迟导入：保持候选 X（无 M01）可独立导入 board.lab
        if not target.is_file():
            raise LaunchError(f"显式实验库不存在：{target}")
        now = now_fn() if now_fn is not None else datetime.now(_SHANGHAI)
        # 1. 拍摄前先读当前实物版本与待核数（独立只读阶段）
        if counter is not None:
            counted = counter(image_bytes)
            if not isinstance(counted, dict):
                raise ValueError("盘点识别器须返回 dict")
            visible = counted.get("visible")
            region_ok = bool(counted.get("region_ok", True))
            sku_ok = bool(counted.get("sku_ok", True))
            synthetic_model = True
        else:
            from src.modules import inventory
            with tempfile.TemporaryDirectory() as td:
                img_path = Path(td) / "shelf.jpg"
                img_path.write_bytes(bytes(image_bytes))
                raw = inventory.count_stock(
                    str(img_path), {"id": target_sku, "name": cfg["name"], "unit": cfg["unit"]}
                )
            visible = raw.get("est_qty")
            region_ok = True
            sku_ok = True
            synthetic_model = False

        conn = sqlite3.connect(target, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            _assert_conn_matches_path(conn, target)
            conn.execute("BEGIN IMMEDIATE")
            try:
                st = stock.stock_status(conn, target_sku)
                opening, received, delivered = _stock_breakdown(conn, target_sku)
                pending_count = _count_pending_receipts(conn, biz_date)
                snap = reconcile.Snapshot(
                    sku=target_sku,
                    unit=cfg["unit"],
                    opening=opening,
                    received=received,
                    sold=delivered,
                    visible=visible,
                    threshold=int(cfg["reorder_threshold"]),
                    target=int(cfg["target_stock"]),
                    pending=pending_count > 0,
                    region_ok=region_ok,
                    same_revision=True,
                    fresh=True,
                    sku_ok=sku_ok,
                    camera=camera_pos,
                    physical_version=st["physical_version"],
                    ts=now.isoformat(),
                )
                evidence_no = f"{evidence_prefix}-pv{st['physical_version']}-{int(now.timestamp())}"
                rec = reconcile.record_snapshot(
                    conn, snap,
                    physical_version=st["physical_version"],
                    evidence_no=evidence_no,
                    camera=camera_pos,
                    region_ok=region_ok,
                    same_revision=True,
                    now=now,
                )
                if fault_hook:
                    fault_hook("before_snapshot_commit")
                decision = reconcile.decide(snap)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        return {
            "adapter": "reconcile",
            "synthetic_model": synthetic_model,
            "sku": target_sku,
            "visible": visible,
            "on_hand": st["on_hand"],
            "physical_version": rec["physical_version"],
            "pending_count": pending_count,
            "decision": decision["decision"],
            "reason_code": decision["reason_code"],
            "suggest_qty": decision["suggest_qty"],
            "evidence_no": rec["evidence_no"],
            "ts": rec["ts"],
            "bytes": len(image_bytes),
        }

    return _adapt


def process_capture_job(
    db_path,
    job_id: Optional[int] = None,
    *,
    collector: Optional[Callable[[tuple], bytes]] = None,
    receipt_recognizer: Optional[Callable[[bytes], dict]] = None,
    shelf_counter: Optional[Callable[[bytes], dict]] = None,
    temp_root: Optional[Path] = None,
    size: tuple = CAPTURE_SIZE,
    authorized: bool = True,
    camera_pos: str = "stall-fixed",
    now_fn: Optional[Callable[[], datetime]] = None,
    config_path: Optional[Path] = None,
    biz_date: Optional[str] = None,
    fault_hook: Optional[Callable[[str], None]] = None,
) -> Optional[dict]:
    """在指定显式实验库上处理一个排队拍摄任务：C02 尺寸取帧 → 释放相机 → 路由 L01/M01 适配器。

    每线程独立连接并校验 PRAGMA database_list 绑定目标库，杜绝工作线程串库。
    """
    target = Path(db_path).resolve()
    if not target.is_file():
        raise LaunchError(f"显式实验库不存在：{target}")
    cap = collector if collector is not None else _real_camera_collector
    conn = work_db.connect(target)
    try:
        _assert_conn_matches_path(conn, target)
        jobs.ensure_schema(conn)
        capture_worker.ensure_schema(conn)
        if job_id is None:
            row = conn.execute(
                "SELECT job_id, kind, version FROM jobs WHERE state='queued' ORDER BY job_id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            target_id, kind, version = row["job_id"], row["kind"], row["version"]
        else:
            job = jobs.get(conn, job_id)
            target_id, kind, version = job["job_id"], job["kind"], job["version"]

        if kind == "receipt":
            adapter = make_receipt_adapter(target, recognizer=receipt_recognizer, date=biz_date)
        elif kind == "shelf":
            adapter = make_shelf_adapter(
                target,
                camera_pos=camera_pos,
                counter=shelf_counter,
                now_fn=now_fn,
                config_path=config_path,
                biz_date=biz_date,
                fault_hook=fault_hook,
            )
        else:
            raise ValueError(f"不支持的任务类型：{kind}")

        res = capture_worker.run_one(
            conn, target_id, version, cap, adapter,
            size=size, temp_root=temp_root, authorized=authorized,
        )
        conn.execute("DELETE FROM capture_schedule WHERE job_id = ?", (target_id,))
        conn.commit()
        return res
    finally:
        conn.close()


def verify_stall_readiness(
    db_path,
    *,
    sku: Optional[str] = None,
    now: Optional[datetime] = None,
    config_path: Optional[Path] = None,
    biz_date: Optional[str] = None,
) -> dict:
    """核查统一实验库的可承诺就绪态：检测未核草稿、缺交付/账实差异、缺快照、旧版本或快照过期。"""
    target = Path(db_path).resolve()
    if not target.is_file():
        raise LaunchError(f"显式实验库不存在：{target}")
    from src import reconcile  # 延迟导入：保持候选 X（无 M01）可独立导入 board.lab
    cfg = _load_stall_cfg(config_path)
    target_sku = sku or cfg["sku_id"]
    ttl_min = int(cfg.get("snapshot_ttl_minutes", reconcile.DEFAULT_TTL_MINUTES))
    check_now = now or datetime.now(_SHANGHAI)

    conn = sqlite3.connect(target, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        _assert_conn_matches_path(conn, target)
        st = stock.stock_status(conn, target_sku)
        opening, received, delivered = _stock_breakdown(conn, target_sku)
        avail = reservations.sellable(conn, target_sku)
        reserved = int(
            conn.execute(
                "SELECT COALESCE(SUM(qty),0) FROM reservations WHERE sku=? AND state='confirmed'",
                (target_sku,),
            ).fetchone()[0]
        )
        pending_count = _count_pending_receipts(conn, biz_date)
        latest = reconcile.latest_snapshot(conn, target_sku)
    finally:
        conn.close()

    reasons = []
    if not st["has_opening"]:
        reasons.append("missing_opening")
    if pending_count > 0:
        reasons.append("pending_receipts")

    decision = None
    if latest is None:
        reasons.append("missing_snapshot")
    else:
        expired, future = reconcile.is_expired(latest["ts"], now=check_now, ttl_minutes=ttl_min)
        same_rev = latest["physical_version"] == st["physical_version"]
        if expired or future:
            reasons.append("stale_snapshot")
        if not same_rev:
            reasons.append("stale_physical_version")
        if not bool(latest["region_ok"]):
            reasons.append("region_bad")
        snap = reconcile.Snapshot(
            sku=target_sku,
            unit=cfg["unit"],
            opening=opening,
            received=received,
            sold=delivered,
            visible=latest["visible"],
            threshold=int(cfg["reorder_threshold"]),
            target=int(cfg["target_stock"]),
            pending=pending_count > 0,
            region_ok=bool(latest["region_ok"]),
            same_revision=same_rev,
            fresh=not (expired or future),
            sku_ok=True,
            physical_version=latest["physical_version"],
            ts=latest["ts"],
        )
        decision = reconcile.decide(snap)
        if decision["reason_code"] == reconcile.RC_DISCREPANCY:
            reasons.append("stock_discrepancy")
        elif decision["reason_code"] in (reconcile.RC_UNKNOWN_VISIBLE, reconcile.RC_NEGATIVE, reconcile.RC_BAD_SKU):
            reasons.append(decision["reason_code"].lower())

    return {
        "db": str(target),
        "db_id": read_db_id(target),
        "sku": target_sku,
        "ready_to_promise": len(reasons) == 0,
        "reasons": reasons,
        "on_hand": st["on_hand"],
        "reserved": reserved,
        "available": avail,
        "physical_version": st["physical_version"],
        "pending_count": pending_count,
        "latest_snapshot": latest,
        "reconcile_decision": decision,
    }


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
        base["tools"]["custom"] = config["tools"]["custom"]   # 实验七工具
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


def launch(db_path, ledger_path=None, mode="split", *, run_wrapper, port=0,
           auth=None, isolated_root=None, config_path=None, expected_db_id=None):
    """单启动器生命周期：隔离目录 → 显式实验库核验 → HTTP 工作线程 → 相机授权 → 包装器 → 退出回收。

    ledger_path 缺省时与 db_path 统一指向同一显式实验库（J03 统一复核端与读工具）。
    传入 expected_db_id 时校验库内 seed_meta.db_id，防止重启后连接错库。
    """
    if mode not in ("split", "audio"):
        raise LaunchError(f"mode 仅允许 split 或 audio，收到 {mode}")
    db_path = Path(db_path)
    resolved_ledger = Path(ledger_path) if ledger_path is not None else db_path
    _prepare_work_db(db_path)   # 缺库即失败，不静默建库
    if not resolved_ledger.is_file():
        raise LaunchError(f"显式账本库不存在，拒绝回落默认库：{resolved_ledger}")
    actual_db_id = read_db_id(db_path)
    if expected_db_id is not None and actual_db_id != expected_db_id:
        raise LaunchError(f"重启后连接错库：预期 db_id={expected_db_id}，实际={actual_db_id}")

    auth = auth if auth is not None else lab_tools.CaptureAuth()
    config_path = Path(config_path) if config_path else ROOT / "config" / "o5_lab.json"
    isolated = Path(isolated_root) if isolated_root else Path.cwd() / "lab-isolated"
    isolated.mkdir(parents=True, exist_ok=True)
    config_file = isolated / "lab.json"
    log_file = isolated / "voice.log"

    config = build_lab_config(config_path)
    config_file.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        server = lab_tools.make_lab_server(resolved_ledger, db_path, auth=auth, port=port)
    except OSError as exc:
        raise LaunchError(f"端口冲突，中止或切分时：{exc}") from exc
    http_thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    try:
        http_thread.start()
        with authorize(f"zaoshi-lab:{os.getpid()}"):
            run_wrapper(str(config_file), mode, str(log_file), str(resolved_ledger),
                        server.server_address)
    finally:
        # 仅应用退出后回收自己资源：停 HTTP 服务线程并关闭服务
        server.shutdown()
        http_thread.join(timeout=2)
        server.server_close()
    return {"mode": mode, "db": str(db_path), "ledger": str(resolved_ledger),
            "db_id": actual_db_id, "capture_size": f"{CAPTURE_SIZE[0]}x{CAPTURE_SIZE[1]}",
            "isolated": str(isolated), "config": str(config_file), "log": str(log_file)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="显式持久实验库路径（须已初始化，如 seed_stall.py）")
    parser.add_argument("--ledger", default=None, type=Path,
                        help="可选分离账本库；省略时与 --db 共用同一显式实验库")
    parser.add_argument("--mode", choices=("split", "audio"), default="split", help="分时或纯音频")
    parser.add_argument("--port", type=int, default=8001, help="实验 HTTP 端口（仅回环）")
    parser.add_argument("--headless", action="store_true", help="无屏纯语音启动原生包装器（避免与桌面 launcher 抢显示）")
    parser.add_argument("--grant-seconds", type=float, default=0, help="受信任本地入口显式开启抓拍/草稿授权窗口时长（秒），默认不开启")
    parser.add_argument("--expected-db-id", default=None, help="重启重连时校验 seed_meta.db_id，防连接错库")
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
                        port=args.port, auth=auth, expected_db_id=args.expected_db_id)
    except (LaunchError, work_db.WorkDBError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
