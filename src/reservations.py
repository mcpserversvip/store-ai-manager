"""W02：预留与取消的原子操作。

契约（接口与真值 §5/§6）：
- draft_reservation / confirm_reservation / cancel_reservation；reservations 以本地稳定订单行标识（order_ref），渠道仅作关联。
- 确认引用库标识、订单、当前草稿版、操作幂等键及可信操作员；短写事务内复查草稿版、盘点、可售和已执行键，再写入。
- 可售 = 实有 − 确认未交付的全部预留；占用只算确认未交付部分。
- 草稿可改版（version+1）；旧版确认、并发超卖、同号异量均拒绝；跨日补单不重新生成业务身份。
- 取消已拣部分先核归位；失败事务无残留预留；相同品名数量不自动合并。
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from src import stock

# 状态：draft 草稿（不占货）/ confirmed 确认（占货）/ cancelled 取消（释放）
_STATES = ("draft", "confirmed", "cancelled")

_RESV = """
CREATE TABLE IF NOT EXISTS reservations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_ref TEXT NOT NULL UNIQUE,
  sku TEXT NOT NULL,
  qty INTEGER NOT NULL,
  unit TEXT NOT NULL,
  channel TEXT NOT NULL DEFAULT '',
  delivery TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL CHECK(state IN ('draft','confirmed','cancelled')),
  version INTEGER NOT NULL DEFAULT 1,
  idempotency_key TEXT,
  operator TEXT,
  picked_qty INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now','localtime')),
  updated_at TEXT DEFAULT (datetime('now','localtime'))
)
"""


class ReservationError(RuntimeError):
    """业务违规（旧版/可售不足/同号异量/已取消/未核归位）；调用方据此拒绝，不留残留。"""


def _check_qty(qty) -> None:
    if type(qty) is bool or type(qty) is not int or qty <= 0:
        raise ReservationError("预留数量须为正整数箱（相同品名数量不自动合并）")


def _row(conn: sqlite3.Connection, order_ref: str) -> Optional[dict]:
    r = conn.execute("SELECT * FROM reservations WHERE order_ref=?", (order_ref,)).fetchone()
    return dict(r) if r is not None else None


def _out(row: dict, *, revised: bool = False, idempotent: bool = False) -> dict:
    return {"order_ref": row["order_ref"], "sku": row["sku"], "qty": row["qty"],
            "unit": row["unit"], "channel": row["channel"], "state": row["state"],
            "version": row["version"], "revised": revised, "idempotent": idempotent}


def draft_reservation(conn: sqlite3.Connection, order_ref: str, sku: str, qty: int, unit: str,
                      *, channel: str = "", delivery: str = "", operator: str = "") -> dict:
    """草稿预留：order_ref 本地稳定跨渠道；草稿可改版（version+1），不占货。"""
    if not order_ref or not isinstance(order_ref, str):
        raise ReservationError("订单行标识（order_ref）不能为空")
    _check_qty(qty)
    conn.execute(_RESV)
    row = _row(conn, order_ref)
    if row is not None:
        if row["state"] == "confirmed":
            if row["qty"] == qty and row["sku"] == sku:
                return _out(row, idempotent=True)          # 同号同量重放：无变化
            raise ReservationError("同号异量：已确认订单不可改，请走本地复核")
        if row["state"] == "cancelled":
            raise ReservationError("已取消订单不可重draft（跨日补单不重新生成业务身份）")
        conn.execute(
            "UPDATE reservations SET sku=?,qty=?,unit=?,channel=?,delivery=?,operator=?,"
            "version=version+1,updated_at=datetime('now','localtime') WHERE order_ref=?",
            (sku, qty, unit, channel, delivery, operator, order_ref))
        return _out(_row(conn, order_ref), revised=True)
    conn.execute(
        "INSERT INTO reservations(order_ref,sku,qty,unit,channel,delivery,state,version,operator) "
        "VALUES(?,?,?,?,?,?,'draft',1,?)",
        (order_ref, sku, qty, unit, channel, delivery, operator))
    return _out(_row(conn, order_ref))


def sellable(conn: sqlite3.Connection, sku: str, *, store_id: str = "default") -> Optional[int]:
    """可售 = 实有 − 确认未交付的全部预留；无期初（无当前盘点）返回 None，不承诺。"""
    conn.execute(_RESV)
    st = stock.stock_status(conn, sku, store_id=store_id)
    if not st["has_opening"]:
        return None
    reserved = conn.execute(
        "SELECT COALESCE(SUM(qty),0) AS q FROM reservations WHERE sku=? AND state='confirmed'",
        (sku,)).fetchone()["q"]
    return st["on_hand"] - reserved


def confirm_reservation(conn: sqlite3.Connection, order_ref: str, *, version: int,
                        idempotency_key: str, operator: str,
                        store_id: str = "default") -> dict:
    """确认预留：短写事务内复查草稿版、盘点、可售和已执行键，再占货。

    连接须为 autocommit 模式（sqlite3 isolation_level=None）——本函数自管 BEGIN IMMEDIATE
    短写事务（写锁先于可售复查，防并发超卖）；失败事务 ROLLBACK，无残留预留。
    """
    if not idempotency_key or not isinstance(idempotency_key, str):
        raise ReservationError("操作幂等键不能为空")
    conn.execute(_RESV)
    conn.execute("BEGIN IMMEDIATE")  # 写锁：并发抢占串行化，防超卖
    try:
        row = _row(conn, order_ref)
        if row is None:
            raise ReservationError(f"订单不存在：{order_ref}")
        if row["state"] == "confirmed":
            if row["idempotency_key"] == idempotency_key:
                conn.execute("COMMIT")
                return _out(row, idempotent=True)          # 断线重试/同号重放：无变化
            raise ReservationError("同单号不同幂等键重复确认，要求复核")
        if row["state"] == "cancelled":
            raise ReservationError("已取消订单不可确认（取消后迟到回调拒绝）")
        # draft：复查版本、盘点、可售
        if row["version"] != version:
            raise ReservationError(f"旧草稿确认拒绝：当前版本 {row['version']}，传入 {version}")
        avail = sellable(conn, row["sku"], store_id=store_id)
        if avail is None:
            raise ReservationError("无当前盘点（无期初），不承诺可售")
        if avail < row["qty"]:
            raise ReservationError(f"可售不足：可售 {avail} < 预留 {row['qty']}（并发超卖拒绝）")
        conn.execute(
            "UPDATE reservations SET state='confirmed',idempotency_key=?,operator=?,"
            "updated_at=datetime('now','localtime') WHERE order_ref=? AND version=?",
            (idempotency_key, operator, order_ref, version))
        conn.execute("COMMIT")
        return _out(_row(conn, order_ref))
    except BaseException:
        conn.execute("ROLLBACK")  # 失败事务无残留预留
        raise


def cancel_reservation(conn: sqlite3.Connection, order_ref: str, *, operator: str,
                       returned_to_shelf: bool = False) -> dict:
    """取消预留：释放未拣数量；已拣部分须先核实归位。"""
    conn.execute(_RESV)
    row = _row(conn, order_ref)
    if row is None:
        raise ReservationError(f"订单不存在：{order_ref}")
    if row["state"] == "cancelled":
        return _out(row, idempotent=True)
    if row["state"] == "confirmed" and row["picked_qty"] > 0 and not returned_to_shelf:
        raise ReservationError("已拣部分须先核实归位才能取消")
    conn.execute(
        "UPDATE reservations SET state='cancelled',operator=?,"
        "updated_at=datetime('now','localtime') WHERE order_ref=?",
        (operator, order_ref))
    return _out(_row(conn, order_ref))