#!/usr/bin/env python3
"""本地辅助打卡和缺卡查询。

实机主动签到或签退，由时间窗决定方向：
  python3 scripts/attendance.py punch S001 --camera --confirm

独立演示库，人工核实在场：
  python3 scripts/attendance.py punch S001 --present --confirm --at 2026-12-22T05:15:00 --db /tmp/attendance-demo.db
  python3 scripts/attendance.py missing --direction in --at 2026-12-22T06:30:00 --db /tmp/attendance-demo.db
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import db
from src.modules.attendance import missing_punches, punch


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--direction", choices=("in", "out"), help="签到或签退，打卡默认按时间窗自动选择")
    shared.add_argument("--db", type=Path, help="独立演示库路径")
    shared.add_argument("--at", type=datetime.fromisoformat, help="测试时刻 ISO 8601，仅用于独立演示库")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("missing", parents=[shared], help="查询缺卡，默认签到")
    mark = sub.add_parser("punch", parents=[shared], help="员工主动辅助打卡")
    mark.add_argument("staff_id", help="已登记的员工编号")
    check = mark.add_mutually_exclusive_group(required=True)
    check.add_argument("--present", action="store_true", help="人工核实在场")
    check.add_argument("--absent", action="store_true", help="现场无人")
    check.add_argument("--camera", action="store_true", help="明确使用板端相机和 YOLO 检测在场，不上传图像")
    mark.add_argument("--confirm", action="store_true", help="本人确认，缺少确认只记待核")
    args = parser.parse_args(argv)
    if args.at and (not args.db or args.db.resolve() == db.DB_PATH.resolve()):
        parser.error("--at 模拟时刻必须指定独立 --db 演示库")
    if args.db:
        db.DB_PATH = args.db
    try:
        if args.action == "missing":
            result = missing_punches(args.direction or "in", now=args.at)
        else:
            result = punch(args.staff_id, present=args.present, confirmed=args.confirm,
                           direction=args.direction, now=args.at, use_camera=args.camera)
            result["presence_source"] = "yolo" if args.camera else "manual"
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"考勤未完成，检查配置与数据库 ({type(exc).__name__})\n")
    result["simulated_time"] = args.at is not None
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
