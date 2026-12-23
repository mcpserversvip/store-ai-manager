#!/usr/bin/env python3
"""J01：本地订单核对与确认入口（店员人工使用，非模型写接口）。

持久实验库（--db 显式路径；缺库报错，不回落演示或默认库，接口与真值 §1）。
list 列当前订单；show 看单笔详情；edit 改数量或单位（绑单号＋当前版本，仅草稿）；
confirm 确认（绑单号＋当前版本＋可信操作员，须本人当场核对；重复点击幂等）；
cancel 取消（已拣须先核归位）。
模糊输入（「好」/单号不明）一律拒绝；旧版、跨库均拒绝。--help 给出可复现命令。
确认逻辑只供本地人工，不向模型暴露写接口（模型侧 J02 只起草、不确认）。
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import reservations
from src.reservations import ReservationError

_FIELDS = ("order_ref", "sku", "qty", "unit", "channel", "delivery", "state", "version", "picked_qty")
_RISK = {"draft": "待本人当场核对", "confirmed": "已确认/已占货", "cancelled": "已取消"}


class OrderError(RuntimeError):
    """订单不存在/状态不符/版本过期等业务拒绝。"""


def _connect(db_path):
    p = Path(db_path)
    if not p.exists():
        sys.exit("库不存在，请先初始化（缺库不回落默认库）")
    conn = sqlite3.connect(p, timeout=10, isolation_level=None)  # autocommit：confirm 走 BEGIN IMMEDIATE 防超卖
    conn.row_factory = sqlite3.Row
    return conn


def _get(conn, order_ref):
    row = conn.execute("SELECT * FROM reservations WHERE order_ref=?", (order_ref,)).fetchone()
    if row is None:
        raise OrderError(f"单号不明（本库无此订单，跨库不认）：{order_ref}")
    return row


def _view(row):
    risk = _RISK.get(row["state"], row["state"])
    if row["state"] == "confirmed" and row["picked_qty"] > 0:
        risk += "；已拣待交付"
    out = {k: row[k] for k in _FIELDS}
    out["risk"] = risk
    return out


def list_orders(conn):
    rows = conn.execute("SELECT * FROM reservations ORDER BY id").fetchall()
    return {"cmd": "list", "count": len(rows), "reservations": [_view(r) for r in rows]}


def show_order(conn, order_ref):
    return {"cmd": "show", "reservation": _view(_get(conn, order_ref))}


def edit_order(conn, order_ref, *, version, operator, qty=None, unit=None):
    row = _get(conn, order_ref)
    if row["state"] != "draft":
        raise OrderError("仅草稿可改；已确认/已取消订单请走本地复核")
    if row["version"] != version:
        raise OrderError(f"旧版本拒绝：当前版本 {row['version']}，传入 {version}")
    reservations.draft_reservation(conn, order_ref, row["sku"],
                                   qty if qty is not None else row["qty"],
                                   unit or row["unit"],
                                   channel=row["channel"], delivery=row["delivery"], operator=operator)
    return {"cmd": "edit", "reservation": _view(_get(conn, order_ref))}


def confirm_order(conn, order_ref, *, version, operator):
    _get(conn, order_ref)  # 单号不明拒绝
    idem = f"{order_ref}:v{version}"  # 确定性幂等键：重复点击（同单号＋版本）幂等无变化
    try:
        result = reservations.confirm_reservation(conn, order_ref, version=version,
                                                  idempotency_key=idem, operator=operator)
    except ReservationError as exc:
        raise OrderError(f"确认拒绝：{exc}")
    result["cmd"] = "confirm"
    return result


def cancel_order(conn, order_ref, *, operator, returned_to_shelf=False):
    try:
        result = reservations.cancel_reservation(conn, order_ref, operator=operator,
                                                 returned_to_shelf=returned_to_shelf)
    except ReservationError as exc:
        raise OrderError(f"取消拒绝：{exc}")
    result["cmd"] = "cancel"
    return result


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：python3 scripts/review_order.py --db /tmp/stock.db list\n"
               "      python3 scripts/review_order.py --db /tmp/stock.db edit P03 --qty 1 --version 1 --operator 店员甲\n"
               "      python3 scripts/review_order.py --db /tmp/stock.db confirm P03 --version 2 --operator 店员甲")
    parser.add_argument("--db", required=True, help="持久实验库路径（显式，不回落默认库）")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("list", help="列出当前订单（草稿/已确认/已取消）").set_defaults(fn=lambda c, a: list_orders(c))

    p = sub.add_parser("show", help="查看单笔订单详情")
    p.add_argument("order_ref")
    p.set_defaults(fn=lambda c, a: show_order(c, a.order_ref))

    p = sub.add_parser("edit", help="改数量或单位（绑单号＋当前版本，仅草稿）")
    p.add_argument("order_ref")
    p.add_argument("--qty", type=int, default=None)
    p.add_argument("--unit", default=None)
    p.add_argument("--version", required=True, type=int, help="当前版本号（show 可查）")
    p.add_argument("--operator", required=True, help="可信操作员（店员）")
    p.set_defaults(fn=lambda c, a: edit_order(c, a.order_ref, version=a.version,
                                              operator=a.operator, qty=a.qty, unit=a.unit))

    p = sub.add_parser("confirm", help="确认预留（绑单号＋当前版本＋操作员，须本人当场核对）")
    p.add_argument("order_ref")
    p.add_argument("--version", required=True, type=int, help="当前版本号（show 可查）")
    p.add_argument("--operator", required=True, help="可信操作员（店员）")
    p.set_defaults(fn=lambda c, a: confirm_order(c, a.order_ref, version=a.version, operator=a.operator))

    p = sub.add_parser("cancel", help="取消预留（已拣须先核归位）")
    p.add_argument("order_ref")
    p.add_argument("--operator", required=True)
    p.add_argument("--returned-to-shelf", action="store_true", help="已拣部分已核实归位")
    p.set_defaults(fn=lambda c, a: cancel_order(c, a.order_ref, operator=a.operator,
                                                returned_to_shelf=a.returned_to_shelf))

    args = parser.parse_args()
    conn = _connect(args.db)
    try:
        result = args.fn(conn, args)
    except (OrderError, ReservationError, ValueError) as exc:
        sys.exit(str(exc))
    except sqlite3.OperationalError as exc:
        sys.exit(f"数据库操作失败（库未初始化或损坏）：{exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()