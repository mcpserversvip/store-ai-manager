"""L01：真实拍单到草稿。显式库路径＋单据方向，复用 ledger 的 OCR/Jev/字段抽取/草稿逻辑。

对应 L01 卡设计：
- use_db 显式库路径上下文：期间切换、用后复原，不触碰全局默认库。
- scan：拍单 → digitize_page（OCR→Jev→抽取→草稿）；高分也不自动确认，只登记待核。
- stage：本地录入单据行 → 草稿；重复单号返回已存行＋diff（新识别值 vs 已存值），不覆盖。
- confirm/cancel：本地人工更正/确认/取消；confirm 校验数量×单价＝金额，不符回滚拒绝。
- pending/report：查询（旧接口兼容，金额按分对照）。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from src import db
from src.modules import ledger


@contextmanager
def use_db(db_path):
    """显式库路径上下文：期间把连接工厂指向指定库，用后复原；缺库由 ledger 显式建表，不回落默认库。"""
    previous = db.DB_PATH
    db.DB_PATH = Path(db_path)
    try:
        yield db.DB_PATH
    finally:
        db.DB_PATH = previous


def scan(image_path, *, db_path, direction, doc_no=None, date=None,
         store_id="default", jev_threshold=ledger._JEV_THRESHOLD, max_retries=0):
    """拍单 → OCR → Jev 质检 → 文本抽取 → 草稿。重复单号返回已存行＋diff，不覆盖人工更正。"""
    with use_db(db_path):
        return ledger.digitize_page(image_path, jev_threshold=jev_threshold, doc_no=doc_no,
                                    direction=direction, date=date, store_id=store_id,
                                    max_retries=max_retries)


def stage(rows, *, db_path, direction, doc_no, date=None, store_id="default",
          score=None, jev_threshold=ledger._JEV_THRESHOLD):
    """本地录入单据行 → 草稿。重复单号返回已存行＋diff（不覆盖）；空行/非法数字拒绝。"""
    with use_db(db_path):
        return ledger.stage_page(rows, doc_no=doc_no, direction=direction, date=date,
                                 store_id=store_id, score=score, jev_threshold=jev_threshold)


def confirm(entry_id, *, db_path, corrections=None):
    """本地人工确认一行（可带更正）。校验失败即回滚；高分不自动确认，只有人工触发本函数。"""
    with use_db(db_path):
        return ledger.confirm_entry(entry_id, corrections)


def cancel(entry_id, *, db_path):
    """取消一行草稿（保留原始行以备查）；不允许作废已确认流水。"""
    with use_db(db_path):
        ledger.cancel_entry(entry_id)


def pending(date=None, *, db_path):
    """列出当日待核行（旧接口兼容；不带原图路径或 OCR 原文）。"""
    with use_db(db_path):
        return ledger.pending_entries(date)


def report(date=None, *, db_path):
    """当日日报（旧接口兼容）：确认销售/进货分列，金额按分对照。"""
    with use_db(db_path):
        return ledger.daily_report(date)