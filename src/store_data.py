"""Explicit demo databases and consistent, non-overwriting SQLite snapshots."""
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3


def is_demo(path: Path) -> bool:
    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return False
    try:
        with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            return c.execute("SELECT mode FROM store_environment").fetchall() == [("demo",)]
    except sqlite3.Error:
        return False


def _reserve(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def demo_for(store: Path) -> Path:
    """Never reclassify an existing shop database as a demo."""
    p = Path(store)
    demo = p.parent / "demo" / p.name
    if demo.parent.is_symlink() or demo.resolve() == p.resolve():
        raise ValueError("演示目录必须独立")
    try:
        _reserve(demo)
    except FileExistsError:
        if not is_demo(demo):
            raise ValueError("拒绝使用未标记的演示库")
    else:
        with closing(sqlite3.connect(demo)) as c, c:
            c.execute("CREATE TABLE store_environment(mode TEXT NOT NULL)")
            c.execute("INSERT INTO store_environment VALUES ('demo')")
    return demo


def snapshot(source: Path, destination: Path) -> Path:
    """Use SQLite backup for WAL consistency. Recovery always targets a new file."""
    src, dst = Path(source).resolve(), Path(destination)
    if not src.is_file():
        raise ValueError("找不到源数据库")
    _reserve(dst)
    try:
        with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as a, \
                closing(sqlite3.connect(dst)) as b:
            a.backup(b)
            if b.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("备份完整性检查失败")
    except BaseException:
        dst.unlink(missing_ok=True)
        raise
    return dst


def backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return snapshot(path, path.parent / "backups" / f"{path.stem}-{stamp}.db")


def backup_before_upgrade(path: Path):
    """Back up an installed pre-upgrade ledger before the first schema change."""
    p = Path(path).expanduser().resolve()
    if not p.is_file() or not p.stat().st_size:
        return None
    with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)) as c:
        columns = {row[1] for row in c.execute("PRAGMA table_info(stall_drafts)")}
    if columns and "request_key" not in columns:
        return backup(p)
    return None


def audit(path: Path) -> dict:
    """Compare only replicated sales. Leave independent ledger entries alone."""
    from decimal import Decimal, InvalidOperation

    issues = []
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.execute("BEGIN")
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"ledger", "stall_stock_ledger"} <= tables:
            raise ValueError("缺少主流水或兼容账本，无法比对")
        primary = {}
        for draft, line, day, amount, item in c.execute(
            """SELECT draft_id, line_no, biz_date, amount_cents,
                      variety_name || CASE WHEN grade='' THEN '' ELSE '('||grade||')' END
               FROM stall_stock_ledger WHERE kind='sale'"""
        ):
            key = (f"stall_draft:{draft}", line)
            if key in primary:
                issues.append(["主流水行号重复", *key])
            primary[key] = (day, amount, item)
        join = "LEFT JOIN ledger_meta m ON m.ledger_id=l.id" if "ledger_meta" in tables else ""
        number = "m.line_no" if join else "NULL"
        seen = set()
        rows = c.execute(f"""SELECT l.id,l.source_image,{number},l.date,l.amount,l.item
                             FROM ledger l {join} WHERE l.source_image GLOB 'stall_draft:*'""")
        for lid, source, line, day, amount, item in rows:
            key = (source, line)
            if line is None or key not in primary or key in seen:
                issues.append(["兼容账缺少唯一映射", source, line, lid])
                continue
            seen.add(key)
            try:
                cents = Decimal(str(amount)) * 100
            except InvalidOperation:
                cents = None
            if primary[key] != (day, cents, item):
                issues.append(["日期、金额或品种不一致", source, line, lid])
        issues.extend(["主流水缺少副本", *key] for key in primary if key not in seen)
    return {"sale_lines": len(primary), "issues": issues}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="备份或恢复到新文件，绝不覆盖已有账本")
    parser.add_argument("source", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--audit", action="store_true", help="只读比对销售明细和兼容副本")
    action.add_argument("--to", type=Path, help="新文件路径，默认在同目录 backups 下备份")
    args = parser.parse_args()
    if args.audit:
        import json
        report = audit(args.source)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(1 if report["issues"] else 0)
    print(snapshot(args.source, args.to) if args.to else backup(args.source))
