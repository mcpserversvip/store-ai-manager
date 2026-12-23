"""X01：打包与交接分账（拣货、归位、交物流、销售凭证关联、退货）。

契约（X01 卡 + 接口与真值 §5/§6 + docs/examples/replay_stall.py）：
- 稳定交接单行键（handover_key）幂等去重：同键同内容重复调用无变化，同键异内容拒绝。
- pick（拣货/打包）：将已确认预留标为已拣待发（更新 reservations.picked_qty），不扣实有；
  货架 = 实有 − 待发；待发已占用，不重复扣减可售。
- return_to_shelf（归位）：将已拣未交付货品核实归位（清零 picked_qty），归位后才可取消预留；
  未归位时直接取消已拣货一律拒绝。
- deliver（交物流）：单写事务（BEGIN IMMEDIATE）内原子扣实物（stock.record_move delivery）并释放预留，
  绝不自动核准销售（销售核准经 receipt_flow 独立处理）。
- link_receipt（销售凭证关联）：将已交接单行关联到销售凭证（doc_no / ledger_entry_id），不扣实物；
  补拍或重复核准纸单不二次扣货。
- record_return（退货路径）：已交付订单不可直接归位或取消，须走明确退货路径并登记实收归库。
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from src import reservations, stock

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fulfilments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  handover_key TEXT NOT NULL UNIQUE,
  order_ref TEXT NOT NULL UNIQUE,
  store_id TEXT NOT NULL DEFAULT 'default',
  sku TEXT NOT NULL,
  qty INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('picked','returned','delivered')),
  operator TEXT NOT NULL,
  stock_action_id TEXT,
  receipt_doc_no TEXT,
  receipt_entry_id INTEGER,
  created_at TEXT DEFAULT (datetime('now','localtime')),
  updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS fulfilment_returns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  return_key TEXT NOT NULL UNIQUE,
  handover_key TEXT NOT NULL REFERENCES fulfilments(handover_key),
  order_ref TEXT NOT NULL,
  store_id TEXT NOT NULL DEFAULT 'default',
  sku TEXT NOT NULL,
  qty INTEGER NOT NULL,
  reason TEXT NOT NULL,
  operator TEXT NOT NULL,
  stock_action_id TEXT NOT NULL,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
"""


