#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）飞书群机器人通知协调层。

安全与边界契约：
- 仅单向推送卡片（飞书自定义机器人 Webhook 绝不回写账本/考勤/库存）；
- Webhook 与可选签名密钥保存在与持久化 SQLite 同目录的私有文件 `feishu.json`（权限 0o600），
  绝不写入代码仓库；对外状态接口仅返回脱敏后的 URL，绝不回传完整密钥；
- 四大联动推送：
  1) 闭店入侵（patrol）与六轴防搬动（IMU）红色告警卡（带 running -> sent/failed 幂等防重与一键补发）；
  2) 2A 账面欠库橙色补货提醒卡（异步发送，绝不阻塞销售确认）；
  3) 今日经营日报靛蓝战报卡（支持 O5 语音「把今天日报发到飞书」与网页端一键推送）；
  4) 网页端安全配置与连通性测试卡片。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src import chestnut_ops
from src.clients import feishu

SHANGHAI = timezone(timedelta(hours=8))

DEFAULT_CONFIG = {
    "webhook_url": "",
    "secret": "",
    "enabled": True,
    "notify_alert": True,
    "notify_shortage": True,
}


def config_path_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "feishu.json"


def _mask_url(url: str) -> str:
    s = (url or "").strip()
    if not s:
        return ""
    if len(s) <= 28:
        return s[:8] + "****"
    return s[:32] + "****" + s[-6:]


def sync_env(cfg: dict) -> None:
    """将当前飞书配置同步到进程环境变量，使 patrol.deliver() 无需改签名即可复用。"""
    url = str(cfg.get("webhook_url") or "").strip()
    sec = str(cfg.get("secret") or "").strip()
    enabled = bool(cfg.get("enabled", True))
    if enabled and url:
        os.environ["FEISHU_WEBHOOK"] = url
        if sec:
            os.environ["FEISHU_SECRET"] = sec
        else:
            os.environ.pop("FEISHU_SECRET", None)
    else:
        os.environ.pop("FEISHU_WEBHOOK", None)
        os.environ.pop("FEISHU_SECRET", None)


def load_config(db_path: Path) -> dict:
    """读取板端私有 feishu.json；若不存在则回退读取环境变量 FEISHU_WEBHOOK/FEISHU_SECRET。"""
    cfg = dict(DEFAULT_CONFIG)
    p = config_path_for_db(db_path)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg["webhook_url"] = str(raw.get("webhook_url") or "").strip()
                cfg["secret"] = str(raw.get("secret") or "").strip()
                cfg["enabled"] = bool(raw.get("enabled", True))
                cfg["notify_alert"] = bool(raw.get("notify_alert", True))
                cfg["notify_shortage"] = bool(raw.get("notify_shortage", True))
                return cfg
        except (OSError, ValueError):
            pass
    # 未建配置文件时，允许沿用环境变量（方便 CLI / 开发机测试）
    env_url = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if env_url:
        cfg["webhook_url"] = env_url
        cfg["secret"] = os.environ.get("FEISHU_SECRET", "").strip()
    return cfg


def sync_env_from_db(db_path: Path) -> dict:
    cfg = load_config(db_path)
    if config_path_for_db(db_path).is_file():
        sync_env(cfg)
    return cfg


