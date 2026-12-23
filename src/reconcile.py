"""M01：核对盘点快照并限制调货建议。

新判断 decide() 把 19 条独立算例逐一映射（与 docs/examples/replay_restock.py 同一把尺）；
旧阈值函数 inventory.restock_suggestions 只留作基线，业务调用统一走 decide()。

契约（接口与真值 §5/§6）：
- 快照记录商品、单位、区域、可见数、时间、机位、完整性、拍摄前 physical_version 和取证号。
- 复核实有减待发等于架上应见数（待发已占用不重复扣减；在途不计实有）。
- 实物移动、切机位、未核单或快照过期暂停承诺；未知不等同零。
- 过期初始 30 分钟（可配置，与盘点间隔对齐），未来时间戳也拒绝。
- decide() 绝不据此改账；只改变预留时保留实物版本、另增订单版本（订单版本归 W02）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

# 原因码（保留未知与差异原因码；对外输出含状态＋理由码，见接口与真值 §4）
RC_RESTOCK = "RESTOCK"                  # 建议补货
RC_NO_RESTOCK = "NO_RESTOCK"            # 无需补货
RC_DISCREPANCY = "DISCREPANCY"          # 差异：账实不符，先复点
RC_PENDING_RECEIPT = "PENDING_RECEIPT"  # 有待核，先核单
RC_UNKNOWN_VISIBLE = "UNKNOWN_VISIBLE"  # 可见数未知，重拍或人工盘点
RC_STALE = "STALE"                      # 过期/旧版本/切机位/遮挡，重拍或人工盘点
RC_NEGATIVE = "NEGATIVE_BALANCE"        # 负结存
RC_BAD_CONFIG = "BAD_CONFIG"            # 复核配置或数量
RC_BAD_SKU = "BAD_SKU"                  # 复核商品或单位
RC_REQUEST_OPEN = "REQUEST_OPEN"        # 已有建议在途，不重复派单

DEFAULT_TTL_MINUTES = 30                # 快照过期（可配置），与盘点间隔对齐


@dataclass
class Snapshot:
    """盘点快照：decide() 输入＋实物模块字段（机位/取证号/版本/时间/完整性）。"""
    sku: str = "SKU001"
    unit: str = "箱"
    opening: int = 6
    received: int = 0
    sold: int = 3
    visible: Optional[int] = 2
    threshold: int = 3
    target: int = 6
    pending: bool = False          # 有待核单据
    region_ok: bool = True         # 区域有效（无遮挡/移位）
    same_revision: bool = True     # 同版本（照片对应当前流水）
    fresh: bool = True             # 未过期
    sku_ok: bool = True            # 货签相符
    request_open: bool = False     # 未结调货建议
    # 实物模块字段
    camera: str = ""               # 机位
    evidence_no: str = ""          # 取证号
    physical_version: Optional[int] = None  # 拍摄前 physical_version
    complete: bool = True          # 完整性
    ts: str = ""                   # 采集时间（带时区）


def decide(s: Snapshot) -> dict:
    """新判断：19 条独立算例逐一映射。返回 {decision, reason_code, suggest_qty, unit}；绝不据此改账。"""
    def out(decision: str, rc: str, qty: Optional[int] = None) -> dict:
        return {"decision": decision, "reason_code": rc, "suggest_qty": qty, "unit": s.unit}

    counts = (s.opening, s.received, s.sold, s.threshold, s.target)
    if any(type(n) is not int or n < 0 for n in counts) or not 0 < s.threshold <= s.target:
        return out("复核配置或数量", RC_BAD_CONFIG)
    if s.unit != "箱" or not s.sku_ok:
        return out("复核商品或单位", RC_BAD_SKU)
    if s.pending:
        return out("先核单", RC_PENDING_RECEIPT)
    balance = s.opening + s.received - s.sold
    if balance < 0:
        return out("复核负结存", RC_NEGATIVE)
    if not (s.same_revision and s.fresh and s.region_ok):
        return out("重拍或人工盘点", RC_STALE)
    if type(s.visible) is not int or s.visible < 0:
        return out("重拍或人工盘点", RC_UNKNOWN_VISIBLE)
    if balance != s.visible:
        return out("复核差异", RC_DISCREPANCY)
    if balance >= s.threshold:
        return out("无需补货", RC_NO_RESTOCK)
    if s.request_open:
        return out("已有建议待处理", RC_REQUEST_OPEN)
    return out(f"建议补{s.target - balance}箱", RC_RESTOCK, s.target - balance)


_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS stock_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sku TEXT NOT NULL,
  unit TEXT NOT NULL,
  visible INTEGER,
  camera TEXT NOT NULL DEFAULT '',
  evidence_no TEXT NOT NULL DEFAULT '',
  physical_version INTEGER,
  complete INTEGER NOT NULL DEFAULT 1,
  region_ok INTEGER NOT NULL DEFAULT 1,
  same_revision INTEGER NOT NULL DEFAULT 1,
  ts TEXT NOT NULL,
  created_at TEXT DEFAULT (datetime('now','localtime'))
)
"""


def record_snapshot(conn: sqlite3.Connection, snap: Snapshot, *,
                    physical_version: Optional[int], evidence_no: str, camera: str,
                    complete: bool = True, region_ok: bool = True,
                    same_revision: bool = True, now: Optional[datetime] = None) -> dict:
    """存盘点快照：带机位、时间、商品、单位、区域有效性、拍摄前 physical_version 和取证号。"""
    conn.execute(_SNAPSHOTS)
    ts = (now or datetime.now()).isoformat()
    conn.execute(
        "INSERT INTO stock_snapshots(sku,unit,visible,camera,evidence_no,physical_version,"
        "complete,region_ok,same_revision,ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (snap.sku, snap.unit, snap.visible, camera, evidence_no, physical_version,
         int(complete), int(region_ok), int(same_revision), ts))
    return {"sku": snap.sku, "physical_version": physical_version,
            "evidence_no": evidence_no, "ts": ts}


def latest_snapshot(conn: sqlite3.Connection, sku: str) -> Optional[dict]:
    """取某 SKU 最新一条快照（含机位/版本/取证号/完整性）；无快照返回 None。"""
    conn.execute(_SNAPSHOTS)
    row = conn.execute(
        "SELECT * FROM stock_snapshots WHERE sku=? ORDER BY id DESC LIMIT 1", (sku,)).fetchone()
    return dict(row) if row is not None else None


def is_expired(ts: str, *, now: Optional[datetime] = None,
               ttl_minutes: int = DEFAULT_TTL_MINUTES) -> tuple:
    """快照过期检查。返回 (expired, future)；未来时间戳也拒绝（视作过期）。"""
    now = now or datetime.now()
    try:
        snap_time = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return True, False  # 无法解析 → 视作过期
    if snap_time.tzinfo is None:
        now = now.replace(tzinfo=None)
    if snap_time > now:
        return True, True   # 未来时间戳 → 拒绝
    return (now - snap_time) > timedelta(minutes=ttl_minutes), False


def expected_visible_on_shelf(actual: int, pending_dispatch: int) -> int:
    """复核：架上应见数 = 实有 − 待发（待发已占用不重复扣减；在途不计实有）。

    actual/pending_dispatch 须为整数；未知（None/非整数）拒绝计算——未知不等同零、不承诺。
    """
    if type(actual) is not int or type(pending_dispatch) is not int:
        raise ValueError("实有与待发须为整数（未知不可计算）")
    return actual - pending_dispatch