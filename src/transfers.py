"""X02：冻库调货分批签收（草稿/已确认安排/已发出/部分到达/到齐、按单与批次组合去重、未结单查重与防叠加）。

契约（X02 卡 + 接口与真值 §5/§6 + docs/examples/replay_stall.py）：
- 状态机：draft → confirmed → dispatched → partial → completed（单向推进，不可跳过发货直接签收）。
- 调货业务单号（transfer_ref，如 T01）独立存 transfers 表，与拍摄任务表 jobs 完全分离。
- 调出（dispatch）：只增加在途（in_transit），绝不提前增加现货（on_hand）。
- 分批签收（receive_batch）：按 (transfer_ref, batch) 组合唯一去重——同单同批同量幂等忽略，
  同单同批异量拒绝；超收拒绝；无发货记录（不存在或未发出）拒绝；单写事务（BEGIN IMMEDIATE）内
  同步写入 transfer_receipts、更新 transfers 状态（partial/completed）并调用 stock.record_move(..., 'receipt')。
- 查询未结单后再建议（suggest_restock）：先查 open_transfers，存在未结调货单时传入 request_open=True
  给 reconcile.decide，阻止重复派单；客户缺口（customer_shortfall）与日常补货建议严格分列、禁止相加。
- 外部通知回执核验（record_notification）：无经核验的真实回执绝不能标记已通知（notified=True）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from typing import Optional

from src import reconcile, stock

_STATES = ("draft", "confirmed", "dispatched", "partial", "completed")
_OPEN_STATES = ("confirmed", "dispatched", "partial")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transfers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  transfer_ref TEXT NOT NULL UNIQUE,
  store_id TEXT NOT NULL DEFAULT 'default',
  sku TEXT NOT NULL,
  qty INTEGER NOT NULL,
  received_qty INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL CHECK(state IN ('draft','confirmed','dispatched','partial','completed')),
  operator TEXT NOT NULL,
  notified INTEGER NOT NULL DEFAULT 0,
  notify_receipt_id TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime')),
  updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS transfer_receipts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  transfer_ref TEXT NOT NULL REFERENCES transfers(transfer_ref),
  batch TEXT NOT NULL,
  store_id TEXT NOT NULL DEFAULT 'default',
  sku TEXT NOT NULL,
  qty INTEGER NOT NULL,
  operator TEXT NOT NULL,
  stock_action_id TEXT NOT NULL,
  created_at TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE(transfer_ref, batch)
);
"""


