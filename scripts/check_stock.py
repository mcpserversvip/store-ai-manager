"""M01 独立库存核对 CLI：init / dispatch / count / status。

持久实验库（--db 显式路径；缺库报错，不回落演示或默认库，接口与真值 §1）。
init/dispatch 登记实物变动（复用 W01 record_move，动作键去重）；
count 记录盘点快照（机位/取证号/拍摄前 physical_version）并走 reconcile.decide 新判断；
status 展示实有、最新快照与当前判断。
替身拍摄用 --visible N；--camera --frame 走真实 VLM（需模型，生产路径）。
旧阈值函数 inventory.restock_suggestions 只留基线，本 CLI 一律走 reconcile.decide。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import reconcile, stock
from src.modules import inventory

_CONFIG = Path(__file__).resolve().parent.parent / "config" / "stall_demo.yaml"
_STORE = "default"


def _cfg() -> dict:
    with open(_CONFIG, encoding="utf-8") as f:
        return yaml.safe_load(f)["stall_demo"]


def _connect(db_path: str, *, require_exists: bool) -> sqlite3.Connection:
    p = Path(db_path)
    if require_exists and not p.exists():
        sys.exit(f"库不存在，请先 init（缺库不回落默认库）：{db_path}")
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    return conn


def _breakdown(conn: sqlite3.Connection, sku: str):
    """查 W01 stock_moves 期初/已签收/已交付（余额＝期初＋已签收−已交付＝实有）。"""
    rows = conn.execute(
        "SELECT kind, SUM(qty) AS q FROM stock_moves WHERE sku=? AND store_id=? GROUP BY kind",
        (sku, _STORE)).fetchall()
    got = {r["kind"]: r["q"] for r in rows}
    return got.get("opening", 0), got.get("receipt", 0), got.get("delivery", 0)


def _snapshot_from(conn: sqlite3.Connection, sku: str, visible, **flags) -> reconcile.Snapshot:
    cfg = _cfg()
    opening, received, delivered = _breakdown(conn, sku)
    st = stock.stock_status(conn, sku, store_id=_STORE)
    return reconcile.Snapshot(
        sku=sku, unit=cfg["unit"], opening=opening, received=received, sold=delivered,
        visible=visible, threshold=cfg["reorder_threshold"], target=cfg["target_stock"],
        physical_version=st["physical_version"], **flags)


def cmd_init(args) -> None:
    cfg = _cfg()
    if args.sku != cfg["sku_id"]:
        sys.exit(f"init 仅限演示商品 {cfg['sku_id']}（收到 {args.sku}）")
    conn = _connect(args.db, require_exists=False)
    r = stock.record_move(conn, f"opening:{args.sku}", args.sku, args.opening, "opening", "INIT")
    conn.commit()
    st = stock.stock_status(conn, args.sku, store_id=_STORE)
    print(json.dumps({"cmd": "init", "duplicate": r["duplicate"], "on_hand": st["on_hand"],
                      "physical_version": st["physical_version"]}, ensure_ascii=False))


def cmd_dispatch(args) -> None:
    cfg = _cfg()
    conn = _connect(args.db, require_exists=True)
    r = stock.record_move(conn, f"dispatch:{args.ref}", cfg["sku_id"], args.qty, "delivery", args.ref)
    conn.commit()
    st = stock.stock_status(conn, cfg["sku_id"], store_id=_STORE)
    print(json.dumps({"cmd": "dispatch", "ref": args.ref, "qty": args.qty,
                      "duplicate": r["duplicate"], "on_hand": st["on_hand"]}, ensure_ascii=False))


def _visible_from_args(args, sku: str, cfg: dict):
    if args.visible is not None:
        return args.visible, (args.camera_pos or "standin")
    if args.camera:
        if not args.frame:
            sys.exit("--camera 需 --frame（真实拍摄图，走 VLM）")
        r = inventory.count_stock(args.frame, {"id": sku, "name": cfg["name"], "unit": cfg["unit"]})
        return r["est_qty"], (args.camera_pos or "camera")
    sys.exit("count 需 --visible N（替身）或 --camera --frame（实拍）")


def cmd_count(args) -> None:
    cfg = _cfg()
    sku = cfg["sku_id"]
    conn = _connect(args.db, require_exists=True)
    visible, camera = _visible_from_args(args, sku, cfg)
    snap = _snapshot_from(conn, sku, visible,
                          pending=args.pending, request_open=args.request_open,
                          region_ok=not args.region_bad, same_revision=not args.old_revision,
                          fresh=not args.stale, sku_ok=not args.wrong_sku)
    rec = reconcile.record_snapshot(conn, snap, physical_version=snap.physical_version,
                                    evidence_no=args.evidence_no or "", camera=camera)
    conn.commit()
    out = reconcile.decide(snap)
    out.update({"cmd": "count", "visible": visible, "camera": camera,
                "evidence_no": rec["evidence_no"], "physical_version": rec["physical_version"],
                "ts": rec["ts"]})
    print(json.dumps(out, ensure_ascii=False))


def cmd_status(args) -> None:
    cfg = _cfg()
    sku = cfg["sku_id"]
    conn = _connect(args.db, require_exists=True)
    st = stock.stock_status(conn, sku, store_id=_STORE)
    latest = reconcile.latest_snapshot(conn, sku)
    visible = latest["visible"] if latest else None
    decision = reconcile.decide(_snapshot_from(conn, sku, visible))
    print(json.dumps({"cmd": "status", "on_hand": st["on_hand"], "available": st["available"],
                      "physical_version": st["physical_version"], "latest_snapshot": latest,
                      "decision": decision}, ensure_ascii=False))


def main() -> None:
    ap = argparse.ArgumentParser(description="M01 库存核对：init/dispatch/count/status")
    ap.add_argument("--db", required=True, help="持久实验库路径（显式，不回落默认库）")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="初始化期初（一次）")
    p.add_argument("--sku", required=True)
    p.add_argument("--opening", required=True, type=int)
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("dispatch", help="登记真实交付（每业务单一次，动作键去重）")
    p.add_argument("--ref", required=True, help="业务单号（如 A01）")
    p.add_argument("--qty", required=True, type=int)
    p.set_defaults(fn=cmd_dispatch)

    p = sub.add_parser("count", help="盘点快照＋新判断")
    p.add_argument("--visible", type=int, default=None, help="替身/直接可见数")
    p.add_argument("--camera", action="store_true", help="真实拍摄（需 --frame，走 VLM）")
    p.add_argument("--frame", default=None, help="真实拍摄图路径")
    p.add_argument("--evidence-no", default=None, help="取证号")
    p.add_argument("--camera-pos", default=None, help="机位")
    p.add_argument("--pending", action="store_true", help="有待核单据")
    p.add_argument("--request-open", action="store_true", help="未结调货建议")
    p.add_argument("--region-bad", action="store_true", help="遮挡/移位（区域无效）")
    p.add_argument("--stale", action="store_true", help="快照过期")
    p.add_argument("--old-revision", action="store_true", help="旧版本（照片不对应当前流水）")
    p.add_argument("--wrong-sku", action="store_true", help="货签不符")
    p.set_defaults(fn=cmd_count)

    p = sub.add_parser("status", help="展示实有、快照与当前判断")
    p.set_defaults(fn=cmd_status)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()