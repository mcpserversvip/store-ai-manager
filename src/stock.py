"""W01：实物变动与可信结存。stock_moves 独立于销售行；实有＝期初＋已签收－已交付。

契约（接口与真值 §5）：
- record_move(conn, action_id, sku, qty, kind, ref)：动作键按店＋动作单号唯一；同键同内容重复忽略、异内容要求复核。
- stock_status(conn, sku)：只读结存；暴露事务内余额读取给 W02（传入同一事务连接即可）。
- 数量为严格正整数箱；盘点允许 0；布尔值无效。期初一次、交付一次、签收按批次。
- 实物变动表 stock_moves 独立于销售行：付款、重拍、日报确认、查数都不经过本模块，故不扣实物。
- 不能从销售额或可见数倒推实有：实有只由 stock_moves 累加。
"""
from __future__ import annotations

import sqlite3

# 期初一次(+)、交付/出库一次(−)、签收按批次(+)、盘点允许 0（W01 只记录，实物版本对账由 M01 处理）
_KINDS = ("opening", "delivery", "receipt", "stocktake")
_DELTA = {"opening": 1, "receipt": 1, "delivery": -1, "stocktake": 0}

_MOVES = """
CREATE TABLE IF NOT EXISTS stock_moves(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  store_id TEXT NOT NULL,
  sku TEXT NOT NULL,
  action_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('opening','delivery','receipt','stocktake')),
  qty INTEGER NOT NULL,
  ref TEXT NOT NULL,
  batch TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE(store_id, action_id)
)
"""


class StockError(RuntimeError):
    """数量/类型/动作键冲突等业务违规；调用方据此拒绝承诺可售。"""


def _check_qty(qty, kind):
    if type(qty) is bool or type(qty) is not int:
        raise StockError("数量须为整数箱（布尔值无效）")
    if kind == "stocktake":
        if qty < 0:
            raise StockError("盘点数量不能为负")
    elif qty <= 0:
        raise StockError("期初/交付/签收数量须为正整数箱（散称另记）")


def record_move(conn: sqlite3.Connection, action_id: str, sku: str, qty, kind: str, ref: str,
                *, batch: str = "", store_id: str = "default") -> dict:
    """登记一笔实物变动。同动作键同内容重复忽略；异内容要求复核（拒绝）。"""
    if kind not in _KINDS:
        raise StockError(f"未知变动类型：{kind}")
    if not action_id or not isinstance(action_id, str):
        raise StockError("动作键（action_id）不能为空")
    if not sku or not ref:
        raise StockError(" sku 与业务单号（ref）不能为空")
    _check_qty(qty, kind)
    conn.execute(_MOVES)
    existing = conn.execute(
        "SELECT sku, qty, kind, ref, batch FROM stock_moves "
        "WHERE store_id=? AND action_id=?", (store_id, action_id)).fetchone()
    if existing is not None:
        same = (existing["sku"], existing["qty"], existing["kind"],
                existing["ref"], existing["batch"]) == (sku, qty, kind, ref, batch)
        if same:
            return {"action_id": action_id, "recorded": False, "duplicate": True}
        raise StockError("同动作键内容不同，要求复核（同号异量拒绝）")
    conn.execute(
        "INSERT INTO stock_moves(store_id, sku, action_id, kind, qty, ref, batch) "
        "VALUES(?,?,?,?,?,?,?)", (store_id, sku, action_id, kind, qty, ref, batch))
    return {"action_id": action_id, "recorded": True, "duplicate": False}


def stock_status(conn: sqlite3.Connection, sku: str, *, store_id: str = "default") -> dict:
    """只读结存：实有＝期初＋已签收－已交付；可售在 W01 等于实有（预留由 W02 扣减）。

    传入 W02 的事务连接即可在事务内读到一致余额（暴露事务内余额读取）。
    负库存（超发）或无期初时 available 置 None——不承诺可售。
    """
    if not sku:
        raise StockError("sku 不能为空")
    conn.execute(_MOVES)
    rows = conn.execute(
        "SELECT kind, qty FROM stock_moves WHERE store_id=? AND sku=?", (store_id, sku)).fetchall()
    has_opening = any(r["kind"] == "opening" for r in rows)
    on_hand = sum(_DELTA[r["kind"]] * r["qty"] for r in rows)
    version = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM stock_moves WHERE store_id=? AND sku=?",
        (store_id, sku)).fetchone()[0]
    available = on_hand if (has_opening and on_hand >= 0) else None
    return {"sku": sku, "store_id": store_id, "on_hand": on_hand,
            "available": available, "has_opening": has_opening, "physical_version": version}