def save_config(
    db_path: Path,
    *,
    webhook_url: Optional[str] = None,
    secret: Optional[str] = None,
    enabled: Optional[bool] = None,
    notify_alert: Optional[bool] = None,
    notify_shortage: Optional[bool] = None,
    clear: bool = False,
) -> dict:
    """校验并原子保存私有飞书配置（权限 0o600），同步更新进程环境变量。"""
    cur = load_config(db_path)
    if clear:
        cur = dict(DEFAULT_CONFIG)
    else:
        if webhook_url is not None:
            u = webhook_url.strip()
            if u:
                if not (u.startswith("https://") or u.startswith("http://")):
                    raise ValueError("飞书 Webhook 必须以 https:// 或 http:// 开头")
                if len(u) > 512:
                    raise ValueError("飞书 Webhook 长度异常")
                cur["webhook_url"] = u
        if secret is not None:
            cur["secret"] = secret.strip()
        if enabled is not None:
            cur["enabled"] = bool(enabled)
        if notify_alert is not None:
            cur["notify_alert"] = bool(notify_alert)
        if notify_shortage is not None:
            cur["notify_shortage"] = bool(notify_shortage)

    p = config_path_for_db(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    sync_env(cur)
    return cur


def count_failed_alerts(db_path: Path) -> int:
    p = Path(db_path)
    if not p.is_file():
        return 0
    try:
        with closing(sqlite3.connect(p, timeout=5)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "patrol_checks" not in tables:
                return 0
            row = conn.execute(
                "SELECT COUNT(*) FROM patrol_checks WHERE alert_id IS NOT NULL AND feishu='failed'"
            ).fetchone()
            return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0


def public_config_status(db_path: Path) -> dict:
    """返回脱敏后的飞书配置状态供网页端显示（绝不泄露完整 Webhook 或签名密钥）。"""
    cfg = load_config(db_path)
    configured = bool(cfg["webhook_url"])
    return {
        "configured": configured,
        "masked_url": _mask_url(cfg["webhook_url"]),
        "has_secret": bool(cfg["secret"]),
        "enabled": bool(cfg["enabled"]),
        "notify_alert": bool(cfg["notify_alert"]),
        "notify_shortage": bool(cfg["notify_shortage"]),
        "active": bool(configured and cfg["enabled"]),
        "failed_alerts_count": count_failed_alerts(db_path),
    }


def is_enabled(db_path: Path, flag: Optional[str] = None) -> bool:
    cfg = load_config(db_path)
    if config_path_for_db(db_path).is_file():
        sync_env(cfg)
    if not cfg["enabled"] or not cfg["webhook_url"]:
        return False
    if flag is not None:
        return bool(cfg.get(flag, True))
    return True


def _receipt_ok(receipt) -> bool:
    if not isinstance(receipt, dict):
        return False
    code, status = receipt.get("code"), receipt.get("StatusCode")
    if code is None and status is None:
        return False
    if any(type(v) is bool for v in (code, status)):
        return False
    values = {code, status} - {None}
    return len(values) == 1 and next(iter(values)) == 0


def send_test_card(
    db_path: Path,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
) -> dict:
    cfg = load_config(db_path)
    if not cfg["webhook_url"]:
        raise RuntimeError("尚未配置飞书机器人 Webhook，请先填写并保存")
    now_str = now_fn().strftime("%Y-%m-%d %H:%M:%S")
    fields = {
        "设备": "松果 CAM · 松果掌柜（PineaKeeper）",
        "状态": "飞书群自定义机器人连通正常",
        "测试时间": now_str,
        "已启联动": "闭店入侵/防搬动告警、2A 账面欠库提醒、经营日报汇总",
    }
    receipt = feishu.send_card(
        "attendance",
        "松果掌柜 · 飞书通道连通测试成功",
        fields,
        webhook_url=cfg["webhook_url"],
        secret=cfg["secret"] or None,
    )
    if not _receipt_ok(receipt):
        raise RuntimeError(f"飞书返回异常回执：{receipt}")
    return {"ok": True, "message": "测试卡片已发送到飞书群", "receipt": receipt}


def push_tamper_alert(db_path: Path, alert_id: int, detail: str) -> dict:
    """将六轴 IMU 物理防搬动告警推到飞书红卡，并按 running -> sent/failed 幂等落库。"""
    cfg = load_config(db_path)
    if not cfg["enabled"] or not cfg["webhook_url"] or not cfg["notify_alert"]:
        return {"ok": False, "status": "off", "alert_id": alert_id}

    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM patrol_checks WHERE alert_id=?", (alert_id,)).fetchone()
        if not row:
            return {"ok": False, "status": "missing", "alert_id": alert_id}
        with conn:
            claimed = conn.execute(
                "UPDATE patrol_checks SET feishu='running' WHERE alert_id=? "
                "AND feishu IN ('off','pending','failed')",
                (alert_id,),
            ).rowcount
        if not claimed:
            return {"ok": row["feishu"] == "sent", "status": row["feishu"], "alert_id": alert_id}

    ok = False
    err = ""
    try:
        receipt = feishu.send_card(
            "alert",
            "闭店防搬动告警（六轴 IMU），请立即复核",
            {
                "事件编号": f"#{alert_id}",
                "触发时间": str(row["ts"]),
                "传感器判定": detail,
                "设备动作": "前置补光灯已高频频闪警示，并同步调用 MiniCPM-V 复核画面",
            },
            webhook_url=cfg["webhook_url"],
            secret=cfg["secret"] or None,
        )
        ok = _receipt_ok(receipt)
    except Exception as exc:
        err = str(exc)
        ok = False

    final_state = "sent" if ok else "failed"
    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        with conn:
            conn.execute("UPDATE patrol_checks SET feishu=? WHERE alert_id=?", (final_state, alert_id))
            if ok:
                conn.execute("UPDATE alerts SET notified=1 WHERE id=?", (alert_id,))
    return {"ok": ok, "status": final_state, "alert_id": alert_id, "error": err}


def retry_failed_alerts(db_path: Path) -> dict:
    """幂等补发全部 feishu='failed' 的闭店巡检与六轴防搬动告警，绝不重发已 sent 的告警。"""
    cfg = load_config(db_path)
    if not cfg["enabled"] or not cfg["webhook_url"]:
        raise RuntimeError("请先配置并启用飞书 Webhook 后再补发告警")

    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "patrol_checks" not in tables:
            return {"ok": True, "attempted": 0, "sent": 0, "failed": 0}
        rows = conn.execute(
            "SELECT alert_id, ts, detail FROM patrol_checks WHERE alert_id IS NOT NULL AND feishu='failed' ORDER BY id ASC"
        ).fetchall()

    sent_n = 0
    failed_n = 0
    for r in rows:
        aid = int(r["alert_id"])
        detail = str(r["detail"] or "")
        is_imu = "[六轴防搬动]" in detail
        title = "闭店防搬动告警（六轴 IMU 补发），请复核" if is_imu else "闭店后入口有人（告警补发），请复核"
        with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
            with conn:
                claimed = conn.execute(
                    "UPDATE patrol_checks SET feishu='running' WHERE alert_id=? AND feishu='failed'",
                    (aid,),
                ).rowcount
        if not claimed:
            continue
        ok = False
        try:
            receipt = feishu.send_card(
                "alert",
                title,
                {"事件编号": f"#{aid}", "原发时间": str(r["ts"]), "判定摘要": detail},
                webhook_url=cfg["webhook_url"],
                secret=cfg["secret"] or None,
            )
            ok = _receipt_ok(receipt)
        except Exception:
            ok = False
        with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
            with conn:
                conn.execute("UPDATE patrol_checks SET feishu=? WHERE alert_id=?", ("sent" if ok else "failed", aid))
                if ok:
                    conn.execute("UPDATE alerts SET notified=1 WHERE id=?", (aid,))
        if ok:
            sent_n += 1
        else:
            failed_n += 1

    return {"ok": failed_n == 0, "attempted": len(rows), "sent": sent_n, "failed": failed_n}


def push_shortage_alert(
    db_path: Path,
    shortages: list[dict],
    *,
    draft_summary: str = "",
    now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
) -> dict:
    """2A 账面欠库橙色提醒卡：不阻塞销售入账，提醒店长及时补录库房取货。"""
    if not shortages:
        return {"ok": False, "skipped": "no_shortages"}
    cfg = load_config(db_path)
    if not cfg["enabled"] or not cfg["webhook_url"] or not cfg["notify_shortage"]:
        return {"ok": False, "skipped": "disabled_or_unconfigured"}

    lines = []
    for s in shortages:
        g = f"({s['grade']})" if s.get("grade") else ""
        c = f"[{s['bag_color']}]" if s.get("bag_color") else ""
        lines.append(f"{s['variety_name']}{g}{c}：账面差 {s['need_pickup']:g}{s['base_unit']}")
    fields = {
        "提醒时间": now_fn().strftime("%Y-%m-%d %H:%M"),
        "欠库明细": "；".join(lines),
        "触发单据": draft_summary or "销售确认扣减库存",
        "建议动作": "请核对冻库取货单，可语音说「从冻库取 X 斤…」或在网页端一键补录 (1B)",
    }
    receipt = feishu.send_card(
        "restock",
        "松果掌柜 · 门店板栗账面欠库提醒 (2A)",
        fields,
        webhook_url=cfg["webhook_url"],
        secret=cfg["secret"] or None,
    )
    if not _receipt_ok(receipt):
        raise RuntimeError(f"飞书返回异常回执：{receipt}")
    return {"ok": True, "receipt": receipt}


def push_shortage_alert_async(db_path: Path, shortages: list[dict], *, draft_summary: str = "") -> None:
    """后台异步推欠库橙卡，异常静默记录不阻断正常卖货。"""
    if not shortages or not is_enabled(db_path, "notify_shortage"):
        return

    def _job() -> None:
        try:
            push_shortage_alert(db_path, shortages, draft_summary=draft_summary)
        except Exception:
            pass

    threading.Thread(target=_job, name="pineakeeper-feishu-shortage", daemon=True).start()


def build_daily_report_fields(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
) -> tuple[str, dict, str]:
    """基于持久化 SQLite 生成真实经营日报字段（不编造任何未确认数据）。"""
    day = biz_date or now_fn().date().isoformat()
    cat = chestnut_ops.load_catalog()
    stock = chestnut_ops.query_stock_summary(db_path, biz_date=day, catalog=cat)
    pending = chestnut_ops.list_pending_drafts(db_path, now_fn=now_fn)

    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        chestnut_ops.ensure_schema(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        sales_row = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS cents, COUNT(DISTINCT draft_id) AS cnt "
            "FROM stall_stock_ledger WHERE kind='sale' AND biz_date=?",
            (day,),
        ).fetchone()
        pickup_row = conn.execute(
            "SELECT COALESCE(SUM(delta_base_qty),0) AS qty "
            "FROM stall_stock_ledger WHERE kind='pickup' AND biz_date=? AND base_unit='斤'",
            (day,),
        ).fetchone()
        sold_row = conn.execute(
            "SELECT COALESCE(SUM(-delta_base_qty),0) AS qty "
            "FROM stall_stock_ledger WHERE kind='sale' AND biz_date=? AND base_unit='斤'",
            (day,),
        ).fetchone()

        clocked_in = 0
        clocked_out = 0
        if "attendance" in tables:
            clocked_in = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT staff_id) FROM attendance WHERE date=? AND direction='in' AND status IN ('normal','late')",
                    (day,),
                ).fetchone()[0]
                or 0
            )
            clocked_out = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT staff_id) FROM attendance WHERE date=? AND direction='out' AND status IN ('normal','early_leave')",
                    (day,),
                ).fetchone()[0]
                or 0
            )
        patrol_alerts = 0
        if "alerts" in tables:
            patrol_alerts = int(
                conn.execute("SELECT COUNT(*) FROM alerts WHERE ts LIKE ?", (f"{day}%",)).fetchone()[0] or 0
            )

    sales_yuan = round(int(sales_row["cents"] or 0) / 100.0, 2)
    sale_orders = int(sales_row["cnt"] or 0)
    pickup_jin = round(float(pickup_row["qty"] or 0.0), 3)
    sold_jin = round(float(sold_row["qty"] or 0.0), 3)

    stock_lines = []
    shortage_lines = []
    for it in stock["items"][:8]:
        g = f"({it['grade']})" if it.get("grade") else ""
        c = f"[{it['bag_color']}]" if it.get("bag_color") else ""
        if it["shortage_warning"]:
            shortage_lines.append(f"{it['variety_name']}{g}{c} 欠库 {it['need_pickup']:g}{it['base_unit']}")
        else:
            stock_lines.append(f"{it['variety_name']}{g}{c} 剩 {it['balance']:g}{it['base_unit']}")

    fields = {
        "营业日期": day,
        "已确认销售": f"¥{sales_yuan:,.2f}（共 {sale_orders} 笔，不含待核草稿）",
        "库房取货 / 售出": f"取货 {pickup_jin:g} 斤 · 售出 {sold_jin:g} 斤",
        "门店现货结存": "；".join(stock_lines) if stock_lines else "暂无正结存品种",
        "2A 欠库提醒": "；".join(shortage_lines) if shortage_lines else "无欠库",
        "待核草稿": f"{len(pending)} 笔待确认",
        "考勤与值守": f"签到 {clocked_in} 人 / 签退 {clocked_out} 人 · 闭店告警 {patrol_alerts} 次",
    }
    short_summary = f"{day} 日报已推飞书：已确认销售 ¥{sales_yuan:.2f}（{sale_orders} 笔），取货 {pickup_jin:g} 斤，售出 {sold_jin:g} 斤"
    return day, fields, short_summary


def push_daily_report(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
) -> dict:
    """推送当日经营日报靛蓝战报卡到飞书群。"""
    cfg = load_config(db_path)
    if not cfg["enabled"] or not cfg["webhook_url"]:
        raise RuntimeError("尚未配置或未启用飞书 Webhook，请先在网页端「设备画面与设置」中填写")
    day, fields, summary = build_daily_report_fields(db_path, biz_date=biz_date, now_fn=now_fn)
    receipt = feishu.send_card(
        "daily_report",
        f"松果掌柜 · 板栗档口经营日报（{day}）",
        fields,
        webhook_url=cfg["webhook_url"],
        secret=cfg["secret"] or None,
    )
    if not _receipt_ok(receipt):
        raise RuntimeError(f"飞书返回异常回执：{receipt}")
    return {"ok": True, "date": day, "summary": summary, "fields": fields, "receipt": receipt}
