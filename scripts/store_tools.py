#!/usr/bin/env python3
"""Serve O5 business queries on localhost. Demo data lives in its own temporary DB."""
from __future__ import annotations

import argparse
import os
import signal
import sys
from contextlib import closing, ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import db
from src.modules.ledger import stage_page, confirm_entry
from src.store_tools import make_server, SHANGHAI


def seed_demo(path):
    """Seed an exclusively created database only, never modify an existing ledger."""
    path = Path(path)
    path.touch(mode=0o600, exist_ok=False)
    previous = db.DB_PATH
    db.DB_PATH = path
    try:
        now = datetime.now(SHANGHAI)
        for number, qty in (("A01", 3), ("A02", 1)):
            rows = [dict(item="示例商品A", qty=qty, unit="箱", price=80, amount=80 * qty)]
            saved = stage_page(rows, doc_no=number, date=now.date().isoformat())
            if number == "A01":
                confirm_entry(saved["ids"][0])
        with closing(db.conn()) as c, c:
            c.execute("""INSERT INTO inventory_snapshots(ts,sku_id,sku_name,est_qty)
                         VALUES(?, 'SKU001','示例商品A',2)""", (now.strftime("%Y-%m-%d %H:%M:%S"),))
    finally:
        db.DB_PATH = previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--db", type=Path, help="已有 SQLite 账本，严格只读")
    modes.add_argument("--demo", action="store_true", help="创建一次性演示账本，退出时清理")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    os.umask(0o077)
    with ExitStack() as stack:
        path = args.db
        if args.demo:
            path = Path(stack.enter_context(TemporaryDirectory(prefix="zaoshi-"))) / "demo.db"
            seed_demo(path)
        server = stack.enter_context(make_server(path, port=args.port, demo=args.demo))
        print(f"127.0.0.1:{server.server_port} 只读查询，演示={args.demo}", flush=True)
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
