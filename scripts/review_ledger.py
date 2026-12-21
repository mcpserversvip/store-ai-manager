#!/usr/bin/env python3
"""本地单据操作。仅 scan 命令会将指定图片送至 MAP。"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import db
from src.modules import ledger


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=db.DB_PATH, help="SQLite 文件路径")
    sub = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (("pending", "列出当日待核行"), ("report", "当日日报"),
                              ("stage", "本地录入单据 JSON 数组"),
                              ("scan", "通过 MAP 识别授权图片并建草稿")):
        cmd = sub.add_parser(action, help=help_text)
        cmd.add_argument("--date", help="YYYY-MM-DD，默认上海当天")
        if action in ("stage", "scan"):
            cmd.add_argument("--direction", choices=("sale", "purchase"), required=True)
            cmd.add_argument("--doc-no", required=action == "stage", help="单号或纸本页码")
            cmd.add_argument("rows" if action == "stage" else "image")
    confirm = sub.add_parser("confirm", help="更正并确认一行")
    confirm.add_argument("id", type=int)
    confirm.add_argument("--corrections", type=json.loads, help='仅填写修改的字段，例如 {"amount":160}')
    sub.add_parser("cancel", help="取消一行草稿").add_argument("id", type=int)
    args = parser.parse_args()
    db.DB_PATH = args.db
    if args.action not in ("stage", "scan") and not args.db.is_file():
        parser.error("找不到指定账本，未创建新库")
    try:
        if args.action == "confirm":
            result = ledger.confirm_entry(args.id, args.corrections)
        elif args.action == "cancel":
            ledger.cancel_entry(args.id)
            result = {"cancelled": args.id}
        elif args.action == "pending":
            result = ledger.pending_entries(args.date)
        elif args.action == "report":
            result = ledger.daily_report(args.date)
        else:
            keys = dict(doc_no=args.doc_no, direction=args.direction, date=args.date)
            if args.action == "stage":
                result = ledger.stage_page(json.loads(args.rows), **keys)
            else:
                result = ledger.digitize_page(args.image, **keys)
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    except (OSError, RuntimeError) as exc:
        parser.error(f"{type(exc).__name__}，请检查图片、网络和 MAP 配置")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