class FulfilmentError(RuntimeError):
    """打包/归位/交接/关联/退货业务违规；事务回滚，不留半状态。"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.execute(reservations._RESV)
    conn.execute(stock._MOVES)


def _check_text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FulfilmentError(f"{label}不能为空")
    return value.strip()


def _check_qty(qty) -> int:
    if type(qty) is bool or type(qty) is not int or qty <= 0:
        raise FulfilmentError("数量须为正整数箱")
    return qty


def _get_by_key(conn: sqlite3.Connection, handover_key: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM fulfilments WHERE handover_key=?", (handover_key,)).fetchone()
    return dict(row) if row is not None else None


def _get_by_order(conn: sqlite3.Connection, order_ref: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM fulfilments WHERE order_ref=?", (order_ref,)).fetchone()
    return dict(row) if row is not None else None


def _out(row: dict, *, idempotent: bool = False) -> dict:
    return {
        "handover_key": row["handover_key"],
        "order_ref": row["order_ref"],
        "store_id": row["store_id"],
        "sku": row["sku"],
        "qty": row["qty"],
        "state": row["state"],
        "operator": row["operator"],
        "stock_action_id": row["stock_action_id"],
        "receipt_doc_no": row["receipt_doc_no"],
        "receipt_entry_id": row["receipt_entry_id"],
        "idempotent": idempotent,
    }


def pick(conn: sqlite3.Connection, handover_key: str, order_ref: str, qty: int, *,
         operator: str, store_id: str = "default") -> dict:
    """拣货/打包：把已确认预留整单拣至待发区。货架减、待发增、实有不变、可售不重复扣减。"""
    handover_key = _check_text(handover_key, "交接单行键（handover_key）")
    order_ref = _check_text(order_ref, "订单号（order_ref）")
    operator = _check_text(operator, "操作员")
    qty = _check_qty(qty)
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _get_by_key(conn, handover_key)
        if existing is not None:
            if (existing["order_ref"] == order_ref and existing["qty"] == qty
                    and existing["store_id"] == store_id):
                if existing["state"] == "picked":
                    conn.execute("COMMIT")
                    return _out(existing, idempotent=True)
                raise FulfilmentError(f"交接单行已处于 {existing['state']} 状态，不可重复拣货")
            raise FulfilmentError("同交接单行键内容冲突，拒绝覆盖")

        by_order = _get_by_order(conn, order_ref)
        if by_order is not None:
            if by_order["state"] == "returned":
                # 已归位但未取消的订单，若需重新拣货须以新键更新原行？不：保持单行键稳定，拒绝换键复用
                raise FulfilmentError(f"订单 {order_ref} 已关联交接键 {by_order['handover_key']}，请核对后操作")
            raise FulfilmentError(f"订单 {order_ref} 已存在交接记录（状态 {by_order['state']}），禁止重复拣货")

        resv = conn.execute("SELECT * FROM reservations WHERE order_ref=?", (order_ref,)).fetchone()
        if resv is None:
            raise FulfilmentError(f"预留订单不存在：{order_ref}")
        if resv["state"] != "confirmed":
            raise FulfilmentError(f"仅已确认预留可拣货，当前状态：{resv['state']}")
        if resv["qty"] != qty:
            raise FulfilmentError(f"拣货数量 {qty} 与已确认预留数量 {resv['qty']} 不一致")
        if resv["picked_qty"] != 0:
            raise FulfilmentError(f"订单已存在已拣数量 {resv['picked_qty']}，请先复核")

        # 校验当前货架余量充足（实有 − 已待发 >= 本次拣货量）
        st = stock.stock_status(conn, resv["sku"], store_id=store_id)
        if not st["has_opening"]:
            raise FulfilmentError("无期初盘点，禁止拣货")
        waiting = conn.execute(
            "SELECT COALESCE(SUM(qty),0) AS q FROM fulfilments "
            "WHERE store_id=? AND sku=? AND state='picked'", (store_id, resv["sku"])
        ).fetchone()["q"]
        if st["on_hand"] - waiting < qty:
            raise FulfilmentError(f"货架余量不足：货架 {st['on_hand'] - waiting} < 拣货 {qty}")

        conn.execute(
            "UPDATE reservations SET picked_qty=?, updated_at=datetime('now','localtime') "
            "WHERE order_ref=?", (qty, order_ref))
        conn.execute(
            "INSERT INTO fulfilments(handover_key, order_ref, store_id, sku, qty, state, operator) "
            "VALUES(?,?,?,?,?,'picked',?)",
            (handover_key, order_ref, store_id, resv["sku"], qty, operator))
        conn.execute("COMMIT")
        return _out(_get_by_key(conn, handover_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def return_to_shelf(conn: sqlite3.Connection, handover_key: str, *, operator: str) -> dict:
    """已拣未交付货品核实归位：待发回货架，清零 picked_qty，随后允许取消预留。"""
    handover_key = _check_text(handover_key, "交接单行键（handover_key）")
    operator = _check_text(operator, "操作员")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get_by_key(conn, handover_key)
        if row is None:
            raise FulfilmentError(f"交接单行不存在：{handover_key}")
        if row["state"] == "returned":
            conn.execute("COMMIT")
            return _out(row, idempotent=True)
        if row["state"] == "delivered":
            raise FulfilmentError("订单已交付物流，不能直接归位或取消，请走明确退货路径（record_return）")

        conn.execute(
            "UPDATE reservations SET picked_qty=0, updated_at=datetime('now','localtime') "
            "WHERE order_ref=?", (row["order_ref"],))
        conn.execute(
            "UPDATE fulfilments SET state='returned', operator=?, "
            "updated_at=datetime('now','localtime') WHERE handover_key=?",
            (operator, handover_key))
        conn.execute("COMMIT")
        return _out(_get_by_key(conn, handover_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def cancel_order_checked(conn: sqlite3.Connection, order_ref: str, *, operator: str) -> dict:
    """结合交接状态的安全取消：未归位禁止取消已拣货；已交付禁止直接取消，须走退货路径。"""
    order_ref = _check_text(order_ref, "订单号（order_ref）")
    operator = _check_text(operator, "操作员")
    ensure_schema(conn)
    row = _get_by_order(conn, order_ref)
    if row is not None:
        if row["state"] == "picked":
            raise FulfilmentError("已拣货未归位，禁止直接取消，请先执行 return_to_shelf 核实归位")
        if row["state"] == "delivered":
            raise FulfilmentError("已交付订单禁止直接取消，请走明确退货路径（record_return）")
    try:
        return reservations.cancel_reservation(conn, order_ref, operator=operator,
                                               returned_to_shelf=False)
    except reservations.ReservationError as exc:
        raise FulfilmentError(str(exc)) from exc


def deliver(conn: sqlite3.Connection, handover_key: str, *, operator: str,
            qty: Optional[int] = None) -> dict:
    """交物流：短写事务内原子扣实物并释放预留；销售核准独立处理，此处绝不改销售账。

    幂等：同交接单行键（及同数量）重复交付返回原记录且不二次扣货；同键异量拒绝。
    """
    handover_key = _check_text(handover_key, "交接单行键（handover_key）")
    operator = _check_text(operator, "操作员")
    if qty is not None:
        qty = _check_qty(qty)
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get_by_key(conn, handover_key)
        if row is None:
            raise FulfilmentError(f"交接单行不存在，请先拣货：{handover_key}")
        if qty is not None and qty != row["qty"]:
            raise FulfilmentError(f"交付数量 {qty} 与交接单行数量 {row['qty']} 不一致")
        if row["state"] == "delivered":
            conn.execute("COMMIT")
            return _out(row, idempotent=True)
        if row["state"] != "picked":
            raise FulfilmentError(f"当前状态 {row['state']} 不可交付（须处于已拣 picked 状态）")

        resv = conn.execute("SELECT * FROM reservations WHERE order_ref=?",
                            (row["order_ref"],)).fetchone()
        if resv is None or resv["state"] != "confirmed" or resv["picked_qty"] != row["qty"]:
            raise FulfilmentError("预留状态或已拣数量异常，拒绝交付，请复核")

        action_id = f"handover:{handover_key}"
        try:
            stock.record_move(conn, action_id, row["sku"], row["qty"], "delivery",
                              row["order_ref"], store_id=row["store_id"])
        except stock.StockError as exc:
            raise FulfilmentError(f"实物扣减失败：{exc}") from exc

        # 释放预留占用（保持 W02 reservations CHECK 约束与 sellable 口径一致：已留归 0）
        conn.execute(
            "UPDATE reservations SET state='cancelled', picked_qty=0, operator=?, "
            "updated_at=datetime('now','localtime') WHERE order_ref=?",
            (operator, row["order_ref"]))
        conn.execute(
            "UPDATE fulfilments SET state='delivered', operator=?, stock_action_id=?, "
            "updated_at=datetime('now','localtime') WHERE handover_key=?",
            (operator, action_id, handover_key))
        conn.execute("COMMIT")
        return _out(_get_by_key(conn, handover_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def link_receipt(conn: sqlite3.Connection, handover_key: str, *,
                 doc_no: str, entry_id: Optional[int] = None) -> dict:
    """关联销售凭证（只建关联，绝不扣实物、绝不自动核准销售）。"""
    handover_key = _check_text(handover_key, "交接单行键（handover_key）")
    doc_no = _check_text(doc_no, "销售单号（doc_no）")
    if entry_id is not None and (type(entry_id) is bool or type(entry_id) is not int or entry_id <= 0):
        raise FulfilmentError("销售行号（entry_id）须为正整数")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get_by_key(conn, handover_key)
        if row is None:
            raise FulfilmentError(f"交接单行不存在：{handover_key}")
        if row["state"] != "delivered":
            raise FulfilmentError(f"仅已交付单行可关联销售凭证，当前状态：{row['state']}")
        if row["receipt_doc_no"] is not None:
            if row["receipt_doc_no"] == doc_no and (entry_id is None or row["receipt_entry_id"] == entry_id):
                conn.execute("COMMIT")
                return _out(row, idempotent=True)
            raise FulfilmentError(f"交接单行已关联凭证 {row['receipt_doc_no']}，拒绝改绑为 {doc_no}")
        conn.execute(
            "UPDATE fulfilments SET receipt_doc_no=?, receipt_entry_id=?, "
            "updated_at=datetime('now','localtime') WHERE handover_key=?",
            (doc_no, entry_id, handover_key))
        conn.execute("COMMIT")
        return _out(_get_by_key(conn, handover_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def record_return(conn: sqlite3.Connection, return_key: str, handover_key: str, qty: int, *,
                  operator: str, reason: str) -> dict:
    """已交付订单的明确退货路径：按退货键幂等登记退货入库，不篡改历史交付记录。"""
    return_key = _check_text(return_key, "退货键（return_key）")
    handover_key = _check_text(handover_key, "交接单行键（handover_key）")
    operator = _check_text(operator, "操作员")
    reason = _check_text(reason, "退货原因")
    qty = _check_qty(qty)
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM fulfilment_returns WHERE return_key=?", (return_key,)).fetchone()
        if existing is not None:
            if existing["handover_key"] == handover_key and existing["qty"] == qty:
                conn.execute("COMMIT")
                return {**dict(existing), "idempotent": True}
            raise FulfilmentError("同退货键内容冲突，拒绝覆盖")

        row = _get_by_key(conn, handover_key)
        if row is None:
            raise FulfilmentError(f"交接单行不存在：{handover_key}")
        if row["state"] != "delivered":
            raise FulfilmentError(f"仅已交付订单走退货路径，当前状态：{row['state']}")
        already = conn.execute(
            "SELECT COALESCE(SUM(qty),0) AS q FROM fulfilment_returns WHERE handover_key=?",
            (handover_key,)).fetchone()["q"]
        if already + qty > row["qty"]:
            raise FulfilmentError(f"退货数量超限：已退 {already} + 本次 {qty} > 原交付 {row['qty']}")

        action_id = f"return:{return_key}"
        try:
            stock.record_move(conn, action_id, row["sku"], qty, "receipt",
                              f"RET:{row['order_ref']}", batch=return_key, store_id=row["store_id"])
        except stock.StockError as exc:
            raise FulfilmentError(f"退货入库失败：{exc}") from exc

        conn.execute(
            "INSERT INTO fulfilment_returns(return_key, handover_key, order_ref, store_id, sku, qty,"
            " reason, operator, stock_action_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (return_key, handover_key, row["order_ref"], row["store_id"], row["sku"], qty,
             reason, operator, action_id))
        conn.execute("COMMIT")
        saved = dict(conn.execute(
            "SELECT * FROM fulfilment_returns WHERE return_key=?", (return_key,)).fetchone())
        saved["idempotent"] = False
        return saved
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def inventory_view(conn: sqlite3.Connection, sku: str, *, store_id: str = "default") -> dict:
    """按档口口径汇总五项核心数：实有、货架、待发、已留、可售（及实物版本）。"""
    ensure_schema(conn)
    st = stock.stock_status(conn, sku, store_id=store_id)
    waiting = conn.execute(
        "SELECT COALESCE(SUM(qty),0) AS q FROM fulfilments "
        "WHERE store_id=? AND sku=? AND state='picked'", (store_id, sku)
    ).fetchone()["q"]
    reserved = conn.execute(
        "SELECT COALESCE(SUM(qty),0) AS q FROM reservations WHERE sku=? AND state='confirmed'",
        (sku,)).fetchone()["q"]
    avail = reservations.sellable(conn, sku, store_id=store_id)
    shelf = (st["on_hand"] - waiting) if st["has_opening"] else None
    return {
        "sku": sku,
        "store_id": store_id,
        "on_hand": st["on_hand"],
        "shelf": shelf,
        "waiting": waiting,
        "reserved": reserved,
        "sellable": avail,
        "physical_version": st["physical_version"],
    }
