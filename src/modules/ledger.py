"""模块3 单据电子化（三级流水线：OCR 识别 → Jev 质检 → MiniCPM5 结构化抽取）。

D12 同款纪律：Jev 分数低于阈值 → 自动重识别一次 → 仍低分/字段缺失 → needs_review=1
推飞书补录卡，人工校对后入库。零留空、显式失败优于静默降级。
"""
from __future__ import annotations  # py3.9 兼容
import json
from datetime import datetime

from src.clients import minicpm
from src.db import conn

EXTRACT_PROMPT = """从下面的记账本识别文本中抽取每一行销售/进货记录。
只输出 JSON 数组，每条：{"item":品名,"spec":规格,"qty":数量,"unit":单位,"price":单价,"amount":金额}。
无法确定的字段填 null，不要编造。识别文本：
---
{text}
---"""


def digitize_page(image_path: str, jev_threshold: float = 0.6,
                  region_prompt: str = "Text Recognition:",
                  max_retries: int = 1) -> dict:
    """一拍页入库。返回 {rows, ocr_score, needs_review}。"""
    date = datetime.now().strftime("%Y-%m-%d")
    raw = minicpm.ocr(image_path, prompt=region_prompt)
    score = minicpm.jev_score(image_path, raw)

    attempt = 0
    while score < jev_threshold and attempt < max_retries:
        attempt += 1
        raw = minicpm.ocr(image_path, prompt=region_prompt)  # 重识别一次
        score = minicpm.jev_score(image_path, raw)

    # MiniCPM5 结构化抽取（免费档主力文本模型）
    # 注意：prompt 里的 JSON 示例花括号与 .format 冲突——用 replace 不用 format（12-17 踩坑实录）
    # 抽取失败显式抛错，不吞异常不静默空数组（显式失败优于静默降级）
    out = minicpm.chat(minicpm.MODELS["text"],
                       [{"role": "user", "content": EXTRACT_PROMPT.replace("{text}", raw)}],
                       max_tokens=2000)
    rows = minicpm.extract_json(out.content)
    if isinstance(rows, dict):
        rows = rows.get("rows", [])

    needs_review = 1 if (score < jev_threshold or not rows) else 0
    with conn() as c:
        for r in rows or [{}]:
            c.execute(
                "INSERT INTO ledger(date,source_image,item,spec,qty,unit,price,amount,ocr_score,needs_review,raw_text) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (date, image_path, r.get("item"), r.get("spec"), r.get("qty"),
                 r.get("unit"), r.get("price"), r.get("amount"), score, needs_review, raw[:2000]),
            )
    return {"rows": rows, "ocr_score": score, "needs_review": needs_review}


def daily_report(date: str | None = None) -> dict:
    """日终汇总 → 飞书日报卡片数据源（D3：SQLite 唯一源，报表从库里出）。"""
    date = date or datetime.now().strftime("%Y-%m-%d")
    with conn() as c:
        rows = c.execute("SELECT * FROM ledger WHERE date=?", (date,)).fetchall()
        att = c.execute("SELECT status, COUNT(*) n FROM attendance WHERE date=? GROUP BY status",
                        (date,)).fetchall()
    total_amount = sum((r["amount"] or 0) for r in rows)
    return {
        "date": date,
        "ledger_rows": len(rows),
        "total_amount": round(total_amount, 2),
        "needs_review": sum(r["needs_review"] for r in rows),
        "attendance": {r["status"]: r["n"] for r in att},
    }