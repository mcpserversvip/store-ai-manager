"""模块4 库存监控（两级仓：档口前店 VLM 估余量 → 低于阈值 → 冻库补货建议）。"""
from __future__ import annotations  # py3.9 兼容
from datetime import datetime

import yaml
from pathlib import Path

from src.clients import minicpm
from src.db import conn

_CFG = Path(__file__).resolve().parent.parent.parent / "config" / "inventory.yaml"


def _load_cfg() -> dict:
    with open(_CFG, encoding="utf-8") as f:
        return yaml.safe_load(f)


def count_stock(frame_path: str, sku: dict) -> dict:
    """VLM 盘点一个 SKU：输出 {sku_id, count}。count=null 时显式报无法确认。"""
    prompt = _load_cfg()["inventory"]["count_method"]["vision_prompt"]
    out = minicpm.ask_vision(prompt + f" 目标SKU：{sku['name']}（{sku['unit']}）", [frame_path], max_tokens=300)
    j = minicpm.extract_json(out)
    return {"sku_id": sku["id"], "sku_name": sku["name"], "est_qty": j.get("count"),
            "reason": j.get("reason"), "frame": frame_path}


def snapshot(frame_path: str) -> list[dict]:
    """周期盘点入口（D10：营业时段每 30 分钟一帧）：全 SKU 盘点→写库→返回快照。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snaps = []
    with conn() as c:
        for sku in _load_cfg()["inventory"]["skus"]:
            r = count_stock(frame_path, sku)
            r["ts"] = ts
            snaps.append(r)
            c.execute(
                "INSERT INTO inventory_snapshots(ts,sku_id,sku_name,est_qty,source_image) VALUES(?,?,?,?,?)",
                (ts, r["sku_id"], r["sku_name"], r["est_qty"], frame_path),
            )
    return snaps


def restock_suggestions(skus_snapshot: list[dict] | None = None) -> list[dict]:
    """【基线，勿用于业务】余量 < reorder_threshold → 生成补货建议（推飞书 restock 卡 + VoxCPM2 播报文案）。

    M01 起业务调用统一走 src.reconcile.decide（新判断：19 算例＋原因码＋暂停承诺）；
    本函数仅保留作旧阈值基线对照，通用配置 inventory.yaml 的 10 / 50 不改。
    """
    cfg = _load_cfg()["inventory"]
    latest: dict[str, int | None] = {}
    with conn() as c:
        for row in c.execute(
            "SELECT sku_id, est_qty FROM inventory_snapshots s WHERE ts = "
            "(SELECT MAX(ts) FROM inventory_snapshots) ORDER BY id DESC"
        ).fetchall():
            latest.setdefault(row["sku_id"], row["est_qty"])
    suggestions = []
    for sku in cfg["skus"]:
        cur = latest.get(sku["id"])
        if cur is None:
            continue  # 无法确认→不猜，跳过（显式失败优于静默）
        if cur < sku["reorder_threshold"]:
            need = sku["target_stock"] - cur
            suggestions.append({
                "sku_id": sku["id"], "name": sku["name"],
                "current": cur, "threshold": sku["reorder_threshold"],
                "suggest_qty": need, "unit": sku["unit"],
                "announce": f"{sku['name']}只剩{cur}{sku['unit']}，建议从冻库补{need}{sku['unit']}",
            })
    return suggestions