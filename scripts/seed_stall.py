#!/usr/bin/env python3
"""J03：只能针对新隔离库的模拟档口准备命令（预设合成数据，绝不清空或覆盖既有库）。

示例：
  python3 scripts/seed_stall.py --db /tmp/stall-demo/stall.db

行为边界（接口与真值 §5 / J03 卡片）：
- 仅允许新建不存在的目标路径；既有文件、目录、符号链接或默认 data/store.db 一律拒绝，零改动。
- 统一初始化同一份显式实验库：jobs / capture_schedule（T01/T02/T03）、ledger / ledger_meta（L01）、
  stock_moves（W01）、stock_snapshots（M01）、reservations（W02）与 seed_meta（库标识 db_id + 合成标记）。
- 预设事件明确标注 synthetic=true 与 need_live_recount=true（现场仍须重拍货位，默认不写合成货位快照）。
- 任意步骤异常（含故障注入）均清理新建半成品文件，绝不留脏库。
"""
from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import yaml

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src import capture_worker, db, jobs, receipt_flow, reconcile, reservations, stock, work_db

_SHANGHAI = timezone(timedelta(hours=8))
_STALL_CONFIG = _ROOT / "config" / "stall_demo.yaml"
_DEFAULT_DB = (_ROOT / "data" / "store.db").resolve()
_SEED_LOCK = threading.Lock()

_SEED_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS seed_meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
)
"""


class SeedError(RuntimeError):
    """隔离模拟库准备拒绝：目标已存在、默认库路径或非法参数。"""


def _load_stall_cfg(config_path: Optional[Path] = None) -> dict:
    path = Path(config_path) if config_path else _STALL_CONFIG
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)["stall_demo"]


def _cleanup_db_files(target: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{target}{suffix}")
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def seed_stall_db(
    db_path,
    *,
    date: Optional[str] = None,
    confirm_receipts: bool = True,
    record_deliveries: bool = True,
    config_path: Optional[Path] = None,
    fault_hook: Optional[Callable[[str], None]] = None,
) -> dict:
    """在全新的隔离路径创建统一模拟实验库，写入合成基线并明确标注 synthetic=True。

    默认基线（A01/A02 已交付核准）：
    - SKU001 期初 6 箱；A01 交付 3 箱、A02 交付 1 箱 → 实有 2 箱、物理版本 3；
    - A01（3×80=240 元）与 A02（1×80=80 元）销售单核准 → 待核 0、已确认销售 320 元；
    - 不预写合成货位快照（need_live_recount=True，现场或流程仍须重拍复点）。
    """
    target = Path(db_path)
    if target.is_symlink() or target.exists():
        raise SeedError(f"目标路径已存在，禁止在已有库重置演示数据：{target}")
    if target.resolve() == _DEFAULT_DB:
        raise SeedError(f"拒绝写入默认业务库路径，请使用新隔离路径：{target}")
    if not target.parent.is_dir():
        raise SeedError(f"目标父目录不存在：{target.parent}")

    cfg = _load_stall_cfg(config_path)
    sku = cfg["sku_id"]
    name = cfg["name"]
    unit = cfg["unit"]
    price = int(cfg["price_per_box"])
    opening = int(cfg["opening"])
    biz_date = date or datetime.now(_SHANGHAI).date().isoformat()
    db_id = f"stall-{secrets.token_hex(8)}"
    created_at = datetime.now(_SHANGHAI).isoformat()

    created = False
    try:
        work_db.init(target)
        created = True
        conn = work_db.connect(target)
        try:
            jobs.ensure_schema(conn)
            capture_worker.ensure_schema(conn)
            conn.execute(_SEED_META_SCHEMA)
            conn.executemany(
                "INSERT INTO seed_meta(key, value) VALUES(?, ?)",
                [
                    ("db_id", db_id),
                    ("synthetic", "1"),
                    ("scenario", "stall_demo"),
                    ("need_live_recount", "1"),
                    ("business_date", biz_date),
                    ("created_at", created_at),
                    ("note", "预设事件为合成模拟数据，现场仍须重拍货位"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        if fault_hook:
            fault_hook("after_init")

        # 实物变动与预留/快照表建表（独立连接，autocommit）
        biz_conn = sqlite3.connect(target, timeout=10, isolation_level=None)
        biz_conn.row_factory = sqlite3.Row
        try:
            biz_conn.execute("BEGIN IMMEDIATE")
            try:
                stock.record_move(biz_conn, f"opening:{sku}", sku, opening, "opening", "SYNTH-INIT")
                if record_deliveries:
                    stock.record_move(biz_conn, "dispatch:A01", sku, 3, "delivery", "A01")
                    stock.record_move(biz_conn, "dispatch:A02", sku, 1, "delivery", "A02")
                if fault_hook:
                    fault_hook("during_stock_moves")
                # 幂等确保 reservations 与 stock_snapshots 表存在
                reservations.sellable(biz_conn, sku)
                reconcile.latest_snapshot(biz_conn, sku)
                biz_conn.execute("COMMIT")
            except BaseException:
                biz_conn.execute("ROLLBACK")
                raise
        finally:
            biz_conn.close()

        if fault_hook:
            fault_hook("after_stock_moves")

        # L01 单据草稿与（可选）核准：锁保护全局 db.DB_PATH 切换，杜绝多线程串库
        with _SEED_LOCK:
            a01 = receipt_flow.stage(
                [{"item": name, "qty": 3, "unit": unit, "price": price, "amount": 3 * price}],
                db_path=target, direction="sale", doc_no="A01", date=biz_date,
            )
            a02 = receipt_flow.stage(
                [{"item": name, "qty": 1, "unit": unit, "price": price, "amount": 1 * price}],
                db_path=target, direction="sale", doc_no="A02", date=biz_date,
            )
            if fault_hook:
                fault_hook("after_receipts_staged")
            if confirm_receipts:
                receipt_flow.confirm(a01["ids"][0], db_path=target)
                receipt_flow.confirm(a02["ids"][0], db_path=target)
            rep = receipt_flow.report(biz_date, db_path=target)

        if fault_hook:
            fault_hook("before_return")

        verify_conn = sqlite3.connect(target, timeout=10, isolation_level=None)
        verify_conn.row_factory = sqlite3.Row
        try:
            st = stock.stock_status(verify_conn, sku)
            avail = reservations.sellable(verify_conn, sku)
        finally:
            verify_conn.close()

        return {
            "status": "ok",
            "db": str(target),
            "db_id": db_id,
            "synthetic": True,
            "need_live_recount": True,
            "note": "预设事件为合成模拟数据，现场仍须重拍货位",
            "date": biz_date,
            "sku": sku,
            "on_hand": st["on_hand"],
            "available": avail,
            "physical_version": st["physical_version"],
            "confirmed_sales_yuan": rep["total_amount"],
            "pending_count": rep["needs_review"],
            "deliveries_recorded": record_deliveries,
            "receipts_confirmed": confirm_receipts,
        }
    except BaseException:
        if created:
            _cleanup_db_files(target)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--db", required=True, type=Path, help="新建隔离模拟库路径（既有路径一律拒绝）")
    parser.add_argument("--date", default=None, help="营业日 YYYY-MM-DD（默认上海当天）")
    args = parser.parse_args(argv)
    try:
        result = seed_stall_db(args.db, date=args.date)
    except (SeedError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