class TransferError(RuntimeError):
    """调货状态/批次冲突/超收/无发货/缺口叠加/虚假回执等业务违规；事务回滚无残留。"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.execute(stock._MOVES)


def _check_text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TransferError(f"{label}不能为空")
    return value.strip()


def _check_qty(qty, label: str = "数量") -> int:
    if type(qty) is bool or type(qty) is not int or qty <= 0:
        raise TransferError(f"{label}须为正整数箱")
    return qty


def _get(conn: sqlite3.Connection, transfer_ref: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM transfers WHERE transfer_ref=?", (transfer_ref,)).fetchone()
    return dict(row) if row is not None else None


def _out(row: dict, *, idempotent: bool = False) -> dict:
    in_transit = (row["qty"] - row["received_qty"]) if row["state"] in ("dispatched", "partial") else 0
    return {
        "transfer_ref": row["transfer_ref"],
        "store_id": row["store_id"],
        "sku": row["sku"],
        "qty": row["qty"],
        "received_qty": row["received_qty"],
        "in_transit": in_transit,
        "state": row["state"],
        "operator": row["operator"],
        "notified": bool(row["notified"]),
        "notify_receipt_id": row["notify_receipt_id"],
        "idempotent": idempotent,
    }


def create_draft(conn: sqlite3.Connection, transfer_ref: str, sku: str, qty: int, *,
                 operator: str, store_id: str = "default") -> dict:
    """建立调货草稿：同号同量同 SKU 幂等；同号异量或异 SKU 拒绝。"""
    transfer_ref = _check_text(transfer_ref, "调货单号（transfer_ref）")
    sku = _check_text(sku, "商品编号（sku）")
    operator = _check_text(operator, "操作员")
    qty = _check_qty(qty, "调货数量")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _get(conn, transfer_ref)
        if existing is not None:
            if (existing["sku"] == sku and existing["qty"] == qty
                    and existing["store_id"] == store_id):
                conn.execute("COMMIT")
                return _out(existing, idempotent=True)
            raise TransferError(f"同调货单号内容冲突（同号异量/异品拒绝）：{transfer_ref}")
        conn.execute(
            "INSERT INTO transfers(transfer_ref, store_id, sku, qty, state, operator) "
            "VALUES(?,?,?,?,'draft',?)",
            (transfer_ref, store_id, sku, qty, operator))
        conn.execute("COMMIT")
        return _out(_get(conn, transfer_ref))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def confirm_transfer(conn: sqlite3.Connection, transfer_ref: str, *, operator: str,
                     qty: Optional[int] = None) -> dict:
    """确认调货安排（draft → confirmed）。不增现货、未发货前不计在途。"""
    transfer_ref = _check_text(transfer_ref, "调货单号（transfer_ref）")
    operator = _check_text(operator, "操作员")
    if qty is not None:
        qty = _check_qty(qty, "确认数量")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get(conn, transfer_ref)
        if row is None:
            raise TransferError(f"调货单不存在：{transfer_ref}")
        if qty is not None and qty != row["qty"]:
            raise TransferError(f"同号异量拒绝：单据数量 {row['qty']}，传入 {qty}")
        if row["state"] == "confirmed":
            conn.execute("COMMIT")
            return _out(row, idempotent=True)
        if row["state"] != "draft":
            raise TransferError(f"仅草稿可确认安排，当前状态：{row['state']}")
        conn.execute(
            "UPDATE transfers SET state='confirmed', operator=?, "
            "updated_at=datetime('now','localtime') WHERE transfer_ref=?",
            (operator, transfer_ref))
        conn.execute("COMMIT")
        return _out(_get(conn, transfer_ref))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def dispatch_transfer(conn: sqlite3.Connection, transfer_ref: str, *, operator: str,
                      qty: Optional[int] = None) -> dict:
    """冻库已发出（confirmed → dispatched）。只记在途（in_transit），绝不增加现货实有。"""
    transfer_ref = _check_text(transfer_ref, "调货单号（transfer_ref）")
    operator = _check_text(operator, "操作员")
    if qty is not None:
        qty = _check_qty(qty, "发出数量")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get(conn, transfer_ref)
        if row is None:
            raise TransferError(f"调货单不存在：{transfer_ref}")
        if qty is not None and qty != row["qty"]:
            raise TransferError(f"同号异量拒绝：单据数量 {row['qty']}，传入 {qty}")
        if row["state"] == "dispatched":
            conn.execute("COMMIT")
            return _out(row, idempotent=True)
        if row["state"] != "confirmed":
            raise TransferError(f"仅已确认安排的调货单可发出，当前状态：{row['state']}")
        conn.execute(
            "UPDATE transfers SET state='dispatched', operator=?, "
            "updated_at=datetime('now','localtime') WHERE transfer_ref=?",
            (operator, transfer_ref))
        conn.execute("COMMIT")
        return _out(_get(conn, transfer_ref))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def receive_batch(conn: sqlite3.Connection, transfer_ref: str, batch: str, qty: int, *,
                  operator: str) -> dict:
    """分批签收（dispatched/partial → partial/completed）。

    按 (transfer_ref, batch) 组合去重：同单同批同量幂等忽略，异量拒绝；
    无发货记录（不存在/draft/confirmed）拒绝；超收拒绝；单写事务内同步入账 stock_moves(receipt)。
    """
    transfer_ref = _check_text(transfer_ref, "调货单号（transfer_ref）")
    batch = _check_text(batch, "收货批次号（batch）")
    operator = _check_text(operator, "操作员")
    qty = _check_qty(qty, "签收数量")
    ensure_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get(conn, transfer_ref)
        if row is None:
            raise TransferError(f"无发货记录（调货单不存在）：{transfer_ref}")

        existing = conn.execute(
            "SELECT * FROM transfer_receipts WHERE transfer_ref=? AND batch=?",
            (transfer_ref, batch)).fetchone()
        if existing is not None:
            if existing["qty"] == qty:
                conn.execute("COMMIT")
                return {**_out(row, idempotent=True), "batch": batch, "batch_qty": qty}
            raise TransferError(
                f"同单同批次数量冲突（同号异量拒绝）：{transfer_ref}/{batch} "
                f"已收 {existing['qty']}，传入 {qty}")

        if row["state"] in ("draft", "confirmed"):
            raise TransferError(f"无发货记录（当前状态 {row['state']}，尚未发出），禁止签收")
        if row["state"] == "completed":
            raise TransferError(f"调货单 {transfer_ref} 已到齐，禁止超收")

        new_received = row["received_qty"] + qty
        if new_received > row["qty"]:
            raise TransferError(
                f"超收拦截：{transfer_ref} 计划 {row['qty']}，已收 {row['received_qty']}，"
                f"本次 {qty} 超出余量 {row['qty'] - row['received_qty']}")

        action_id = f"transfer:{transfer_ref}:batch:{batch}"
        try:
            stock.record_move(conn, action_id, row["sku"], qty, "receipt",
                              transfer_ref, batch=batch, store_id=row["store_id"])
        except stock.StockError as exc:
            raise TransferError(f"实物签收入库失败：{exc}") from exc

        next_state = "completed" if new_received == row["qty"] else "partial"
        conn.execute(
            "INSERT INTO transfer_receipts(transfer_ref, batch, store_id, sku, qty, operator, stock_action_id) "
            "VALUES(?,?,?,?,?,?,?)",
            (transfer_ref, batch, row["store_id"], row["sku"], qty, operator, action_id))
        conn.execute(
            "UPDATE transfers SET received_qty=?, state=?, operator=?, "
            "updated_at=datetime('now','localtime') WHERE transfer_ref=?",
            (new_received, next_state, operator, transfer_ref))
        conn.execute("COMMIT")
        updated = _get(conn, transfer_ref)
        return {**_out(updated, idempotent=False), "batch": batch, "batch_qty": qty,
                "stock_action_id": action_id}
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def record_notification(conn: sqlite3.Connection, transfer_ref: str, receipt) -> dict:
    """登记外部通知真实回执：无真实有效回执严禁标记已通知。"""
    transfer_ref = _check_text(transfer_ref, "调货单号（transfer_ref）")
    ensure_schema(conn)
    if not isinstance(receipt, dict):
        raise TransferError("无真实回执（非字典结构），不能标记已通知")
    receipt_id = receipt.get("receipt_id") or receipt.get("message_id")
    if not isinstance(receipt_id, str) or not receipt_id.strip():
        raise TransferError("回执缺少有效编号（receipt_id/message_id），不能标记已通知")
    ok = receipt.get("ok")
    code = receipt.get("code")
    if ok is not True and not (type(code) is int and code == 0):
        raise TransferError("回执未确认送达成功（需 ok=True 或整数 code=0），不能标记已通知")
    if type(ok) is bool and ok is False:
        raise TransferError("回执状态矛盾（ok=False），不能标记已通知")
    if code is not None and (type(code) is bool or code != 0):
        raise TransferError("回执状态码非零或类型非法，不能标记已通知")

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _get(conn, transfer_ref)
        if row is None:
            raise TransferError(f"调货单不存在：{transfer_ref}")
        if row["notified"] and row["notify_receipt_id"] == receipt_id.strip():
            conn.execute("COMMIT")
            return _out(row, idempotent=True)
        if row["notified"] and row["notify_receipt_id"] != receipt_id.strip():
            raise TransferError(f"调货单已登记回执 {row['notify_receipt_id']}，拒绝覆盖")
        conn.execute(
            "UPDATE transfers SET notified=1, notify_receipt_id=?, "
            "updated_at=datetime('now','localtime') WHERE transfer_ref=?",
            (receipt_id.strip(), transfer_ref))
        conn.execute("COMMIT")
        return _out(_get(conn, transfer_ref))
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def in_transit_qty(conn: sqlite3.Connection, sku: str, *, store_id: str = "default") -> int:
    """汇总某 SKU 当前在途（已发出未到齐）箱数。"""
    ensure_schema(conn)
    return conn.execute(
        "SELECT COALESCE(SUM(qty - received_qty), 0) AS q FROM transfers "
        "WHERE store_id=? AND sku=? AND state IN ('dispatched','partial')",
        (store_id, sku)).fetchone()["q"]


def open_transfers(conn: sqlite3.Connection, sku: str, *, store_id: str = "default") -> list:
    """查询未结调货单（已确认安排 / 已发出 / 部分到达）。"""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT * FROM transfers WHERE store_id=? AND sku=? "
        "AND state IN ('confirmed','dispatched','partial') ORDER BY id",
        (store_id, sku)).fetchall()
    return [_out(dict(r)) for r in rows]


def summary_by_transfer(conn: sqlite3.Connection, transfer_ref: str) -> dict:
    """按调货单与各收货批次汇总明细。"""
    ensure_schema(conn)
    row = _get(conn, transfer_ref)
    if row is None:
        raise TransferError(f"调货单不存在：{transfer_ref}")
    batches = [
        dict(r) for r in conn.execute(
            "SELECT batch, qty, operator, stock_action_id, created_at "
            "FROM transfer_receipts WHERE transfer_ref=? ORDER BY id",
            (transfer_ref,)).fetchall()
    ]
    return {**_out(row), "batches": batches}


def suggest_restock(conn: sqlite3.Connection, snap: reconcile.Snapshot, *,
                    store_id: str = "default", customer_shortfall: int = 0,
                    combine_shortfall: bool = False) -> dict:
    """先查未结调货单再调用 reconcile.decide 给出补货建议；严禁将客户缺口与补货建议相加。"""
    if type(customer_shortfall) is bool or type(customer_shortfall) is not int or customer_shortfall < 0:
        raise TransferError("客户缺口（customer_shortfall）须为非负整数")
    if combine_shortfall:
        raise TransferError("禁止将客户缺口与日常补货建议相加，二者必须分列核对")
    pending_orders = open_transfers(conn, snap.sku, store_id=store_id)
    checked_snap = replace(snap, request_open=(snap.request_open or bool(pending_orders)))
    result = reconcile.decide(checked_snap)
    return {
        **result,
        "open_transfer_refs": [o["transfer_ref"] for o in pending_orders],
        "in_transit": in_transit_qty(conn, snap.sku, store_id=store_id),
        "customer_shortfall": customer_shortfall,
        "shortfall_combined": False,
    }
