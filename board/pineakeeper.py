#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）统一板端应用入口（640x480 触屏工作台 + 后台 O5 无头纯语音 + 实时视觉）。

启动方式：
  桌面点击「松果掌柜」图标，或 CLI 显式指定持久化目录：
  python3 board/pineakeeper.py --db /root/pineakeeper-data/store.db --port 8001
  # 后续备齐箱子/袋装道具时一键开启货位盘点与留货模块：
  python3 board/pineakeeper.py --db /root/pineakeeper-data/store.db --enable-stock
"""
from __future__ import annotations

import argparse
import io
import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "src").is_dir() else HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board.pineakeeper_render import ModernRenderer
from board.pineakeeper_ui import (
    C_AMBER,
    C_BLUE,
    C_GREEN,
    C_RED,
    C_SLATE,
    SCREEN_H,
    SCREEN_W,
    PineaKeeperState,
    TactileAudio,
    record_system_event,
)
from board.pineakeeper_web import DEFAULT_WEB_PORT, WebConsoleController
from src import board_hw, chestnut_ops, face_id, feishu_notify, imu_guard, offline_tts, staff_store, wake_word, weather_store
from src import db as legacy_db
from src import jobs, lab_tools, receipt_flow, work_db

VENDOR_O5_APP = Path("/maixapp/modelbest/current/apps/map_omni_cam2")
BUSY_FILE = Path(os.environ.get("MODELBEST_BUSY_FILE", "/maixapp/modelbest/run/busy"))
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
YOLO_MODEL = "/root/models/yolo11n.mud"
DEFAULT_DB = Path("/root/pineakeeper-data/store.db")
# 官方紧凑默认音色（避免慢速音色 zh-female-calm 拖过 turn_eos+1s 的 reason=listen 截断线）
O5_VOICE_DEFAULT = "builtin:ref_minicpm_signature_fix.wav"
# O5 外放期板载麦克风模拟增益降为 36 防止麦削顶（退出 O5 / 进入闭店录店长原声时自动还原满档 54）
O5_MIC_ANA_GAIN_ACTIVE = 36
O5_MIC_ANA_GAIN_DEFAULT = 54
O5_OUTPUT_VOLUME = 32
# 长时间未使用自动省电返回主页阈值（秒）
ATTENDANCE_NO_FACE_IDLE_SEC = 45.0
ATTENDANCE_IDLE_COUNTDOWN_SEC = 10.0
RECEIPT_IDLE_WARN_SEC = 45.0
RECEIPT_IDLE_COUNTDOWN_SEC = 10.0


def set_mic_analog_gain(gain: int, *, card: int = 0, runner=None) -> bool:
    """设置松果 CAM 板载 ALSA 麦克风左右模拟增益（0~54）；非板端或无 amixer 时静默返回 False。"""
    val = max(0, min(54, int(gain)))
    run = runner or subprocess.run
    ok = True
    for ch in ("RX LEFT ANA GAIN", "RX RIGHT ANA GAIN"):
        try:
            res = run(
                ["amixer", "-c", str(int(card)), "cset", f"name={ch}", str(val)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if getattr(res, "returncode", 0) != 0:
                ok = False
        except Exception:
            ok = False
    return ok


def build_pineakeeper_task_prompt(catalog: Optional[dict] = None) -> str:
    """动态拼装 O5 实时语音提示词：自动注入 config/catalog.yaml 里的板栗品种、大中小标、袋色与袋规。"""
    cat_snippet = chestnut_ops.build_catalog_prompt_snippet(catalog)
    return (
        "你是松果掌柜（PineaKeeper），板栗批发档口的实时语音助手。"
        + cat_snippet
        + "【门店实时查询（严禁联网搜索）】回答本店经营、库存、考勤、值守数字前必须调用对应的本地工具，绝不调用 web_search 联网搜索："
        "1. 查待确认单据调用 query_pending_reviews；"
        "2. 查销售额/今天卖了多少钱调用 query_ledger（问今天时省略 date 参数，不要编造旧日期）；"
        "3. 查门店库存/板栗还剩多少/缺多少货调用 query_store_stock；"
        "4. 查员工打卡/考勤/谁签到了/有没有代签拦截调用 query_attendance（问今天省略参数，问昨天传 days_ago=1）；"
        "5. 查门店值守/闭店巡检/夜间异常/告警/设备防搬动调用 query_patrol_status（听到「闭店/B店/值班/值守/巡检/告警/搬动/昨晚异常」一律调用 query_patrol_status，问昨晚或昨天传 days_ago=1）。"
        "【两阶段语音录单与库房取货】修改和确认必须用刚核对过的 draft_id 和 version。版本变化要重新核对，绝不能自行重试确认。"
        "拍单或缺少编号时先查 query_pending_reviews。明示计价单位照填 price_basis。批量结果截短时请店主查看屏幕。"
        "1. 店长口述卖货或发货（支持单笔，也支持一口气连报多笔不同地区、不同客户或不同品种，如「记两笔账：内江李三哥200斤勾七板栗1600块，唐山老王6袋50斤装迁西大标900块」），一次性把全部明细放进 draft_sale_order 的 lines 数组（每行各自填好 region、customer、variety、grade、qty、unit、bag_weight_jin、amount；凡提到地名/地区务必单独填进 region、纯客户名填进 customer，防止不同地区客户同名混淆），屏幕会自动切入拍单核对界面展示带编号与地区的每一笔和总账；"
        "2. 店长口述从冻库/库房取货（同样支持一次报多笔品种放入 lines），先调用 draft_warehouse_pickup 生成库房入库草稿；"
        "如果店长说「把欠库的货补齐」「一键补齐欠库」「把今天缺的货从冻库补平」，调用 draft_shortage_restock 自动生成全部欠库的1B冻库取货草稿并复述，等店长确认后再调用 confirm_draft 一次性补平；"
        "3. 如果店长只说几袋没说每袋多少斤（30/50/100斤），或没说品种/金额，必须按工具提示先追问清楚，绝不瞎猜；"
        "4. 草稿生成后，完整简短复述笔数、每笔编号要点（有地区务必报出地区＋客户、品种、斤数、金额）和总账，请店长核对；若工具返回 has_duplicates=true，务必第一时间清晰播报具体哪几条今天已经录入过（如「注意第1条内江老王勾七800元、第3条唐山老王迁西900元今天已录过」），并提醒店长可说「删掉重复的」（调用 edit_draft_line(action='remove_duplicates') 一键剔除重复项只留新账）或明确说「确认重复入账」；若工具返回 has_calc_alerts=true 或 calc_voice_alert 非空（包括单价除不尽或金额算术不符），务必第一时间大声把具体哪一条的计算异常播报出来，明确提醒店长核对确认（单价除不尽核对无误可直接说「确认入账」，算术不符则需修改或取消）；若店长指出某一条需要修正（如「把第2条金额改成950」「第1条地区改成承德」「第3条客户改成老李」「删掉第4条」「再加一条绵阳老周50斤冰板栗500块」），立即调用 edit_draft_line 按编号实时修正并复述更新后的明细与总账；"
        "5. 只有店长明确说出确认（如「确认」「确认入账」「没问题记上」）后，才调用 confirm_draft 完成正式入账与库存更新；若草稿包含今日重复提醒，必须等店长明确说出「确认重复入账」「没关系都记上」时才传 allow_duplicates=true 调用 confirm_draft；"
        "如果店长说「取消」「不对」「作废」，调用 cancel_draft。闲聊、询价、旁人插话绝不建草稿也不确认！"
        "【拍单】店长说拍手写单或打印单时调用 request_capture(kind='receipt')，仅在成功时告知屏幕已切入拍单框。"
        "【门店位置与当地天气（严禁瞎编天气）】"
        "1. 店长说「把门店位置设为XX」「我们店在XX」「门店在XX市/县」时，调用 set_store_location(location='XX') 保存门店位置并拉取当地天气；"
        "2. 店长问「今天天气怎么样」「查一下天气」「外面冷不冷/下雨吗」且没指定外地城市时，必须调用 query_weather（不传 location 参数，默认查门店位置当地天气），绝不调用 web_search；若工具提示尚未设置门店位置，礼貌引导店长说出所在城市或在屏上设置。"
        "【员工花名册管理（仅允许新增、修改、查询，严禁语音删除）】"
        "1. 查门店员工名单或工号调用 list_staff_members；"
        "2. 新增员工（如「新增员工张三，岗位店长」「加一个店员李四，电话138...」）调用 add_staff_member(name, role?, phone?, note?, staff_id?)；"
        "3. 修改员工信息（如「把员工一改名叫王五」「把S002的岗位改成店长」「给张三加上电话...」）调用 update_staff_member(target, name?, role?, phone?, note?)；"
        "4. 严禁语音删除员工：只要用户要求删除、移除或开除某位员工，绝不执行删除，必须明确告知「为防止误删，删除员工仅支持在局域网网页工作台的『员工管理』页面操作」。"
        "【网页工作台控制】店长说「打开网页」「开启网页服务」「关掉网页」「关闭网页服务」「查网页口令」「换新口令」「刷新网页口令」时，调用 set_web_service(action='open'|'close'|'rotate'|'status')；只播报网址，提醒到本机查看口令，不可索取或播报口令。"
        "【闭店值守控制（解除须在本机验证）】店长说「打开闭店值守」「开启夜间值守」「进入闭店模式」时，调用 set_patrol_mode(action='open')；店长说「关闭闭店值守」「解除闭店值守」「退出闭店」「关掉值守」时，必须调用 set_patrol_mode(action='close') 触发本机验证，口令只能在触屏输入，严禁询问或复述口令，绝不可未经工具核验就口头答应关闭。"
        "【实时人脸连续打卡（YOLO/人脸主动检测＋多人流畅流程）】"
        "1. 员工说「打开实时签到/签退」「我要打卡」「打开人脸打卡」时，调用 open_attendance（仅用户明确说模拟签到/模拟签退时传 sim_mode='sim_in'|'sim_out'）；"
        "该工具会自动等待摄像头 YOLO/人脸引擎检测到员工后再返回结果：等待期间只需简短说一句「好的，请正对摄像头」，绝不要提前编造结果；等工具返回检测到的员工信息后，立刻主动询问该员工是否确认签到/签退；"
        "2. 收到员工口头确认（如「是」「好」「确认」「签吧」「确认签到/签退」）时，调用 confirm_attendance；播报工具返回的签到信息后，必须接着询问是否还有其他人要签到，有请正对摄像头、没有就返回主页；"
        "3. 当用户说「有」「还有人」「下一个」「好了」「站好了」「我来签」时，调用 check_attendance_face 等待摄像头检测到下一位员工，工具返回后立刻主动询问该员工是否确认签到；"
        "4. 当用户说「没有了」「没了」「都签完了」「不用了」「没人了」时，调用 finish_attendance 结束打卡并自动返回主页。"
        "【返回主页】用户说「返回主页」「回首页」「回到主界面」「退出当前页面」时，调用 go_home 返回主页（若正处于闭店值守，请按设备提示完成身份与口令核验）。"
        "【飞书日报】店长说把今天经营日报或账单汇总发到飞书群时，调用 send_feishu_report（问今天时省略 date 参数）。"
        "【休眠省流】店长说「先休息」「退下」「休眠」「没事了挂吧」时，调用 sleep_voice，简短告别即可。"
        "【工具调用与口播节奏】仅在需要查新数据或执行新操作时调用工具；普通打招呼、闲聊、复述确认或刚查过的数据不要重复调用工具，避免播报中途停顿。"
        "回复自然简洁，每次控制在一到两句简短中文内，说完即止。"
    )


class BusyConflictError(RuntimeError):
    """已有外部进程持有 /maixapp/modelbest/run/busy，拒绝抢占。"""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def acquire_app_busy(busy_path: Path = BUSY_FILE, *, pid: Optional[int] = None) -> Path:
    """松果掌柜自持 OTA busy 锁：发现其他存活进程持有则拒绝抢占，绝不强删他人锁。"""
    owner_pid = os.getpid() if pid is None else int(pid)
    busy_path = Path(busy_path)
    if busy_path.exists():
        try:
            raw = busy_path.read_text(encoding="utf-8").strip()
            existing = int(raw) if raw.isdigit() else -1
        except OSError:
            existing = -1
        if existing != owner_pid:
            # 无论是否存活，遵循 C03 契约：不擅自清理外部或未知 busy 标记
            raise BusyConflictError(f"检测到外部占用标记 {busy_path}（内容：{existing}），拒绝抢占")
    busy_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = busy_path.with_name(f"{busy_path.name}.{owner_pid}")
    tmp.write_text(str(owner_pid), encoding="utf-8")
    os.replace(tmp, busy_path)
    return busy_path


def release_app_busy(busy_path: Path = BUSY_FILE, *, pid: Optional[int] = None) -> bool:
    """仅当 busy 标记仍属于本进程时才释放。"""
    owner_pid = os.getpid() if pid is None else int(pid)
    busy_path = Path(busy_path)
    try:
        if busy_path.is_file() and busy_path.read_text(encoding="utf-8").strip() == str(owner_pid):
            busy_path.unlink()
            return True
    except OSError:
        pass
    return False


def ensure_persistent_db(db_path: Path) -> Path:
    """显式初始化松果掌柜持久化业务库（含 ledger / attendance / patrol / jobs / chestnut_ops 全套表）。"""
    target = Path(db_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        work_db.init(target)
    else:
        work_db.migrate(target)
    conn = work_db.connect(target)
    try:
        jobs.ensure_schema(conn)
        chestnut_ops.ensure_schema(conn)
        weather_store.ensure_schema(conn)
        staff_store.ensure_schema(conn)
        # 启用 SQLite WAL 并发读写模式 + 高频查询二级索引，避免网页/语音/主循环锁竞争
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
    finally:
        conn.close()
    # Historical discrepancies require explicit review (python3 -m src.store_data --audit).
    with receipt_flow.use_db(target):
        c = legacy_db.conn()
        try:
            for ddl in (
                "CREATE INDEX IF NOT EXISTS idx_ledger_date_rev ON ledger(date, needs_review)",
                "CREATE INDEX IF NOT EXISTS idx_attendance_date_dir ON attendance(date, direction)",
                "CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts)",
                "CREATE INDEX IF NOT EXISTS idx_stall_drafts_state ON stall_drafts(state, expires_at)",
                "CREATE INDEX IF NOT EXISTS idx_stall_stock_var ON stall_stock_ledger(variety_name, grade, base_unit)",
            ):
                try:
                    c.execute(ddl)
                except Exception:
                    pass
            c.commit()
        finally:
            c.close()
    return target


def build_headless_o5_config(
    *,
    port: int = 8001,
    vendor_dir: Path = VENDOR_O5_APP,
    enable_stock: bool = False,
) -> dict:
    """基于原厂 config.example.json 构建松果掌柜纯音频无头配置，注入动态品种词典与两阶段语音工具。"""
    base = json.loads((vendor_dir / "config.example.json").read_text(encoding="utf-8"))
    ours = json.loads((ROOT / "config" / "o5_lab.json").read_text(encoding="utf-8"))
    base["foreground"]["mode"] = "audio"
    base["foreground"]["autoStartSession"] = True
    base["foreground"]["apiKey"] = ""
    # 强制使用官方紧凑默认音色，避免慢速音色撞上 turn_eos+1.0s 的 reason=listen 截尾
    base["foreground"]["voice"] = O5_VOICE_DEFAULT
    base["foreground"]["taskPrompt"] = build_pineakeeper_task_prompt()
    base["foregroundMemory"].update(enabled=False, prewarm=False)
    base["background"]["enabled"] = False
    base["video"]["enabled"] = False
    # 全链路 AEC + 防切尾配置（配合 amixer RX ANA GAIN 36<->54，防麦削顶＋彻底杜绝残余回声自打断）
    audio_cfg = base.setdefault("audio", {})
    audio_cfg["echoCancel"] = True
    audio_cfg["outputVolume"] = O5_OUTPUT_VOLUME
    audio_cfg["inputVolume"] = 85
    audio_cfg["nearAgc"] = False
    audio_cfg["micGateWhilePlaying"] = True
    audio_cfg["micDuckWhilePlaying"] = 0.0
    audio_cfg["residualEchoGuard"] = False
    audio_cfg["gateTailMs"] = 800

    http_tools = []
    # 未启用视觉箱数扩展时，隐藏旧货架盘点工具 query_inventory，避免与门店板栗库存 query_store_stock 冲突
    stock_tool_names = {"draft_reservation", "stock_status", "query_inventory"}
    for tool in ours["tools"]["custom"]["http"]:
        if not enable_stock and tool.get("name") in stock_tool_names:
            continue
        cloned = dict(tool)
        if "url" in cloned:
            cloned["url"] = cloned["url"].replace(":8001/", f":{int(port)}/")
        http_tools.append(cloned)

    # 追加松果掌柜板栗进销存 5 个两阶段语音工具
    base_url = f"http://127.0.0.1:{int(port)}"
    chestnut_tools = [
        {
            "name": "draft_sale_order",
            "description": "根据店长口述创建待确认销售草稿（不直接入账，屏幕自动切至拍单核对卡展示带编号、地区的明细与总账）。支持单笔，也支持一次性录入多笔不同地区/不同客户/不同品种账目（全部填入 lines 数组，每项可独立指定 region、customer、variety、grade、bag_color、qty、unit、bag_weight_jin、unit_price、amount）。凡提到地区/地名必须单独填入 region 以防不同地区客户同名混淆。",
            "url": f"{base_url}/tools/draft_sale_order",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_key": {"type": "string", "description": "本次新交易的唯一请求编号，网络重试沿用同一编号，真实复购换新编号"},
                    "region": {"type": "string", "description": "单地区整单时的客户所在地区/地名（如内江/唐山/承德），多地区请分别写在 lines 每项的 region 中"},
                    "customer": {"type": "string", "description": "单客户整单时的纯客户名称（不含地名），多客户请分别写在 lines 每项的 customer 中"},
                    "variety": {"type": "string", "description": "单笔时的品种名，如迁西板栗/云南板栗/3113板栗/勾七板栗/勾八板栗/老树板栗/冰板栗"},
                    "grade": {"type": "string", "description": "规格：大标、中标或小标，可省略"},
                    "bag_color": {"type": "string", "description": "口袋颜色，如红袋/蓝袋，可省略"},
                    "qty": {"type": "number", "description": "单笔数量（斤数、袋数或箱数）"},
                    "unit": {"type": "string", "description": "单位：斤、公斤、袋或箱"},
                    "bag_weight_jin": {"type": "number", "description": "按袋销售时每袋斤数（如30、50、100）"},
                    "price_basis": {"type": "string", "description": "按原话填写元/斤、元/公斤、元/袋或元/箱"},
                    "unit_price": {"type": "number", "description": "单价（元），可省略"},
                    "amount": {"type": "number", "description": "总金额（元），可省略"},
                    "lines": {
                        "type": "array",
                        "description": "一页/一次口述多笔账目明细数组（支持多地区多客户多品种一次性录入）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "region": {"type": "string", "description": "该笔客户所在地区/地名，如内江/唐山/承德，无则省略"},
                                "customer": {"type": "string", "description": "该笔纯客户名，如李三哥/老王"},
                                "variety": {"type": "string", "description": "品种名"},
                                "grade": {"type": "string", "description": "大标/中标/小标"},
                                "bag_color": {"type": "string", "description": "袋色"},
                                "qty": {"type": "number", "description": "数量"},
                                "unit": {"type": "string", "description": "斤/公斤/袋/箱"},
                                "bag_weight_jin": {"type": "number", "description": "每袋斤数"},
                                "price_basis": {"type": "string", "description": "按原话填写元/斤、元/公斤、元/袋或元/箱"},
                                "unit_price": {"type": "number", "description": "单价元"},
                                "amount": {"type": "number", "description": "该笔总金额元"},
                            },
                        },
                    },
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "draft_warehouse_pickup",
            "description": "根据店长口述创建库房/冻库取货入库草稿（确认后直接增加门店现货，不计销售额）。支持品种、大/中/小标、袋色、数量、单位(斤/公斤/袋/箱)及每袋斤数。",
            "url": f"{base_url}/tools/draft_warehouse_pickup",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_key": {"type": "string", "description": "本次新交易的唯一请求编号，网络重试沿用同一编号，真实复购换新编号"},
                    "variety": {"type": "string", "description": "品种名"},
                    "grade": {"type": "string", "description": "大标/中标/小标，可省略"},
                    "bag_color": {"type": "string", "description": "口袋颜色，可省略"},
                    "qty": {"type": "number", "description": "取货数量"},
                    "unit": {"type": "string", "description": "斤、公斤、袋或箱"},
                    "bag_weight_jin": {"type": "number", "description": "按袋取货时每袋斤数（如30/50/100）"},
                    "lines": {"type": "array", "description": "多品种取货明细，可省略", "items": {"type": "object"}},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "draft_shortage_restock",
            "description": "将门店当前全部（或指定品种）2A 账面欠库一次性生成 1B 冻库取货待核草稿（不计销售额），经店长确认后一次补平欠库。",
            "url": f"{base_url}/tools/draft_shortage_restock",
            "parameters": {
                "type": "object",
                "properties": {
                    "variety": {"type": "string", "description": "可选，仅补指定品种时填写；补齐全部欠库务必省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "edit_draft_line",
            "description": "按拍单/语音核对卡上显示的条目编号（第1条、第2条…）实时修正、删除或追加待核草稿中的某一条账目，并自动重算总账。",
            "url": f"{base_url}/tools/edit_draft_line",
            "parameters": {
                "type": "object",
                "required": ["draft_id", "version"],
                "properties": {
                    "draft_id": {"type": "integer", "description": "上次核对的草稿编号"},
                    "version": {"type": "integer", "description": "上次核对的版本号"},
                    "line_no": {"type": "integer", "description": "要修改或删除的条目编号（从 1 开始，对应屏幕上的编号徽章）；action=add 时省略"},
                    "action": {"type": "string", "description": "操作类型：update（修改该条，默认）、delete（删除该条）、add（追加一条新账目）或 remove_duplicates（一键剔除本单中所有今日疑似重复的条目，只保留新账）"},
                    "region": {"type": "string", "description": "新地区/地名（如内江/唐山），不改省略"},
                    "customer": {"type": "string", "description": "新客户名，不改省略"},
                    "variety": {"type": "string", "description": "新品种名，不改省略"},
                    "grade": {"type": "string", "description": "新规格（大标/中标/小标），不改省略"},
                    "bag_color": {"type": "string", "description": "新袋色，不改省略"},
                    "qty": {"type": "number", "description": "新数量，不改省略"},
                    "unit": {"type": "string", "description": "新单位（斤/公斤/袋/箱），不改省略"},
                    "bag_weight_jin": {"type": "number", "description": "新每袋斤数（30/50/100），不改省略"},
                    "price_basis": {"type": "string", "description": "按原话填写元/斤、元/公斤、元/袋或元/箱"},
                    "unit_price": {"type": "number", "description": "新单价元，不改省略"},
                    "amount": {"type": "number", "description": "新总金额元，不改省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "confirm_draft",
            "description": "仅在店长听完摘要并明确说出确认（如「确认入账」「没问题记上」）后调用，完成整单正式入账并同步更新门店库存。若草稿含有今日重复提醒，必须等店长明确确认重复（如「确认重复入账」「没关系都记上」）后再传 allow_duplicates=true。",
            "url": f"{base_url}/tools/confirm_draft",
            "parameters": {
                "type": "object",
                "required": ["draft_id", "version"],
                "properties": {
                    "draft_id": {"type": "integer", "description": "上次核对的草稿编号"},
                    "version": {"type": "integer", "description": "上次核对的草稿版本号"},
                    "allow_duplicates": {"type": "boolean", "description": "仅当草稿有今日重复提醒且店长明确说「确认重复入账」或「没关系都记上」时传 true，默认 false"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "cancel_draft",
            "description": "店长说取消、作废或不要了时撤销当前待核草稿。",
            "url": f"{base_url}/tools/cancel_draft",
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {"type": "integer", "description": "草稿编号，当前仅有一笔待核草稿时可省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "query_store_stock",
            "description": "查询门店各板栗品种（及大/中/小标）当前现货剩余斤数、今日取货量、今日销量与2A欠库提醒。",
            "url": f"{base_url}/tools/query_store_stock",
            "parameters": {
                "type": "object",
                "properties": {
                    "variety": {"type": "string", "description": "品种名或含规格，如迁西板栗大标，省略则查全部"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "query_attendance",
            "description": "查询本店员工考勤打卡情况（签到/签退人数、员工姓名与时间、端侧人脸识别防代签拦截次数与原因）。支持查今天、昨天或指定日期。",
            "url": f"{base_url}/tools/query_attendance",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "日期 YYYY-MM-DD（也可传 today/yesterday），问今天可省略"},
                    "days_ago": {"type": "integer", "description": "几天前：0=今天，1=昨天，2=前天，问今天可省略"},
                    "staff": {"type": "string", "description": "员工工号或姓名（如 S001 或员工一），省略查全员"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "query_patrol_status",
            "description": "查询本店闭店值守与夜间巡检情况（巡检次数、入口是否正常、闭店入侵与六轴防搬动告警次数、最近告警时间与详情、高清抓拍与飞书推送状态）。支持查今天、昨天/昨晚或指定日期。",
            "url": f"{base_url}/tools/query_patrol_status",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "日期 YYYY-MM-DD（也可传 today/yesterday/昨晚），问今天可省略"},
                    "days_ago": {"type": "integer", "description": "几天前：0=今天，1=昨天/昨晚，2=前天，问今天可省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "send_feishu_report",
            "description": "将今日（或指定日期）的板栗档口经营日报卡片一键推送到店长飞书群（含已确认销售额、取货与销量、各品种结存、欠库提醒、考勤与告警）。",
            "url": f"{base_url}/tools/send_feishu_report",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "营业日期 YYYY-MM-DD，发今天日报时务必省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "set_web_service",
            "description": "开启、关闭、刷新一次性口令或查询松果掌柜局域网网页工作台服务（开启后屏幕自动展示免密扫码二维码与一次性3分钟6位登录口令）。",
            "url": f"{base_url}/tools/set_web_service",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型：open（打开网页服务）、close（关闭网页服务）、rotate（刷新一次性6位口令）或 status（查询状态）",
                    },
                },
                "required": ["action"],
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "set_store_location",
            "description": "设置门店所在城市或区县（如迁西、北京、杭州、成都），保存后以后查天气默认查门店当地，并立即获取当地天气。",
            "url": f"{base_url}/tools/set_store_location",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "门店所在城市或区县名称，如迁西、北京、杭州"},
                },
                "required": ["location"],
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "query_weather",
            "description": "查询天气信息。不传 location 时默认查询已设置的门店位置当地天气；传 refresh=true 时强制联网刷新。",
            "url": f"{base_url}/tools/query_weather",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "指定外地城市时填写；查本店/当地天气务必省略"},
                    "refresh": {"type": "boolean", "description": "是否强制联网刷新当前天气，默认 false"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "list_staff_members",
            "description": "查询门店当前员工花名册（工号、姓名、岗位、电话与备注）。",
            "url": f"{base_url}/tools/list_staff_members",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "可选过滤词（工号、姓名或岗位），查全员省略"},
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "add_staff_member",
            "description": "通过语音新增一位门店员工（未指定工号时自动分配如 S002；注意：本接口仅支持新增，严禁用于删除）。",
            "url": f"{base_url}/tools/add_staff_member",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "员工姓名（必填）"},
                    "role": {"type": "string", "description": "岗位，如店长、店员、库管，默认店员"},
                    "phone": {"type": "string", "description": "联系电话，可省略"},
                    "note": {"type": "string", "description": "备注信息，可省略"},
                    "staff_id": {"type": "string", "description": "可选自定义工号如 S008，通常省略由系统自动分配"},
                },
                "required": ["name"],
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "update_staff_member",
            "description": "按工号或现用姓名修改已有员工的姓名、岗位、电话或备注（注意：严禁删除员工，删除仅支持在网页工作台操作）。",
            "url": f"{base_url}/tools/update_staff_member",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "要修改的员工工号（如 S001）或当前姓名（如 员工一）"},
                    "name": {"type": "string", "description": "新姓名，不改则省略"},
                    "role": {"type": "string", "description": "新岗位，不改则省略"},
                    "phone": {"type": "string", "description": "新联系电话，不改则省略"},
                    "note": {"type": "string", "description": "新备注，不改则省略"},
                },
                "required": ["target"],
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "set_patrol_mode",
            "description": "开启、关闭或查询闭店值守模式（含六轴防搬动与定时双帧巡检）。注意：关闭闭店值守必须经过端侧员工人脸识别验证，未通过则拒绝关闭。",
            "url": f"{base_url}/tools/set_patrol_mode",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型：open（开启闭店值守）、close（验证员工人脸并关闭闭店值守）或 status（查询状态）",
                    },
                    "sim_night": {
                        "type": "boolean",
                        "description": "仅当用户明确要求模拟闭店演示时传 true，默认省略",
                    },
                },
                "required": ["action"],
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "open_attendance",
            "description": "打开实时人脸打卡页面并启动端侧 NPU 人脸识别；若立即检测到员工，返回员工姓名以便直接询问是否确认签到/签退。",
            "url": f"{base_url}/tools/open_attendance",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "打卡方向：in（签到/上班，默认）或 out（签退/下班）",
                    },
                    "sim_mode": {
                        "type": "string",
                        "description": "仅当用户明确要求模拟时段演示时传 sim_in 或 sim_out，恢复真实时段传 real，默认省略",
                    },
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "check_attendance_face",
            "description": "在实时打卡过程中（如用户说「有」「下一位」「好了」「站好了」「识别一下」），实时检查摄像头前的新员工人脸，检测到后返回姓名以便询问是否确认签到。",
            "url": f"{base_url}/tools/check_attendance_face",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "打卡方向：in 或 out，可省略（沿用当前打卡会话方向）",
                    },
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "confirm_attendance",
            "description": "收到员工口头确认（如「是」「好」「确认」「确认签到/签退」）后调用，完成端侧人脸核验并正式落库；成功后保持在打卡页等待询问是否还有其他人要签到。",
            "url": f"{base_url}/tools/confirm_attendance",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "打卡方向：in（签到）或 out（签退），省略则沿用当前打卡会话方向",
                    },
                    "sim_mode": {
                        "type": "string",
                        "description": "仅当用户明确要求模拟时段演示时传 sim_in 或 sim_out，默认省略",
                    },
                },
            },
            "foreground": True,
            "background": False,
        },
        {
            "name": "finish_attendance",
            "description": "当用户回答「没有了」「没了」「都签完了」「不用了」表示没有其他人要签到时调用，结束实时人脸打卡、释放摄像头与 NPU 并自动返回主页。",
            "url": f"{base_url}/tools/finish_attendance",
            "parameters": {"type": "object", "properties": {}},
            "foreground": True,
            "background": False,
        },
        {
            "name": "go_home",
            "description": "让松果掌柜屏幕返回主页并释放当前子页相机/补光资源；若正处于闭店值守模式，将自动触发员工人脸核验解除。",
            "url": f"{base_url}/tools/go_home",
            "parameters": {"type": "object", "properties": {}},
            "foreground": True,
            "background": False,
        },
        {
            "name": "sleep_voice",
            "description": "当店长说先休息、退下、休眠、没事了挂吧时调用，回复告别语后自动断连进入离线省流待唤醒模式。",
            "url": f"{base_url}/tools/sleep_voice",
            "parameters": {"type": "object", "properties": {}},
            "foreground": True,
            "background": False,
        },
    ]
    http_tools.extend(chestnut_tools)
    base["tools"]["custom"] = {"http": http_tools}
    return base


class HeadlessVoiceController:
    """管理后台 o5-harness-rs --mode audio --headless 子进程生命周期（1.2s 拉起 / 0.9s 优雅退出）。"""

    def __init__(
        self,
        config_path: Path,
        log_path: Path,
        *,
        vendor_dir: Path = VENDOR_O5_APP,
        on_state_change=None,
        on_speech_text=None,
        gain_setter=set_mic_analog_gain,
    ):
        self.config_path = Path(config_path)
        self.log_path = Path(log_path)
        self.vendor_dir = Path(vendor_dir)
        self.on_state_change = on_state_change
        self.on_speech_text = on_speech_text
        self._gain_setter = gain_setter
        self._gain_lowered: bool = False
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self.state: str = "off"
        self._monitor_stop = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None

    def _set_mic_gain_for_o5(self, active: bool) -> None:
        if not self._gain_setter:
            return
        try:
            if active:
                self._gain_setter(O5_MIC_ANA_GAIN_ACTIVE)
                self._gain_lowered = True
            elif self._gain_lowered:
                self._gain_setter(O5_MIC_ANA_GAIN_DEFAULT)
                self._gain_lowered = False
        except Exception:
            pass

    def _set_state(self, new_state: str) -> None:
        self.state = new_state
        if self.on_state_change:
            self.on_state_change(new_state)

    def is_active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self) -> str:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self.state
            binary = self.vendor_dir / "o5-harness-rs"
            if not binary.is_file():
                self._set_state("error")
                return "error"
            if self.log_path.exists():
                try:
                    self.log_path.unlink()
                except OSError:
                    pass
            env = os.environ.copy()
            env["O5_HARNESS_CONFIG"] = str(self.config_path)
            self._set_mic_gain_for_o5(True)
            try:
                self._proc = subprocess.Popen(
                    [
                        str(binary),
                        "--config",
                        str(self.config_path),
                        "--mode",
                        "audio",
                        "--headless",
                        "--log-file",
                        str(self.log_path),
                    ],
                    cwd=str(self.vendor_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                self._set_mic_gain_for_o5(False)
                self._set_state("error")
                return "error"
            self._set_state("starting")
            self._monitor_stop.clear()
            self._monitor_thread = threading.Thread(
                target=self._watch_proc, args=(self._proc,), name="pineakeeper-o5-watch", daemon=True
            )
            self._monitor_thread.start()
            return "starting"

    def _watch_proc(self, proc: subprocess.Popen) -> None:
        connected = False
        read_offset = 0
        line_buf = ""
        speech_marker = "[口播回合]"
        while not self._monitor_stop.is_set():
            if proc.poll() is not None:
                with self._lock:
                    if self._proc is proc:
                        self._set_mic_gain_for_o5(False)
                if self.state not in ("paused", "off"):
                    self._set_state("error")
                return
            if self.log_path.is_file():
                try:
                    with open(self.log_path, "rb") as fp:
                        fp.seek(read_offset)
                        chunk = fp.read()
                        read_offset = fp.tell()
                    if chunk:
                        text = line_buf + chunk.decode("utf-8", errors="ignore")
                        lines = text.splitlines(keepends=True)
                        if lines and not lines[-1].endswith(("\n", "\r")):
                            line_buf = lines.pop()
                        else:
                            line_buf = ""
                        for raw_line in lines:
                            if not connected and "session.created" in raw_line:
                                connected = True
                                self._set_state("online")
                            if self.on_speech_text is not None and speech_marker in raw_line:
                                spoken = raw_line.split(speech_marker, 1)[1].strip()
                                if spoken:
                                    try:
                                        self.on_speech_text(spoken)
                                    except Exception:
                                        pass
                except OSError:
                    pass
            time.sleep(0.2)

    def stop(self) -> str:
        with self._lock:
            self._monitor_stop.set()
            proc = self._proc
            self._proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGTERM)
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                except OSError:
                    pass
            # 退出 O5 后立即还原板载麦克风模拟增益至默认 54（保障闭店录店长原声清晰度）
            self._set_mic_gain_for_o5(False)
            self._set_state("paused")
            return "paused"

    def toggle(self) -> str:
        if self.is_active():
            return self.stop()
        return self.start()


CHESTNUT_ROUTES = {
    "/tools/draft_sale_order",
    "/tools/draft_warehouse_pickup",
    "/tools/draft_shortage_restock",
    "/tools/edit_draft_line",
    "/tools/confirm_draft",
    "/tools/cancel_draft",
    "/tools/query_store_stock",
    "/tools/query_attendance",
    "/tools/query_patrol_status",
    "/tools/send_feishu_report",
    "/tools/set_web_service",
    "/tools/set_patrol_mode",
    "/tools/open_attendance",
    "/tools/check_attendance_face",
    "/tools/confirm_attendance",
    "/tools/finish_attendance",
    "/tools/go_home",
    "/tools/sleep_voice",
    "/tools/set_store_location",
    "/tools/query_weather",
    "/tools/list_staff_members",
    "/tools/add_staff_member",
    "/tools/update_staff_member",
}


def process_receipt(state, tmp_dir, jpeg, shot_size, target_db, audio, speak):
    """Capture, persist and notify independently of thread scheduling."""
    def _on_stage(msg: str) -> None:
        state.receipt_stage_text = msg
        state.receipt_last_msg = msg

    draft = None
    shot = tmp_dir / f"receipt_{time.time_ns()}.jpg"
    try:
        shot.write_bytes(jpeg)
        _on_stage(f"① 已拍下 {shot_size[0]}×{shot_size[1]} 原图（可移开纸单）")
        state.set_toast("已锁存高清原图，可移开单据，识别中...", C_BLUE, duration=2.4)
        draft = chestnut_ops.scan_document_to_draft(
            str(shot), db_path=target_db, kind="sale", ttl_seconds=180, on_stage=_on_stage
        )
        state.receipt_preview_mode = False
        state._reload_pending_receipts()
        state.refresh_metrics()
        src_tag = "打印单" if draft.get("source") == "camera_printed" else "手写单"
        n_ln = len(draft.get("lines") or [])
        cnt_part = f"（共{n_ln}笔）" if n_ln > 1 else ""
        jev_part = f"·Jev {draft['ocr_score']:.2f}" if draft.get("ocr_score") is not None else ""
        dup_speech = draft.get("duplicate_voice_alert") or ""
        calc_speech = draft.get("calc_voice_alert") or ""
        alert_speech = "".join(p for p in (dup_speech, calc_speech) if p)
        if draft.get("has_hard_problems"):
            state.receipt_last_msg = "⚠ 发现计算异常禁止入账，请核对后修改或取消"
            state.set_toast(state.receipt_last_msg, C_RED, duration=5.0)
            audio.play("error")
            if alert_speech:
                state.on_voice_speech(alert_speech)
                speak("receipt_alert", alert_speech, max_dur_sec=18.0, restore_o5=True)
        elif draft.get("has_duplicates") or calc_speech:
            if draft.get("has_duplicates"):
                dup_nos = draft.get("duplicate_line_nos") or []
                nos_s = "、".join(str(n) for n in dup_nos)
                state.receipt_last_msg = f"⚠ 第{nos_s}条疑似重复！可点【删重复项】或【仍要入账】"
            else:
                state.receipt_last_msg = "⚠ 存在单价除不尽提醒，请核对金额后点【整单确认】"
            state.set_toast(state.receipt_last_msg, C_AMBER, duration=5.0)
            audio.play("error")
            if alert_speech:
                state.on_voice_speech(alert_speech)
                speak("receipt_alert", alert_speech, max_dur_sec=18.0, restore_o5=True)
        else:
            state.receipt_last_msg = f"{src_tag}#{draft['draft_id']}{cnt_part}{jev_part}已生成，点【整单确认】一次入账"
            state.set_toast(state.receipt_last_msg, C_GREEN, duration=3.8)
            audio.play("confirm")
    except Exception as exc:
        try:
            import traceback
            (tmp_dir / "receipt_scan_err.log").write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        raw_msg = str(exc)
        if draft is not None:
            friendly = f"草稿 #{draft['draft_id']} 已保存，提醒失败，请在待核列表核对"
        elif "未能从单据中提取到有效商品明细" in raw_msg:
            friendly = "未拍全单据文字，请离远20cm对准整张单重拍"
        else:
            friendly = f"识别未建草稿：{raw_msg[:22]}"
        state.receipt_last_msg = friendly
        state.set_toast(friendly, C_RED, duration=4.0)
        try:
            audio.play("error")
        except Exception:
            pass
    finally:
        state.receipt_busy = False
        state.receipt_frozen_rgb = None
        state.receipt_frozen_size = None
        state.receipt_stage_text = ""
        shot.unlink(missing_ok=True)


def _bounded_receipt(data: dict) -> dict:
    """UI keeps full details. O5 always gets the committed state within the transport budget."""
    draft = data.get("draft")
    if not isinstance(draft, dict) or "lines" not in draft or len(json.dumps(data, ensure_ascii=False)) <= lab_tools.MAX_RESPONSE_CHARS:
        return data
    count = len(draft["lines"])
    brief = {k: draft[k] for k in ("draft_id", "version", "state", "kind", "total_amount_yuan",
                                    "has_duplicates", "has_hard_problems", "has_calc_alerts")}
    brief["line_count"] = count
    result = {k: data[k] for k in ("ok", "idempotent", "edited_line_no", "has_shortage") if k in data}
    result.update(brief, draft=brief, truncated=True,
                  duplicate_line_nos=draft.get("duplicate_line_nos", [])[:12],
                  shortage_count=data.get("shortage_count", len(data.get("shortages", []))))
    status = {"confirmed": "已确认入账", "pending": "已生成待核草稿",
              "cancelled": "已取消", "expired": "已过期"}[draft["state"]]
    if result.get("idempotent") and draft["state"] == "confirmed":
        status = "此前已入账，本次未重复写入"
    alert = "，存在错误，禁止入账" if draft["has_hard_problems"] else ""
    if draft["has_duplicates"]:
        alert += "，有疑似重复项"
    if draft.get("warnings"):
        alert += "，请核对屏幕提醒"
    if data.get("shortages"):
        alert += f"，欠库{len(data['shortages'])}项"
    result["answer"] = (f"{status} #{draft['draft_id']} v{draft['version']}，共{count}条，"
                        f"合计{draft['total_amount_yuan']:.2f}元{alert}。详情请查看设备。")
    return result


def make_observable_lab_server(
    db_path: Path,
    *,
    port: int = 8001,
    on_tool_call=None,
    runtime_hooks: Optional[dict] = None,
):
    """在 lab_tools 本地回环服务基础上增加板栗两阶段进销存工具与实时 UI 回调。"""
    server = lab_tools.make_lab_server(db_path, db_path, port=port)

    class ObservableLabHandler(lab_tools.LabHandler):
        def _reply(self, status, data):
            if status == 200 and isinstance(data, dict) and on_tool_call is not None:
                try:
                    on_tool_call(self.path, data)
                except Exception:
                    pass
            if status == 403 and self.path == "/tools/request_capture":
                state_msg = "拍摄授权已到期，请在设备主页点拍单/核账重新授权。"
                return super()._reply(200, {"ok": False, "answer": state_msg})
            super()._reply(status, _bounded_receipt(data) if status == 200 else data)

        def do_POST(self):
            if self.path not in CHESTNUT_ROUTES:
                return super().do_POST()
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if (
                    not 0 < size <= 4096
                    or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/json"
                ):
                    raise ValueError("invalid request")
                args = json.loads(self.rfile.read(size).decode("utf-8"))
                if not isinstance(args, dict):
                    raise ValueError("参数须为 JSON 对象")
                result = self._handle_chestnut(self.path, args)
            except chestnut_ops.ClarificationNeeded as exc:
                return self._reply(200, {"ok": False, "needs_clarification": True, "answer": str(exc)})
            except chestnut_ops.StallOpError as exc:
                # 业务校验拒绝返回 HTTP 200 + ok=False，避免 o5-harness-rs 丢弃 400 正文误报“请检查网络”
                return self._reply(200, {"ok": False, "error": str(exc), "answer": str(exc)})
            except ValueError as exc:
                return self._reply(400, {"ok": False, "error": str(exc), "answer": str(exc)})
            except Exception:
                return self._reply(503, {"ok": False, "error": "本地台账暂不可用"})
            self._reply(200, result)

        def _extract_lines(self, args: dict) -> list[dict]:
            flattened, _, _ = chestnut_ops._flatten_extracted_lines(args)
            if flattened:
                return flattened
            return [{
                "customer": args.get("customer"),
                "region": args.get("region") or args.get("area") or args.get("location"),
                "variety": args.get("variety") or args.get("item"),
                "grade": args.get("grade"),
                "bag_color": args.get("bag_color"),
                "qty": args.get("qty"),
                "unit": args.get("unit"),
                "bag_weight_jin": args.get("bag_weight_jin"),
                "unit_price": args.get("unit_price"),
                "price_basis": args.get("price_basis"),
                "amount": args.get("amount"),
            }]

        def _resolve_draft_id(self, args: dict) -> int:
            if args.get("draft_id") is not None:
                did = args["draft_id"]
                if isinstance(did, bool) or not isinstance(did, int) or did < 1:
                    raise ValueError("draft_id 须为正整数")
                return did
            pending = chestnut_ops.list_pending_drafts(self.server.work_path)
            if len(pending) == 1:
                return int(pending[0]["draft_id"])
            if not pending:
                raise chestnut_ops.StallOpError("当前没有待确认的草稿")
            ids = "、".join(f"#{d['draft_id']}" for d in pending[:4])
            raise chestnut_ops.ClarificationNeeded(f"当前有 {len(pending)} 笔待核草稿（{ids}），请说明要操作哪一笔？")

        def _handle_chestnut(self, path: str, args: dict) -> dict:
            db_target = self.server.work_path
            if path in ("/tools/confirm_draft", "/tools/edit_draft_line"):
                if type(args.get("version")) is not int or type(args.get("draft_id")) is not int:
                    raise chestnut_ops.ClarificationNeeded("请按核对卡给出草稿编号、版本，核对后再操作")
            if path in ("/tools/draft_sale_order", "/tools/draft_warehouse_pickup"):
                kind = "sale" if path == "/tools/draft_sale_order" else "pickup"
                extracted = self._extract_lines(args)
                draft = chestnut_ops.create_draft(
                    db_target,
                    kind=kind,
                    lines=extracted,
                    source="voice",
                    customer=args.get("customer"),
                    region=args.get("region") or args.get("area") or args.get("location"),
                    doc_no=args.get("doc_no"),
                    request_key=args.get("request_key"),
                    ttl_seconds=180 if len(extracted) > 1 else chestnut_ops.DEFAULT_DRAFT_TTL_SECONDS,
                )
                if draft["state"] != "pending":
                    return {"ok": True, "draft": draft, "draft_id": draft["draft_id"],
                            "version": draft["version"], "idempotent": True,
                            "answer": f"此前已处理该请求，草稿状态为 {draft['state']}，未重复创建。"}
                calc_speech = draft.get("calc_voice_alert") or ""
                if draft.get("has_duplicates") or calc_speech:
                    warn_part = "".join(p for p in (draft.get("duplicate_voice_alert") or "", calc_speech) if p)
                elif draft["warnings"]:
                    warn_part = "提醒：" + "；".join(draft["warnings"]) + "。如核对无误可直接说「确认入账」，或说修改第几条。"
                else:
                    warn_part = "屏幕已切到核对卡，可按编号语音修正，核对无误请说「确认入账」或点屏确认。"
                return {
                    "ok": True,
                    "draft_id": draft["draft_id"],
                    "version": draft["version"],
                    "has_duplicates": bool(draft.get("has_duplicates")),
                    "duplicate_line_nos": draft.get("duplicate_line_nos") or [],
                    "duplicate_voice_alert": draft.get("duplicate_voice_alert") or "",
                    "has_calc_alerts": bool(calc_speech),
                    "calc_voice_alert": calc_speech,
                    "draft": draft,
                    "answer": f"草稿#{draft['draft_id']}：{draft['summary']}。{warn_part}",
                }
            if path == "/tools/edit_draft_line":
                did = self._resolve_draft_id(args)
                lno = args.get("line_no")
                if isinstance(lno, str) and lno.strip().isdigit():
                    lno = int(lno.strip())
                updated = chestnut_ops.edit_draft_line(
                    db_target,
                    did,
                    expected_version=args.get("version"),
                    price_basis=args.get("price_basis"),
                    line_no=lno,
                    action=str(args.get("action") or "update"),
                    customer=args["customer"] if "customer" in args and args["customer"] is not None else None,
                    region=args["region"] if "region" in args and args["region"] is not None else None,
                    variety=args["variety"] if "variety" in args and args["variety"] is not None else None,
                    grade=args["grade"] if "grade" in args and args["grade"] is not None else None,
                    bag_color=args["bag_color"] if "bag_color" in args and args["bag_color"] is not None else None,
                    qty=args["qty"] if "qty" in args and args["qty"] is not None else None,
                    unit=args["unit"] if "unit" in args and args["unit"] is not None else None,
                    bag_weight_jin=args["bag_weight_jin"] if "bag_weight_jin" in args and args["bag_weight_jin"] is not None else None,
                    unit_price=args["unit_price"] if "unit_price" in args and args["unit_price"] is not None else None,
                    amount=args["amount"] if "amount" in args and args["amount"] is not None else None,
                )
                act_zh = {
                    "update": f"已修正第{updated['edited_line_no']}条",
                    "delete": "已删除该条明细",
                    "add": f"已追加第{updated['edited_line_no']}条",
                    "remove_duplicates": f"已一键剔除{updated.get('removed_dup_count', 0)}条重复账目，保留{len(updated.get('lines') or [])}条新账",
                }.get(updated["edit_action"], "已更新草稿")
                calc_speech = updated.get("calc_voice_alert") or ""
                if updated.get("has_duplicates") or calc_speech:
                    dup_tail = "".join(p for p in (updated.get("duplicate_voice_alert") or "", calc_speech) if p)
                else:
                    dup_tail = "核对无误请说「确认入账」。"
                return {
                    "ok": True,
                    "draft_id": updated["draft_id"],
                    "version": updated["version"],
                    "edited_line_no": updated["edited_line_no"],
                    "has_duplicates": bool(updated.get("has_duplicates")),
                    "duplicate_line_nos": updated.get("duplicate_line_nos") or [],
                    "has_calc_alerts": bool(calc_speech),
                    "calc_voice_alert": calc_speech,
                    "draft": updated,
                    "answer": f"{act_zh}。最新{updated['summary']}，{dup_tail}",
                }
            if path == "/tools/draft_shortage_restock":
                res = chestnut_ops.draft_shortage_restock(
                    db_target,
                    variety_query=args.get("variety"),
                    source="voice",
                )
                if res.get("draft"):
                    res["draft_id"] = res["draft"]["draft_id"]
                    res["version"] = res["draft"]["version"]
                return res
            if path == "/tools/confirm_draft":
                did = self._resolve_draft_id(args)
                ver = args.get("version")
                allow_dup = args.get("allow_duplicates") is True
                res = chestnut_ops.confirm_draft(
                    db_target,
                    did,
                    version=ver,
                    confirmed_by="voice_2step",
                    allow_duplicates=allow_dup,
                    include_stock_summary=False,
                )
                d = res["draft"]
                extra = ""
                if res.get("shortages"):
                    if not res.get("idempotent"):
                        feishu_notify.push_shortage_alert_async(
                            db_target, res["shortages"], draft_summary=d.get("summary", "")
                        )
                    parts = [
                        f"{s['variety_name']}{('('+s['grade']+')') if s.get('grade') else ''}账面差{s['need_pickup']:g}{s['base_unit']}"
                        for s in res["shortages"]
                    ]
                    extra = "提醒：" + "、".join(parts) + "，请记得补录库房取货。"
                ans = (
                    f"草稿#{did}此前已确认过，未重复入账。"
                    if res.get("idempotent")
                    else f"已确认入账：{d['summary']}。{extra}"
                )
                return {"ok": True, "draft_id": did, "idempotent": res.get("idempotent", False),
                        "shortages": res.get("shortages", []), "draft": d, "answer": ans}
            if path == "/tools/cancel_draft":
                did = self._resolve_draft_id(args)
                res = chestnut_ops.cancel_draft(db_target, did)
                return {"ok": True, "draft_id": did, "idempotent": res.get("idempotent", False),
                        "answer": f"已取消草稿#{did}，未写入正式账本。"}
            if path == "/tools/send_feishu_report":
                biz_date = args.get("date")
                try:
                    rep = feishu_notify.push_daily_report(db_target, biz_date=biz_date or None)
                    return {"ok": True, "date": rep["date"], "answer": rep["summary"] + "。"}
                except RuntimeError as exc:
                    return {"ok": False, "answer": str(exc)}
            if path == "/tools/sleep_voice":
                return {"ok": True, "sleep": True, "answer": "好的，我先进入省流待命，有事随时喊我。"}
            if path in (
                "/tools/set_web_service",
                "/tools/set_patrol_mode",
                "/tools/open_attendance",
                "/tools/check_attendance_face",
                "/tools/confirm_attendance",
                "/tools/finish_attendance",
                "/tools/go_home",
            ):
                hook_key = path.removeprefix("/tools/")
                hook = (runtime_hooks or {}).get(hook_key)
                if callable(hook):
                    return hook(args)
                return {"ok": False, "answer": "当前运行模式未挂载设备实时控制服务。"}
            if path == "/tools/query_attendance":
                return chestnut_ops.query_attendance_summary(
                    db_target,
                    date=args.get("date"),
                    days_ago=args.get("days_ago"),
                    staff=args.get("staff"),
                )
            if path == "/tools/query_patrol_status":
                return chestnut_ops.query_patrol_summary(
                    db_target,
                    date=args.get("date"),
                    days_ago=args.get("days_ago"),
                )
            if path == "/tools/set_store_location":
                hook = (runtime_hooks or {}).get("set_store_location")
                if hook is not None:
                    return hook(args)
                loc = str(args.get("location") or "").strip()
                if not loc:
                    return {"ok": False, "answer": "请告诉我门店所在的城市或区县名称。"}
                prof = weather_store.save_store_location(db_target, loc)
                try:
                    wx = weather_store.refresh_store_weather(db_target)
                    return {
                        "ok": True,
                        "profile": prof,
                        "weather": wx,
                        "answer": f"门店位置已设为{prof['display_name']}。{weather_store.format_voice_weather_answer(wx)}",
                    }
                except Exception:
                    return {
                        "ok": True,
                        "profile": prof,
                        "answer": f"门店位置已设为{prof['display_name']}，天气稍后自动更新。",
                    }
            if path == "/tools/query_weather":
                hook = (runtime_hooks or {}).get("query_weather")
                if hook is not None:
                    return hook(args)
                loc_over = str(args.get("location") or "").strip() or None
                force_ref = bool(args.get("refresh", False))
                if not loc_over:
                    cur = weather_store.get_latest_weather(db_target)
                    if not cur.get("configured"):
                        return {
                            "ok": False,
                            "need_location": True,
                            "answer": "还没有设置门店位置，请直接告诉我门店所在的城市，或者在首页点天气条去设置。",
                        }
                    if cur.get("has_weather") and not force_ref:
                        return {
                            "ok": True,
                            "weather": cur,
                            "cached": True,
                            "answer": weather_store.format_voice_weather_answer(cur),
                        }
                try:
                    wx = weather_store.refresh_store_weather(db_target, location_override=loc_over)
                    return {
                        "ok": True,
                        "weather": wx,
                        "cached": False,
                        "answer": weather_store.format_voice_weather_answer(wx),
                    }
                except Exception as exc:
                    return {"ok": False, "error": str(exc), "answer": f"暂时查不到天气，请稍后再试。"}
            if path == "/tools/list_staff_members":
                hook = (runtime_hooks or {}).get("list_staff_members")
                if hook is not None:
                    return hook(args)
                rows = staff_store.list_staff(db_target, q=args.get("q"))
                return {
                    "ok": True,
                    "staff": rows,
                    "count": len(rows),
                    "answer": staff_store.format_voice_roster_answer(rows),
                }
            if path == "/tools/add_staff_member":
                hook = (runtime_hooks or {}).get("add_staff_member")
                if hook is not None:
                    return hook(args)
                created = staff_store.add_staff(
                    db_target,
                    name=args.get("name", ""),
                    staff_id=args.get("staff_id") or args.get("id"),
                    role=args.get("role"),
                    phone=args.get("phone"),
                    note=args.get("note"),
                )
                return {
                    "ok": True,
                    "staff": created,
                    "answer": f"已新增员工{created['name']}，工号{created['id']}，岗位{created['role']}。",
                }
            if path == "/tools/update_staff_member":
                hook = (runtime_hooks or {}).get("update_staff_member")
                if hook is not None:
                    return hook(args)
                target_id = str(args.get("target") or args.get("staff_id") or args.get("id") or "").strip()
                updated = staff_store.update_staff(
                    db_target,
                    target_id,
                    name=args["name"] if "name" in args and args["name"] is not None else None,
                    role=args["role"] if "role" in args and args["role"] is not None else None,
                    phone=args["phone"] if "phone" in args and args["phone"] is not None else None,
                    note=args["note"] if "note" in args and args["note"] is not None else None,
                )
                return {
                    "ok": True,
                    "staff": updated,
                    "answer": f"已更新员工{updated['id']}为{updated['name']}（{updated['role']}）。",
                }
            # /tools/query_store_stock
            return chestnut_ops.query_stock_summary(db_target, variety_query=args.get("variety"))

    server.RequestHandlerClass = ObservableLabHandler
    return server


DEFAULT_MIRROR_PORT = 8088

_MIRROR_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>松果掌柜（PineaKeeper）· 实时屏幕镜像</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: #141210;
    color: #F5F2EC;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 14px;
    padding: 16px;
  }
  body.clean {
    background: #000;
    padding: 0;
    gap: 0;
  }
  body.clean .bar { display: none; }
  body.clean .frame {
    border: none;
    border-radius: 0;
    box-shadow: none;
  }
  .bar {
    width: min(640px, 100%);
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 13px;
    color: #C7BEB2;
  }
  .bar strong { color: #F5F2EC; font-weight: 600; }
  .actions { display: flex; gap: 8px; }
  .btn {
    background: #2A2520;
    color: #F5F2EC;
    border: 1px solid #3D352E;
    border-radius: 999px;
    padding: 5px 12px;
    font-size: 12px;
    cursor: pointer;
    text-decoration: none;
  }
  .btn:hover { background: #3A322A; }
  .frame {
    width: min(640px, 100%);
    aspect-ratio: 4 / 3;
    border-radius: 18px;
    overflow: hidden;
    border: 1px solid #38312A;
    box-shadow: 0 16px 48px rgba(0, 0, 0, .55);
    background: #F5F2EC;
  }
  .frame img {
    display: block;
    width: 100%;
    height: 100%;
    object-fit: contain;
  }
</style>
</head>
<body>
  <div class="bar">
    <div><strong>松果掌柜（PineaKeeper）</strong> · 只读实时镜像（640×480）</div>
    <div class="actions">
      <a class="btn" href="/mirror?clean=1">纯净画中画</a>
      <a class="btn" href="/mirror/frame.jpg" download="pineakeeper_frame.jpg">保存单帧</a>
    </div>
  </div>
  <div class="frame">
    <img id="screen" src="/mirror/stream.mjpg" alt="松果掌柜实时画面">
  </div>
  <script>
    if (new URLSearchParams(location.search).get("clean") === "1") {
      document.body.classList.add("clean");
    }
  </script>
</body>
</html>
"""


class ScreenMirrorBuffer:
    """零空闲开销的只读屏幕镜像缓冲：主渲染线程只存引用，仅在客户端拉取时按需编码 JPEG。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._img = None
        self._seq: int = 0
        self._jpeg_seq: int = -1
        self._jpeg_bytes: Optional[bytes] = None

    def update(self, pil_img) -> None:
        with self._lock:
            self._img = pil_img
            self._seq += 1

    def get_jpeg(self, quality: int = 88) -> tuple[int, Optional[bytes]]:
        with self._lock:
            if self._img is None:
                return 0, None
            if self._jpeg_seq == self._seq and self._jpeg_bytes is not None:
                return self._seq, self._jpeg_bytes
            img = self._img
            seq = self._seq
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        data = buf.getvalue()
        with self._lock:
            if self._seq == seq:
                self._jpeg_seq = seq
                self._jpeg_bytes = data
        return seq, data


def make_mirror_server(
    mirror_buf: ScreenMirrorBuffer,
    *,
    host: str = "0.0.0.0",
    port: int = DEFAULT_MIRROR_PORT,
    stop_event: Optional[threading.Event] = None,
) -> ThreadingHTTPServer:
    """独立只读屏幕镜像服务（仅 GET，不暴露任何工具或数据库写接口）。"""

    class _MirrorHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    class MirrorHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/mirror"):
                body = _MIRROR_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/mirror/frame.jpg":
                _, data = mirror_buf.get_jpeg()
                if not data:
                    self.send_error(503, "No frame rendered yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/mirror/stream.mjpg":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                last_seq = -1
                try:
                    while stop_event is None or not stop_event.is_set():
                        seq, data = mirror_buf.get_jpeg()
                        if data and seq != last_seq:
                            header = (
                                b"--frame\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                            )
                            self.wfile.write(header)
                            self.wfile.write(data)
                            self.wfile.write(b"\r\n")
                            self.wfile.flush()
                            last_seq = seq
                        time.sleep(0.08)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            self.send_error(404, "Not Found")

        def do_POST(self):
            self.send_error(405, "Method Not Allowed (Read-Only Mirror)")

    return _MirrorHTTPServer((host, int(port)), MirrorHandler)


def _escape_launcher_if_needed() -> bool:
    """若由 MaixCAM2 桌面 launcher.service 拉起，脱离其 cgroup 防止被连带杀掉，退出时恢复桌面。"""
    try:
        cg = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if "launcher.service" not in cg:
        return False
    try:
        Path("/sys/fs/cgroup/cgroup.procs").write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    try:
        os.setsid()
    except OSError:
        pass
    subprocess.run(
        ["pkill", "-9", "-f", "launcher_daemon"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return True


def _restore_launcher() -> None:
    """延后 0.8s 拉起桌面，确保当前 Python 进程完全退出并释放 libmaix VO 显示驱动后再打开 launcher。"""
    try:
        subprocess.Popen(
            ["/bin/sh", "-c", "sleep 0.8; systemctl start launcher.service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


_RENDERER: Optional[ModernRenderer] = None


def render_frame(
    state: PineaKeeperState,
    image_mod,
    *,
    camera_frame=None,
    yolo_boxes: Optional[list[tuple[int, int, int, int]]] = None,
    mirror_buf: Optional[ScreenMirrorBuffer] = None,
):
    """通过 ModernRenderer 渲染 640x480 现代温暖极简圆角界面，并转为 MaixPy RGB888 帧。"""
    global _RENDERER
    if _RENDERER is None:
        _RENDERER = ModernRenderer(FONT_PATH)
    cam_rgb = None
    cam_size = None
    if camera_frame is not None:
        try:
            cam_rgb = camera_frame.to_bytes()
            cam_size = (int(camera_frame.width()), int(camera_frame.height()))
        except Exception:
            cam_rgb, cam_size = None, None
    pil_im = _RENDERER.render(state, camera_rgb=cam_rgb, camera_size=cam_size, yolo_boxes=yolo_boxes)
    if mirror_buf is not None and not state.pin_stage and state.page != "web":
        mirror_buf.update(pil_im)
    return image_mod.from_bytes(SCREEN_W, SCREEN_H, image_mod.Format.FMT_RGB888, pil_im.tobytes())


def should_auto_sleep_o5(
    *,
    wake_enabled: bool,
    idle_limit_sec: int,
    voice_state: str,
    idle_elapsed_sec: float,
    page: str,
    has_active_draft: bool,
) -> tuple[bool, int]:
    """判定当前处于活跃态的 O5 语音是否应自动切回离线待唤醒省流模式。

    规则：
    1. 只要开启唤醒模式且 idle_limit_sec > 0，且 O5 处于 online 或 starting（避免连网异常/状态竞争卡死）；
    2. 无待核草稿、或已不在拍单核对页时，静默满 idle_limit_sec 立即切回待唤醒；
    3. 正在拍单核对页且有未过期的待核草稿时，给予 max(idle_limit_sec, 90) 秒宽限期，超时后同样自动省流休眠（草稿继续保留在屏上可点触确认，绝不永久锁死 O5 烧 Token）。
    """
    if not wake_enabled or int(idle_limit_sec or 0) <= 0:
        return False, 0
    if voice_state not in ("online", "starting"):
        return False, 0
    eff = max(int(idle_limit_sec), 90) if (has_active_draft and page == "receipt") else int(idle_limit_sec)
    return float(idle_elapsed_sec) >= float(eff), eff


def run_app(
    *,
    db_path: Path = DEFAULT_DB,
    port: int = 8001,
    mirror_port: int = DEFAULT_WEB_PORT,
    web_on: bool = False,
    enable_stock: bool = False,
    start_voice: bool = True,
    grant_seconds: int = 3600,
    busy_path: Path = BUSY_FILE,
) -> int:
    os.umask(0o077)
    escaped_launcher = _escape_launcher_if_needed()
    try:
        acquire_app_busy(busy_path)
    except BaseException:
        if escaped_launcher:
            _restore_launcher()
        raise

    disp = None
    cam = None
    cam_dims: Optional[tuple[int, int]] = None
    yolo = None
    audio = None
    voice = None
    wake_ctrl = None
    server = None
    server_thread = None
    mirror_buf = ScreenMirrorBuffer()
    web_ctrl = None
    fill_light = None
    key_watcher = None
    battery_mon = None
    face_rec = None
    alarm_speaker = None
    stop_event = threading.Event()
    cam_lock = threading.Lock()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pineakeeper-run-"))

    def _sig_handler(signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        from src import store_data
        store_data.backup_before_upgrade(db_path)
        target_db = ensure_persistent_db(db_path)
        user_catalog = target_db.parent / "catalog.yaml"
        if not user_catalog.exists():
            shutil.copy2(chestnut_ops.CATALOG_PATH, user_catalog)
        chestnut_ops.CATALOG_PATH = user_catalog
        feishu_notify.sync_env_from_db(target_db)
        o5_cfg = build_headless_o5_config(port=port, enable_stock=enable_stock)
        o5_cfg_path = tmp_dir / "o5_pineakeeper.json"
        o5_cfg_path.write_text(json.dumps(o5_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(o5_cfg_path, 0o600)
        o5_log_path = tmp_dir / "o5_pineakeeper.log"

        # 先初始化状态机、音频触控反馈和 O5 无头语音 + 端侧 NPU 离线唤醒控制器（路线 C）
        voice_holder: dict[str, Optional[HeadlessVoiceController]] = {"ctrl": None}
        voice_mode_lock = threading.RLock()
        wake_cfg_box: dict[str, dict] = {"cfg": wake_word.load_config(target_db)}
        voice_activity_at: list[float] = [time.monotonic()]
        sleep_requested_at: list[float] = [0.0]

        audio = TactileAudio(
            tmp_dir / "tones",
            is_voice_active=lambda: bool(voice_holder["ctrl"] and voice_holder["ctrl"].is_active()),
        )
        state = PineaKeeperState(target_db, enable_stock=enable_stock, audio=audio)
        state.wake_primary_phrase = wake_word.primary_phrase(wake_cfg_box["cfg"])

        def _touch_voice_activity() -> None:
            voice_activity_at[0] = time.monotonic()

        def _on_voice_state_change(st: str) -> None:
            if st == "online":
                _touch_voice_activity()
            if st in ("paused", "off") and wake_ctrl is not None and wake_ctrl.is_active():
                state.voice_state = "standby"
            else:
                state.voice_state = st

        def _on_voice_speech(txt: str) -> None:
            _touch_voice_activity()
            state.on_voice_speech(txt)

        voice = HeadlessVoiceController(
            o5_cfg_path,
            o5_log_path,
            on_state_change=_on_voice_state_change,
            on_speech_text=_on_voice_speech,
        )
        voice_holder["ctrl"] = voice

        def _can_run_wake() -> bool:
            return (
                bool(start_voice)
                and bool(wake_cfg_box["cfg"].get("enabled"))
                and wake_ctrl is not None
                and wake_ctrl.available
                and not state.boss_voice_busy
            )

        def _enter_standby_locked(*, update_ticker: bool = False) -> str:
            sleep_requested_at[0] = 0.0
            if _can_run_wake():
                wst = wake_ctrl.start(wake_cfg_box["cfg"])
                state.voice_state = "standby" if wst == "listening" else "wake_loading"
                if update_ticker:
                    if wst == "listening":
                        state.voice_ticker = f"喊「{state.wake_primary_phrase}」唤醒对话，或点顶栏直接开启"
                    else:
                        state.voice_ticker = "正在加载离线唤醒，等待麦克风就绪…"
                return state.voice_state
            if wake_ctrl is not None:
                wake_ctrl.pause()
            state.voice_state = "paused"
            return "paused"

        def _activate_o5_locked(*, from_wake: bool = False, phrase: str = "") -> str:
            sleep_requested_at[0] = 0.0
            if wake_ctrl is not None:
                # 热暂停：仅释麦不杀模型进程，下次切回待唤醒仅需 50ms！
                wake_ctrl.pause()
            # 兜底确保切入 O5 前数字增益回归默认 15，保障外放 AEC 零削顶
            wake_word.set_mic_digital_gain(15)
            if from_wake:
                # 路线 C 核心：并行播放本地预合成短应答（“在呢，请说。”），利用 O5 WSS 建连窗口掩盖 1.5s 延迟
                wake_word.play_wake_ack_async(target_db, wake_cfg_box["cfg"].get("reply_text", wake_word.DEFAULT_REPLY_TEXT))
                p_lbl = phrase or state.wake_primary_phrase
                state.set_toast(f"已唤醒「{p_lbl}」，正在接通语音…", C_GREEN, duration=2.8)
                state._set_voice_ticker_locked(f"已唤醒「{p_lbl}」：正在接通实时语音…", highlight_sec=4.0)
            _touch_voice_activity()
            return voice.start()

        def _on_wake_triggered(phrase: str, score: float) -> None:
            with voice_mode_lock:
                if not state.running or stop_event.is_set() or state.boss_voice_busy:
                    return
                if voice.is_active():
                    return
                _activate_o5_locked(from_wake=True, phrase=phrase)

        def _on_wake_state_change(wst: str) -> None:
            if not voice.is_active():
                if wst == "listening":
                    state.voice_state = "standby"
                    if "加载离线唤醒" in state.voice_ticker:
                        state.voice_ticker = f"喊「{state.wake_primary_phrase}」唤醒对话，或点顶栏直接开启"
                elif wst == "loading":
                    state.voice_state = "wake_loading"
                elif wst == "error":
                    state.voice_state = "off"
                    state.voice_ticker = "离线唤醒异常，可点顶栏开启语音"

        wake_ctrl = wake_word.WakeWordController(
            on_wake=_on_wake_triggered,
            on_state_change=_on_wake_state_change,
            gain_setter=set_mic_analog_gain,
        )

        def _toggle_voice_mode() -> str:
            with voice_mode_lock:
                if voice.is_active():
                    voice.stop()
                    return _enter_standby_locked(update_ticker=True)
                return _activate_o5_locked(from_wake=False)

        def _reload_wake_config() -> None:
            new_cfg = wake_word.load_config(target_db)
            with voice_mode_lock:
                wake_cfg_box["cfg"] = new_cfg
                state.wake_primary_phrase = wake_word.primary_phrase(new_cfg)
                # 后台刷新应答音频缓存（若用户改了应答文案）
                threading.Thread(
                    target=wake_word.ensure_wake_ack_wav,
                    args=(target_db, new_cfg.get("reply_text", wake_word.DEFAULT_REPLY_TEXT)),
                    name="pineakeeper-wake-ack-prewarm",
                    daemon=True,
                ).start()
                if not voice.is_active() and not state.boss_voice_busy:
                    if new_cfg.get("enabled") and wake_ctrl.available:
                        wake_ctrl.stop()
                        _enter_standby_locked(update_ticker=True)
                    else:
                        wake_ctrl.stop()
                        if not new_cfg.get("enabled") and start_voice and state.page != "patrol":
                            _activate_o5_locked(from_wake=False)
                        else:
                            state.voice_state = "paused"

        runtime_hooks: dict = {}

        # 挂载本地 HTTP 工具服务（实时推送 O5 工具结果到屏幕看板与核对卡）
        def _on_tool_call(route: str, payload: dict) -> None:
            _touch_voice_activity()
            ans = str(payload.get("answer") or "")
            if route == "/tools/sleep_voice":
                sleep_requested_at[0] = time.monotonic() + 3.4
                state.on_voice_event(route, ans or "即将进入省流待唤醒")
                return
            if route in ("/tools/draft_sale_order", "/tools/draft_warehouse_pickup", "/tools/draft_shortage_restock", "/tools/edit_draft_line"):
                if payload.get("ok") and (route != "/tools/draft_shortage_restock" or payload.get("has_shortage")):
                    state.receipt_preview_mode = False
                    auto_p = None if state.page == "patrol" else "receipt"
                    state.on_voice_event(route, ans, auto_page=auto_p)
                    if route == "/tools/edit_draft_line" and payload.get("edited_line_no"):
                        state.scroll_receipt_lines_to(int(payload["edited_line_no"]))
                else:
                    state.on_voice_event(route, ans or "请补充每袋斤数或金额")
            elif route in ("/tools/confirm_draft", "/tools/cancel_draft"):
                if payload.get("ok"):
                    state.receipt_preview_mode = False
                state.on_voice_event(route, ans)
                if payload.get("ok"):
                    state.return_home_if_receipt_empty()
                if payload.get("shortages"):
                    state.set_toast(ans[:34], C_AMBER, duration=4.2)
            elif route == "/tools/query_store_stock":
                state.on_voice_event(route, ans or "已查询门店板栗库存")
            elif route == "/tools/query_attendance":
                state.on_voice_event(route, ans or "已查询门店考勤打卡")
            elif route == "/tools/query_patrol_status":
                state.on_voice_event(route, ans or "已查询门店闭店值守状态")
            elif route == "/tools/send_feishu_report":
                state.on_voice_event(route, ans or "已推送经营日报到飞书群")
            elif route in ("/tools/set_store_location", "/tools/query_weather"):
                state.refresh_weather_cache()
                if ans:
                    state.on_voice_event(route, ans)
            elif route in ("/tools/list_staff_members", "/tools/add_staff_member", "/tools/update_staff_member"):
                if route in ("/tools/add_staff_member", "/tools/update_staff_member") and payload.get("ok"):
                    state.reload_roster()
                if ans:
                    state.on_voice_event(route, ans)
            elif route in (
                "/tools/set_web_service",
                "/tools/set_patrol_mode",
                "/tools/open_attendance",
                "/tools/check_attendance_face",
                "/tools/confirm_attendance",
                "/tools/finish_attendance",
                "/tools/go_home",
            ):
                if ans:
                    state.on_voice_event(route, ans)
            elif route == "/tools/pending":
                state.on_voice_event(route, ans or f"待核 {payload.get('pending_count')} 笔")
            elif route == "/tools/ledger":
                state.on_voice_event(route, ans or "已查询今日销售")
            elif route == "/tools/request_capture":
                if state.page == "patrol":
                    state.on_voice_event(route, ans or "当前处于闭店值守，请先刷脸解除值守后再拍单")
                else:
                    state.receipt_preview_mode = True
                    state.on_voice_event(route, ans or "已登记拍单，请对准绿框拍照", auto_page="receipt")
            elif route == "/tools/stock_status":
                state.on_voice_event(route, ans or "已查询货位可售状态")
            elif route == "/tools/draft_reservation":
                state.on_voice_event(route, ans or "已生成留货草稿，请在屏上确认")

        server = make_observable_lab_server(
            target_db, port=port, on_tool_call=_on_tool_call, runtime_hooks=runtime_hooks
        )
        server.auth.grant(grant_seconds)

        def _renew_capture():
            if not server.auth.valid():
                server.auth.grant(grant_seconds)

        state.callbacks["renew_capture"] = _renew_capture
        server_thread = threading.Thread(target=server.serve_forever, name="pineakeeper-http", daemon=True)
        server_thread.start()

        def _prewarm_staff_checkin_clips() -> None:
            for p in list(state.roster)[:12]:
                sid = str(p.get("id") or "").strip()
                sname = str(p.get("name") or sid).strip()
                if not sid or not sname:
                    continue
                wake_word.ensure_o5_voice_clip(target_db, f"att_ask_in_{sid}", f"已检测到{sname}，请问是否确认签到？")
                wake_word.ensure_o5_voice_clip(target_db, f"att_done_in_{sid}", f"检测到{sname}，今天已完成签到。")

        # 设备受控局域网网页工作台（默认关闭，设备触屏一键启停，或 CLI --web-on 默认开启）
        def _on_web_data_change(reason: str) -> None:
            if reason == "catalog_updated" and _RENDERER is not None:
                _RENDERER.invalidate_catalog()
            if reason == "wake_config_updated":
                _reload_wake_config()
            if reason == "weather_updated":
                state.refresh_weather_cache()
            if reason == "staff_updated":
                state.reload_roster()
                threading.Thread(
                    target=_prewarm_staff_checkin_clips,
                    name="pineakeeper-staff-clip-sync",
                    daemon=True,
                ).start()
            elif reason.startswith("staff_deleted:"):
                del_sid = reason.split(":", 1)[1].strip()
                state.reload_roster()
                if del_sid and del_sid in state.enrolled_staff_ids:
                    _do_face_remove(del_sid)
            state._reload_pending_receipts()
            state.refresh_metrics()
            if reason in ("web_confirm", "web_cancel", "demo_reset"):
                state.return_home_if_receipt_empty()
            tip_map = {
                "web_confirm": "网页端已确认入账，数据已同步",
                "web_draft": "网页端新建了一笔待核草稿",
                "web_update": "网页端已更新待核草稿",
                "web_cancel": "网页端已取消待核草稿",
                "catalog_updated": "网页端已更新板栗品种词典",
                "wake_config_updated": "网页端已更新离线唤醒词配置",
                "weather_updated": "网页端已更新门店位置与当地天气",
                "staff_updated": "网页端已更新门店员工花名册",
                "ledger_updated": "网页端已更新流水账本，数据已同步",
                "demo_reset": "网页端已清空演示数据",
            }
            toast_txt = (
                "网页端已删除员工并同步设备花名册"
                if reason.startswith("staff_deleted:")
                else tip_map.get(reason, "网页端数据已同步")
            )
            state.set_toast(toast_txt, C_BLUE, duration=2.6)

        # 初始化板载外设：前置补光灯（B25/PWM6）、CW2015 电量计、侧边物理快门键（gpio_keys）、端侧 NPU 人脸识别（按需加载）
        fill_light = board_hw.FillLightController()
        battery_mon = board_hw.BatteryMonitor()
        key_watcher = board_hw.PhysicalKeyWatcher()
        face_rec = face_id.BoardFaceRecognizer(face_id.faces_path_for_db(target_db))
        alarm_speaker = offline_tts.OfflineAlarmSpeaker(
            offline_tts.tts_cache_dir_for_db(target_db),
            is_voice_active=lambda: bool(voice_holder["ctrl"] and voice_holder["ctrl"].is_active()),
        )
        face_enroll_req: dict[str, Optional[str]] = {"staff_id": None}
        state.fill_light_available = fill_light.available
        state.fill_light_mode = fill_light.mode
        state.key_available = key_watcher.available
        state.face_engine_available = face_rec.available
        state.enrolled_staff_ids = face_rec.enrolled_ids
        state.has_enrolled_face_file = face_rec.has_saved_faces_file()
        face_frame_event = threading.Event()
        attendance_wait_cancel_ev = threading.Event()
        patrol_voice_verify_in_progress = [False]
        att_proactive: dict = {
            "in_flight_tool": False,
            "prompted_key": None,
            "prompted_at": 0.0,
            "absent_since": None,
            "cand_key": None,
            "cand_streak": 0,
            "speaking": False,
        }

        def _reset_att_proactive() -> None:
            att_proactive["prompted_key"] = None
            att_proactive["prompted_at"] = 0.0
            att_proactive["absent_since"] = None
            att_proactive["cand_key"] = None
            att_proactive["cand_streak"] = 0
        vs_alarm = alarm_speaker.voice_status()
        state.offline_tts_ready = alarm_speaker.any_ready()
        state.boss_voice_cloned = vs_alarm["engine"] == "voxcpm2_cloned"
        state.alarm_voice_label = vs_alarm["label"]
        state.battery = battery_mon.read(force=True)
        state.callbacks["cycle_fill_light"] = fill_light.cycle_mode
        state.callbacks["on_sale_shortages"] = lambda sh, summary: feishu_notify.push_shortage_alert_async(
            target_db, sh, draft_summary=summary
        )

        def _open_face_rec_safe() -> bool:
            if not face_rec.available:
                return False
            with cam_lock:
                ok = face_rec.open()
                state.enrolled_staff_ids = face_rec.enrolled_ids
                state.has_enrolled_face_file = face_rec.has_saved_faces_file()
                return ok

        def _close_face_rec_safe() -> None:
            if face_rec is None:
                return
            with cam_lock:
                if state.page == "attendance" or (state.page == "patrol" and state.patrol_verify_active):
                    return
                face_rec.close()

        def _on_enter_attendance():
            _reset_att_proactive()
            _open_face_rec_safe()

        def _on_leave_attendance():
            face_enroll_req["staff_id"] = None
            attendance_wait_cancel_ev.set()
            _reset_att_proactive()
            state.dismiss_attendance_idle_modal()
            state.reset_attendance_voice_session()
            _close_face_rec_safe()
            with voice_mode_lock:
                if not voice.is_active() and _can_run_wake():
                    _enter_standby_locked()

        def _req_face_enroll(staff_id: str):
            face_enroll_req["staff_id"] = staff_id

        def _do_face_remove(staff_id: str) -> dict:
            if face_rec is not None and face_rec.available:
                with cam_lock:
                    res = face_rec.remove(staff_id)
                    state.enrolled_staff_ids = face_rec.enrolled_ids
                    state.has_enrolled_face_file = face_rec.has_saved_faces_file()
                    return res
            return {"ok": False, "enrolled_ids": []}

        state.callbacks["on_enter_attendance"] = _on_enter_attendance
        state.callbacks["on_leave_attendance"] = _on_leave_attendance
        state.callbacks["on_start_patrol_verify"] = _open_face_rec_safe
        state.callbacks["on_stop_patrol_verify"] = _close_face_rec_safe
        state.callbacks["face_enroll"] = _req_face_enroll
        state.callbacks["face_remove"] = _do_face_remove

        weather_op_lock = threading.Lock()

        def _refresh_weather_async(*, silent: bool = False) -> None:
            def _job():
                if not weather_op_lock.acquire(blocking=False):
                    return
                try:
                    state.weather_busy = True
                    wx = weather_store.refresh_store_weather(target_db)
                    state.refresh_weather_cache()
                    if not silent:
                        state.set_toast(f"{wx['location']}天气已更新：{wx['summary']}", C_GREEN, duration=2.8)
                        audio.play("confirm")
                except Exception as exc:
                    state.refresh_weather_cache()
                    if not silent:
                        state.set_toast(f"刷新天气失败：{str(exc)[:22]}", C_RED, duration=3.0)
                        audio.play("error")
                finally:
                    state.weather_busy = False
                    weather_op_lock.release()

            threading.Thread(target=_job, name="pineakeeper-weather-refresh", daemon=True).start()

        def _set_store_location_async(location_name: str) -> None:
            def _job():
                with weather_op_lock:
                    try:
                        state.weather_busy = True
                        prof = weather_store.save_store_location(target_db, location_name)
                        try:
                            wx = weather_store.refresh_store_weather(target_db)
                            state.refresh_weather_cache()
                            state.set_toast(
                                f"门店位置已设为「{prof['display_name']}」· {wx['summary']}",
                                C_GREEN,
                                duration=3.2,
                            )
                            audio.play("confirm")
                        except Exception:
                            state.refresh_weather_cache()
                            state.set_toast(
                                f"已保存位置「{prof['display_name']}」，天气稍后自动更新",
                                C_AMBER,
                                duration=3.0,
                            )
                    except Exception as exc:
                        state.refresh_weather_cache()
                        state.set_toast(f"保存位置失败：{str(exc)[:22]}", C_RED, duration=3.0)
                        audio.play("error")
                    finally:
                        state.weather_busy = False

            threading.Thread(target=_job, name="pineakeeper-location-set", daemon=True).start()

        state.callbacks["weather_refresh"] = lambda: _refresh_weather_async(silent=False)
        state.callbacks["set_store_location"] = _set_store_location_async

        web_ctrl = WebConsoleController(
            target_db,
            port=(int(mirror_port) if int(mirror_port) > 0 else -1),
            mirror_buf=mirror_buf,
            get_voice_state=lambda: state.voice_state,
            get_device_status=lambda: {
                "battery": dict(state.battery),
                "fill_light": fill_light.status() if fill_light is not None else {"available": False, "mode": "off"},
                "enrolled_staff_ids": sorted(state.enrolled_staff_ids),
            },
            on_data_change=_on_web_data_change,
        )
        state.callbacks["web_toggle"] = web_ctrl.toggle
        state.callbacks["web_rotate"] = web_ctrl.rotate_credentials
        state.callbacks["web_status"] = web_ctrl.status
        if web_on and int(mirror_port) > 0:
            try:
                state.web_status = web_ctrl.start()
            except OSError:
                state.web_status = web_ctrl.status()
        else:
            state.web_status = web_ctrl.status()

        from maix import camera, display, image, nn, touchscreen

        disp = display.Display(SCREEN_W, SCREEN_H)
        ts = touchscreen.TouchScreen()
        if Path(FONT_PATH).is_file():
            image.load_font("pinea_zh", FONT_PATH, size=24)
            image.set_default_font("pinea_zh")

        def _close_preview_cam():
            nonlocal cam, cam_dims
            if cam is not None:
                try:
                    cam.close()
                except Exception:
                    pass
                cam = None
                cam_dims = None

        def _ensure_preview_cam(w: int = SCREEN_W, h: int = SCREEN_H):
            nonlocal cam, cam_dims
            if cam is not None and cam_dims == (w, h):
                return cam
            _close_preview_cam()
            try:
                cam = camera.Camera(w, h, image.Format.FMT_RGB888)
                cam_dims = (w, h)
            except Exception:
                # 若高分辨率暂不可用，优雅回退至 720p 保证不崩溃
                if (w, h) != (1280, 720):
                    cam = camera.Camera(1280, 720, image.Format.FMT_RGB888)
                    cam_dims = (1280, 720)
                else:
                    raise
            return cam

        def _ensure_yolo():
            nonlocal yolo
            if yolo is None and Path(YOLO_MODEL).is_file():
                yolo = nn.YOLO11(model=YOLO_MODEL)
            return yolo

        receipt_capture_req = threading.Event()
        # MaixPy v4.12.6 固件硬限 RGB888 分辨率不得达 1920x1080；实测 1600x900 为最高稳定 16:9 高清档（像素为 720p 的 1.56 倍）
        RECEIPT_SIZE = (1600, 900)

        def _scan_receipt_jpeg_async(jpeg: bytes, shot_size: tuple[int, int]):
            """在后台线程执行 1600x900 高清单据识别，实时更新定格图上的分步进度提示。"""
            threading.Thread(
                target=process_receipt, name="pineakeeper-scan", daemon=True,
                args=(state, tmp_dir, jpeg, shot_size, target_db, audio, _speak_idle_return_async),
            ).start()

        # 0 延迟所见即所得 1600x900 高清拍单（预览即 1600x900，点按瞬间直接锁存当前帧，无需重启相机）
        def _capture_receipt_async():
            if state.receipt_busy:
                return
            state.receipt_busy = True
            state.receipt_last_msg = "正在锁存 1600×900 高清画面..."
            state.set_toast("已触发 1600×900 零延迟抓拍...", C_BLUE, duration=1.8)
            if cam is not None and cam_dims in (RECEIPT_SIZE, (1280, 720)):
                receipt_capture_req.set()
                return

            # 兜底：相机尚未开启预览时独立开 1600x900 抓拍
            def _fallback_cap():
                try:
                    with cam_lock:
                        _close_preview_cam()
                        hi_cam = camera.Camera(RECEIPT_SIZE[0], RECEIPT_SIZE[1], image.Format.FMT_RGB888)
                        try:
                            hi_cam.skip_frames(10)
                            frame = hi_cam.read()
                            if frame is None:
                                raise ValueError("相机未返回图像")
                            jpeg = frame.to_jpeg(92).to_bytes()
                            sz = (int(frame.width()), int(frame.height()))
                        finally:
                            hi_cam.close()
                    _scan_receipt_jpeg_async(jpeg, sz)
                except Exception as exc:
                    state.receipt_last_msg = f"抓拍失败：{str(exc)[:22]}"
                    state.set_toast(state.receipt_last_msg, C_RED, duration=3.5)
                    audio.play("error")
                    state.receipt_busy = False

            threading.Thread(target=_fallback_cap, name="pineakeeper-cap", daemon=True).start()

        # 告警高清证据抓拍（MaixCAM2 RGB888 实测最高 1600x900 HD+，兜底 1280x720；抓拍瞬间柔亮补光防全黑）
        def _capture_alert_hd_jpeg(*, with_light: bool = True) -> tuple[Optional[bytes], Optional[bytes]]:
            """返回 (hd_jpeg, vlm_720p_jpeg)。"""
            with cam_lock:
                _close_preview_cam()
                if with_light and fill_light is not None:
                    fill_light.set_capture_light(True, duty=55.0)
                p_cam = None
                try:
                    for dims in (RECEIPT_SIZE, (1280, 720)):
                        try:
                            p_cam = camera.Camera(dims[0], dims[1], image.Format.FMT_RGB888)
                            break
                        except Exception:
                            p_cam = None
                    if p_cam is None:
                        raise ValueError("告警高清相机打开失败")
                    p_cam.skip_frames(8)
                    fr = p_cam.read()
                    if fr is None:
                        raise ValueError("巡检取帧为空")
                    hd_jpg = fr.to_jpeg(88).to_bytes()
                    vlm_fr = fr.resize(1280, 720) if (fr.width() != 1280 or fr.height() != 720) else fr
                    vlm_jpg = vlm_fr.to_jpeg(85).to_bytes()
                    return hd_jpg, vlm_jpg
                finally:
                    if p_cam is not None:
                        try:
                            p_cam.close()
                        except Exception:
                            pass
                    if with_light and fill_light is not None:
                        fill_light.set_capture_light(False)

        # 单次真实闭店巡检（双帧复核 + 告警瞬间留存 1920x1080 高清图并随飞书红卡发出）
        def _run_patrol_once(*, sim_night: bool = False, force_review: bool = False):
            from src.modules import patrol

            captures = []
            last_hd: dict[str, Optional[bytes]] = {"jpeg": None}

            def _cap_frame() -> str:
                hd_jpg, vlm_jpg = _capture_alert_hd_jpeg(with_light=False)
                if hd_jpg:
                    last_hd["jpeg"] = hd_jpg
                p_path = tmp_dir / f"patrol_{time.time_ns()}.jpg"
                captures.append(p_path)
                p_path.write_bytes(vlm_jpg or hd_jpg or b"")
                return str(p_path)

            moment = state.now_dt()
            if sim_night and state.demo_mode:
                moment = moment.replace(hour=23, minute=0, second=0, microsecond=0)
            try:
                send_feishu = feishu_notify.is_enabled(target_db, "notify_alert")
                with receipt_flow.use_db(target_db):
                    res = patrol.check_once(_cap_frame, now=moment, is_night=True if force_review else None,
                                            send=False, speak=False)
                st = res.get("status", "unknown")
                detail = res.get("detail", "")
                fs_tag = ""
                if st == "alert":
                    aid = res.get("alert_id")
                    ev_path = None
                    if aid and last_hd["jpeg"]:
                        try:
                            ev_path = feishu_notify.save_alert_evidence(
                                target_db, int(aid), last_hd["jpeg"], kind="intrusion"
                            )
                        except Exception:
                            ev_path = None
                    if fill_light is not None:
                        fill_light.trigger_alert_strobe()
                    if voice is not None and voice.is_active():
                        with voice_mode_lock:
                            if voice.is_active():
                                voice.stop()
                                _enter_standby_locked(update_ticker=False)
                    spoken = alarm_speaker.speak_alarm("intrusion") if alarm_speaker is not None else "off"
                    if spoken != "playing":
                        audio.play("error")
                    if send_feishu and aid:
                        fres = feishu_notify.push_patrol_alert(
                            target_db, int(aid), detail, image_path=ev_path
                        )
                        res["feishu"] = fres.get("status", "failed")
                        res["image_sent"] = fres.get("image_sent", False)
                        if fres.get("ok"):
                            fs_tag = " · 已推飞书(含高清图)" if fres.get("image_sent") else " · 已推飞书"
                        else:
                            fs_tag = " · 飞书失败待补发"
                elif st == "clear":
                    audio.play("confirm")
                state.patrol_last_msg = f"巡检结果：{st} · {detail}{fs_tag}"
                state.set_toast(state.patrol_last_msg, C_GREEN if st == "clear" else C_RED if st in ("alert", "ongoing") else C_AMBER, duration=3.5)
                return res
            except Exception as exc:
                state.patrol_last_msg = f"巡检异常：{str(exc)[:22]}"
                state.set_toast(state.patrol_last_msg, C_RED, duration=3.2)
                audio.play("error")
                return {"status": "error", "detail": str(exc)}

            finally:
                for capture in captures:
                    capture.unlink(missing_ok=True)

        patrol_stop = threading.Event()
        patrol_thread_holder: dict[str, Optional[threading.Thread]] = {"t": None}

        def _toggle_patrol_auto(running: bool, *, sim_night: bool = False, delay_first_sec: float = 0.0):
            if not running:
                patrol_stop.set()
                return
            patrol_stop.clear()

            def _loop():
                if delay_first_sec > 0:
                    end_d = time.monotonic() + float(delay_first_sec)
                    while time.monotonic() < end_d:
                        if patrol_stop.is_set() or stop_event.is_set() or state.page != "patrol":
                            return
                        time.sleep(0.25)
                while not patrol_stop.is_set() and not stop_event.is_set() and state.page == "patrol":
                    if state.patrol_verify_active:
                        time.sleep(0.5)
                        continue
                    _run_patrol_once(sim_night=state.patrol_sim_night)
                    state.refresh_metrics()
                    for _ in range(60):
                        if patrol_stop.is_set() or stop_event.is_set() or state.page != "patrol":
                            return
                        time.sleep(1.0)

            t = threading.Thread(target=_loop, name="pineakeeper-patrol", daemon=True)
            patrol_thread_holder["t"] = t
            t.start()

        def _clone_boss_voice_async():
            if state.boss_voice_busy or alarm_speaker is None:
                return
            state.boss_voice_busy = True
            state.patrol_last_msg = "正在录制 5 秒店长原声，请对着松果 CAM 正常说话..."
            state.set_toast("开始录音 5 秒：请说一句如“我是店长，请立刻离开”", C_BLUE, duration=5.2)

            def _job():
                try:
                    # 录音独占板载麦克风：先暂停唤醒与 O5
                    with voice_mode_lock:
                        if wake_ctrl is not None:
                            wake_ctrl.pause()
                        if voice is not None and voice.is_active():
                            voice.stop()
                    res = alarm_speaker.record_and_clone_boss_voice(duration_sec=5)
                    st_v = alarm_speaker.voice_status()
                    state.offline_tts_ready = alarm_speaker.any_ready()
                    state.boss_voice_cloned = st_v["engine"] == "voxcpm2_cloned"
                    state.alarm_voice_label = st_v["label"]
                    if res.get("ok"):
                        state.patrol_last_msg = "VoxCPM2 店长声纹克隆成功！正在试听告警原声..."
                        state.set_toast("VoxCPM2 店长原声克隆成功！正在试听...", C_GREEN, duration=4.5)
                        alarm_speaker.speak_alarm("tamper", bypass_throttle=True)
                    else:
                        err = str(res.get("error") or "声纹克隆失败")
                        state.patrol_last_msg = err
                        state.set_toast(err[:36], C_AMBER if res.get("saved_ref") else C_RED, duration=4.0)
                        audio.play("error")
                finally:
                    state.boss_voice_busy = False
                    with voice_mode_lock:
                        if not voice.is_active() and _can_run_wake():
                            _enter_standby_locked(update_ticker=False)

            threading.Thread(target=_job, name="pineakeeper-vox-clone", daemon=True).start()

        state.callbacks["toggle_voice"] = _toggle_voice_mode
        state.callbacks["capture_receipt"] = _capture_receipt_async
        state.callbacks["patrol_once"] = _run_patrol_once
        state.callbacks["patrol_toggle_auto"] = _toggle_patrol_auto
        state.callbacks["pat_clone_voice"] = _clone_boss_voice_async

        # 初始化板载六轴 IMU（ST LSM6DSOW）：营业俯拍切拍单＋稳拍提示，闭店物理防搬动＋VLM 视觉复核
        imu_reader = imu_guard.BoardImuReader()
        tamper_guard = imu_guard.PatrolTamperGuard()
        gesture_guard = imu_guard.CaptureGestureGuard()
        imu_vlm_lock = threading.Lock()
        state.imu_available = imu_reader.available
        if imu_reader.available:
            state.imu_patrol_status = f"{imu_reader.chip_name} 物理防搬动就绪"

        def _on_enter_patrol(*, stop_voice_now: bool = True):
            if stop_voice_now:
                with voice_mode_lock:
                    voice.stop()
                    # 闭店页停 O5 省流并释放外放给告警语音，但保留离线唤醒词待命（喊唤醒词可触发刷脸解除）
                    _enter_standby_locked(update_ticker=False)
            if imu_reader.available:
                # 不立刻抓手拿点屏时的歪角度，待放稳静置 1.5s 后自动锁定静置基准
                tamper_guard.arm(None)
                state.imu_patrol_status = f"{imu_reader.chip_name} 正在校准静置基准，请放稳设备..."

        def _on_leave_patrol():
            patrol_stop.set()
            tamper_guard.disarm()
            state.patrol_verify_active = False
            _close_face_rec_safe()
            if fill_light is not None:
                fill_light.stop_strobe()
            if alarm_speaker is not None:
                alarm_speaker.stop()
            if imu_reader.available:
                state.imu_patrol_status = f"{imu_reader.chip_name} 物理防搬动待命"
            if start_voice:
                with voice_mode_lock:
                    if not voice.is_active():
                        if wake_cfg_box["cfg"].get("enabled") and wake_ctrl is not None and wake_ctrl.available:
                            _enter_standby_locked(update_ticker=True)
                        else:
                            _activate_o5_locked(from_wake=False)

        def _on_leave_receipt():
            state.dismiss_receipt_idle_modal()
            if fill_light is not None:
                fill_light.set_active(False)
            gesture_guard.reset_cooldown(time.monotonic())

        def _speak_idle_return_async(
            clip_key: str,
            text: str,
            *,
            max_dur_sec: float = 10.0,
            restore_o5: bool = False,
        ) -> None:
            """用 O5 同款音色播报系统提醒（自动返主页/重复账单/计算异常告警），严格遵守声卡互斥不冲突。"""
            def _job() -> None:
                was_o5 = False
                try:
                    with voice_mode_lock:
                        if wake_ctrl is not None and wake_ctrl.is_active():
                            wake_ctrl.pause()
                        if voice is not None and voice.is_active():
                            was_o5 = True
                            voice.stop()
                    wake_word.play_o5_voice_clip_sync(target_db, clip_key, text, max_dur_sec=max_dur_sec)
                finally:
                    if state.running and not stop_event.is_set() and start_voice:
                        with voice_mode_lock:
                            if not voice.is_active():
                                if was_o5 and (
                                    restore_o5
                                    or not (wake_cfg_box["cfg"].get("enabled") and wake_ctrl is not None and wake_ctrl.available)
                                ):
                                    _activate_o5_locked(from_wake=False)
                                else:
                                    _enter_standby_locked(update_ticker=False)

            threading.Thread(target=_job, name=f"pineakeeper-voice-{clip_key}", daemon=True).start()

        def _navigate_to_page(target: str, *, async_face: bool = False) -> None:
            prev = state.page
            if prev == target or prev == "patrol" or state.pin_stage:
                return
            state.page = target
            state.voice_modal_open = False
            if prev == "receipt":
                _on_leave_receipt()
            elif prev == "attendance":
                state.attendance_faces = []
                state.attendance_matched_staff_id = None
                state.attendance_matched_score = 0.0
                _on_leave_attendance()
            if target == "attendance" and not async_face:
                _on_enter_attendance()
            elif target == "web":
                state.web_status = web_ctrl.status()
            elif target == "receipt":
                state._reload_pending_receipts()
                state.receipt_preview_mode = False

        def _wait_fresh_face_frame(
            *,
            max_wait: float = 2.0,
            require_face: bool = True,
            prefer_other_than: Optional[str] = None,
        ) -> None:
            t0 = time.monotonic()
            deadline = t0 + max(0.25, float(max_wait))
            while time.monotonic() < deadline and state.running and not stop_event.is_set():
                face_frame_event.clear()
                if state.attendance_face_updated_at > t0:
                    if not require_face:
                        return
                    if state.attendance_faces:
                        if not prefer_other_than:
                            return
                        mid = state.attendance_matched_staff_id
                        if mid != prefer_other_than:
                            return
                    if (time.monotonic() - t0) >= min(1.05, float(max_wait)):
                        return
                face_frame_event.wait(timeout=0.08)

        def _hook_set_web_service(args: dict) -> dict:
            act = str(args.get("action") or "status").strip().lower()
            if act in ("open", "start", "on", "enable", "开启", "打开"):
                try:
                    ws = web_ctrl.start()
                    state.web_status = dict(ws)
                except Exception as exc:
                    return {"ok": False, "error": str(exc), "answer": f"开启网页服务失败：{exc}"}
                if state.page != "patrol":
                    _navigate_to_page("web")
                url = str(ws.get("url") or "")
                state.set_toast("语音已开启网页服务 · 口令请查看本机屏幕", C_GREEN, duration=3.5)
                return {
                    "ok": True,
                    "running": True,
                    "url": url,
                    "pin_state": ws.get("pin_state", "active"),
                    "pin_remaining_sec": ws.get("pin_remaining_sec", 180),
                    "answer": f"网页服务已开启，网址 {url}，一次性6位口令请查看本机屏幕，3分钟内单次有效，屏幕已显示扫码二维码。",
                }
            if act in ("rotate", "refresh", "new", "换新口令", "刷新口令"):
                if not web_ctrl.is_running():
                    return {"ok": False, "running": False, "answer": "网页服务尚未开启，请先说打开网页服务。"}
                ws = web_ctrl.rotate_credentials()
                state.web_status = dict(ws)
                state.set_toast("语音已换新口令，请查看本机屏幕（3分钟一次性）", C_AMBER, duration=3.5)
                return {
                    "ok": True,
                    "running": True,
                    "url": ws.get("url", ""),
                    "pin_state": ws.get("pin_state", "active"),
                    "pin_remaining_sec": ws.get("pin_remaining_sec", 180),
                    "answer": "新口令请查看本机屏幕，3分钟内单次有效，旧会话已注销。",
                }
            if act in ("close", "stop", "off", "disable", "关闭", "关掉"):
                ws = web_ctrl.stop()
                state.web_status = dict(ws)
                if state.page == "web":
                    _navigate_to_page("home")
                state.set_toast("语音已关闭局域网网页服务", C_SLATE, duration=3.0)
                return {"ok": True, "running": False, "answer": "局域网网页服务已关闭，外部端口已释放。"}
            ws = web_ctrl.status()
            state.web_status = dict(ws)
            if ws.get("running"):
                ps = ws.get("pin_state", "active")
                if ps == "used":
                    pin_desc = "当前口令已使用失效，请说刷新口令或在屏上点击换新口令"
                elif ps == "expired":
                    pin_desc = "当前口令已超过3分钟过期，请说刷新口令或在屏上点击换新口令"
                else:
                    pin_desc = f"一次性口令请查看本机屏幕，剩余 {ws.get('pin_remaining_sec', 0)} 秒有效"
                return {
                    "ok": True,
                    "running": True,
                    "url": ws.get("url", ""),
                    "pin_state": ps,
                    "pin_remaining_sec": ws.get("pin_remaining_sec", 0),
                    "answer": f"网页服务当前已开启，网址 {ws.get('url', '')}，{pin_desc}，在线 {ws.get('active_sessions', 0)} 台设备。",
                }
            return {"ok": True, "running": False, "answer": "局域网网页服务当前处于关闭状态。"}

        def _hook_set_patrol_mode(args: dict) -> dict:
            act = str(args.get("action") or "status").strip().lower()
            if act in ("open", "start", "on", "enable", "开启", "打开", "进入"):
                if not state.patrol_pin.configured or state.pin_stage:
                    return {"ok": False, "answer": "请先在本机点击闭店值守，完成六位值守口令设置。"}
                if args.get("sim_night") is True:
                    if not state.demo_mode:
                        return {"ok": False, "answer": "请在独立演示库中模拟巡检。"}
                    state.patrol_sim_night = True
                prev = state.page
                if prev != "patrol":
                    state.page = "patrol"
                    state.voice_modal_open = False
                    if prev == "receipt":
                        _on_leave_receipt()
                    elif prev == "attendance":
                        state.attendance_faces = []
                        state.attendance_matched_staff_id = None
                        state.attendance_matched_score = 0.0
                        _on_leave_attendance()
                    _on_enter_patrol(stop_voice_now=False)
                if not state.patrol_auto_running:
                    state.patrol_auto_running = True
                    _toggle_patrol_auto(True, sim_night=state.patrol_sim_night, delay_first_sec=4.5)
                state.patrol_last_msg = "语音已开启闭店值守（六轴防搬动 + 定时巡检）"
                state.set_toast("已开启闭店值守，放稳设备即可守护", C_BLUE, duration=3.5)
                # 让 O5 说完确认语后平滑切回离线待唤醒省流，同时释放外放给告警语音
                if wake_cfg_box["cfg"].get("enabled") and wake_ctrl is not None and wake_ctrl.available:
                    sleep_requested_at[0] = time.monotonic() + 4.4
                return {
                    "ok": True,
                    "patrol_active": True,
                    "answer": "已开启闭店值守，请放稳设备；解除需在本机输入值守口令，已录脸时还会核验身份。",
                }

            if act in ("close", "stop", "off", "disable", "关闭", "解除", "退出", "关掉"):
                if state.page != "patrol" and not state.patrol_auto_running:
                    return {"ok": True, "patrol_active": False, "answer": "当前未开启闭店值守。"}
                if state.pin_stage:
                    return {"ok": False, "patrol_active": True, "answer": "请在本机输入值守口令，切勿口述。"}
                if not state.has_any_enrolled_faces():
                    result = state.disarm_patrol_verified(staff_id="店长口令", via="voice")
                    return dict(result, patrol_active=True, answer=result["detail"])
                if not face_rec.available:
                    return {
                        "ok": False,
                        "verified": False,
                        "patrol_active": True,
                        "reason": "face_engine_unavailable",
                        "answer": "当前设备端侧人脸引擎不可用，无法进行人脸核验。",
                    }
                if not state.patrol_verify_active:
                    state.start_patrol_face_verify(
                        duration=20.0,
                        msg="语音请求关闭闭店值守 · 请已录入员工正对镜头验证",
                        trigger_cb=False,
                    )
                    return {
                        "ok": False,
                        "verified": False,
                        "patrol_active": True,
                        "reason": "verify_started",
                        "verify_open": True,
                        "answer": "请正对镜头验证员工人脸，识别通过后请在本机输入值守口令。",
                    }

                patrol_voice_verify_in_progress[0] = True
                try:
                    # 刷脸窗已打开时，仅在帧过旧时短暂等待 ≤0.6s，立即用实时人脸帧核验
                    if (time.monotonic() - state.attendance_face_updated_at) > 1.2:
                        _wait_fresh_face_frame(max_wait=0.6, require_face=True)
                    with state._lock:
                        faces_snap = list(state.attendance_faces)
                        enrolled_snap = set(state.enrolled_staff_ids)
                    verdict = face_id.evaluate_staff_face_verification(
                        faces=faces_snap, enrolled_ids=enrolled_snap
                    )
                    if verdict["verified"]:
                        sid = str(verdict["staff_id"])
                        conf = verdict.get("confidence")
                        res = state.disarm_patrol_verified(staff_id=sid, confidence=conf, via="voice")
                        return dict(res, patrol_active=True, answer=res["detail"])
                    if verdict["reason"] == "face_unregistered":
                        face_id.record_patrol_disarm_audit(
                            target_db,
                            verified=False,
                            staff_id=None,
                            reason=str(verdict["detail"]),
                            confidence=verdict.get("confidence"),
                            moment=state.now_dt(),
                            via="voice",
                        )
                        state.refresh_metrics()
                        state.patrol_verify_msg = "验证未通过：未录入员工人脸，拒绝关闭"
                        state.set_toast("人脸核验未通过 · 拒绝关闭闭店值守", C_RED, duration=3.5)
                        return {
                            "ok": False,
                            "verified": False,
                            "patrol_active": True,
                            "reason": "face_unregistered",
                            "answer": "未识别到已录入员工人脸，拒绝关闭闭店值守，请本人正对镜头。",
                        }
                    if verdict["reason"] == "multiple_faces":
                        state.patrol_verify_msg = str(verdict["detail"])
                        return {
                            "ok": False,
                            "verified": False,
                            "patrol_active": True,
                            "reason": "multiple_faces",
                            "verify_open": True,
                            "answer": "检测到多张人脸，请仅由一位员工正对镜头验证。",
                        }
                    state.patrol_verify_msg = "请已录入员工正对镜头，识别通过后请在本机输入值守口令"
                    return {
                        "ok": False,
                        "verified": False,
                        "patrol_active": True,
                        "reason": "no_face",
                        "verify_open": True,
                        "answer": "尚未检测到人脸，请正对镜头，识别通过后请在本机输入值守口令。",
                    }
                finally:
                    patrol_voice_verify_in_progress[0] = False

            armed = state.page == "patrol" or state.patrol_auto_running
            return {
                "ok": True,
                "patrol_active": armed,
                "answer": "闭店值守当前正在运行中。" if armed else "闭店值守当前未开启。",
            }

        def _wait_attendance_detection(
            direction: str,
            *,
            max_wait: float = 12.0,
            skip_staff_id: Optional[str] = None,
        ) -> str:
            """阻塞监听实时人脸/YOLO NPU 帧（最长 max_wait 秒），一检测到员工即毫秒级返回触发 O5 主动询问。"""
            attendance_wait_cancel_ev.clear()
            att_proactive["in_flight_tool"] = True
            t0 = time.monotonic()
            deadline = t0 + max(0.5, min(15.0, float(max_wait)))
            last_seen_ts = state.attendance_face_updated_at
            match_streak = 0
            last_mid: Optional[str] = None
            same_skip_since: Optional[float] = None
            stranger_since: Optional[float] = None

            try:
                while time.monotonic() < deadline and state.running and not stop_event.is_set():
                    if attendance_wait_cancel_ev.is_set() or state.page != "attendance":
                        return "cancelled"
                    cur_ts = state.attendance_face_updated_at
                    if cur_ts > last_seen_ts:
                        last_seen_ts = cur_ts
                        with state._lock:
                            mid = state.attendance_matched_staff_id
                            p_cnt = state.attendance_person_count
                            has_enr = bool(state.enrolled_staff_ids)
                            has_file = bool(state.has_enrolled_face_file)
                        use_face_id = has_enr or has_file
                        if use_face_id:
                            # 关键修复：进入打卡页时只要稳定识别到任意已录员工（无论今日是否已签），立刻返回不干等 12 秒！
                            # 仅在等待“下一位”且镜头前仍是刚签过到的 skip_staff_id 时才宽容等待 2.5s 让其让位
                            if mid and (skip_staff_id is None or mid != skip_staff_id):
                                stranger_since = None
                                same_skip_since = None
                                if mid == last_mid:
                                    match_streak += 1
                                else:
                                    last_mid = mid
                                    match_streak = 1
                                if match_streak >= 2:
                                    return "matched"
                            elif mid and skip_staff_id is not None and mid == skip_staff_id:
                                match_streak = 0
                                last_mid = None
                                stranger_since = None
                                if same_skip_since is None:
                                    same_skip_since = time.monotonic()
                                elif (time.monotonic() - same_skip_since) >= 2.5:
                                    return "same_still_here"
                            elif p_cnt == 1 and not mid:
                                match_streak = 0
                                last_mid = None
                                same_skip_since = None
                                if stranger_since is None:
                                    stranger_since = time.monotonic()
                                elif (time.monotonic() - stranger_since) >= 1.5:
                                    return "unregistered"
                            else:
                                match_streak = 0
                                last_mid = None
                                same_skip_since = None
                                stranger_since = None
                        else:
                            # 纯 YOLO / 未录人脸模式：稳定检测到单人在场即立刻返回触发 O5 主动询问
                            if p_cnt == 1:
                                match_streak += 1
                                if match_streak >= 2:
                                    return "matched"
                            else:
                                match_streak = 0
                    face_frame_event.clear()
                    face_frame_event.wait(timeout=0.08)
                return "timeout"
            finally:
                att_proactive["in_flight_tool"] = False

        def _trigger_attendance_proactive_voice(
            clip_key: str,
            text: str,
            *,
            prompted_key: tuple,
            wake_o5_after: bool,
        ) -> None:
            """手动点进实时打卡 或 员工离开>=2秒后再次入画时，用 O5 同款音色主动发声询问并在需要时无缝拉起 O5 听确认。"""
            att_proactive["prompted_key"] = prompted_key
            att_proactive["prompted_at"] = time.monotonic()
            att_proactive["speaking"] = True
            state.attendance_last_msg = text
            state.set_toast(text, C_GREEN if wake_o5_after else C_AMBER, duration=3.5)

            def _job() -> None:
                try:
                    with voice_mode_lock:
                        if wake_ctrl is not None and wake_ctrl.is_active():
                            wake_ctrl.pause()
                        if voice is not None and voice.is_active():
                            voice.stop()
                    wake_word.play_o5_voice_clip_sync(target_db, clip_key, text)
                    if state.running and not stop_event.is_set() and state.page == "attendance" and start_voice:
                        with voice_mode_lock:
                            if not voice.is_active():
                                if wake_o5_after:
                                    _activate_o5_locked(from_wake=False)
                                else:
                                    _enter_standby_locked(update_ticker=False)
                finally:
                    att_proactive["speaking"] = False

            threading.Thread(target=_job, name="pineakeeper-att-voice", daemon=True).start()

        def _describe_attendance_face_prompt(
            direction: str,
            *,
            just_opened: bool = False,
            expect_next: bool = False,
            wait_status: str = "",
        ) -> dict:
            action_zh = "签退" if direction == "out" else "签到"
            if wait_status == "cancelled":
                return {"ok": True, "cancelled": True, "answer": ""}
            with state._lock:
                mid = state.attendance_matched_staff_id
                mscore = state.attendance_matched_score
                p_cnt = state.attendance_person_count
                has_enr = bool(state.enrolled_staff_ids)
                last_punched = state.attendance_last_punched_id
                cur_staff = state.active_staff()
            if mid:
                att_proactive["prompted_key"] = ("staff", mid)
                att_proactive["prompted_at"] = time.monotonic()
                sname = state.staff_name_by_id(mid)
                pct = int(round(mscore * 100))
                already_done = (mid == last_punched) or state.has_staff_punched_today(mid, direction)
                if already_done:
                    return {
                        "ok": True,
                        "page": "attendance",
                        "matched_staff_id": mid,
                        "matched_staff_name": sname,
                        "already_punched": True,
                        "answer": (
                            f"镜头前还是已{action_zh}的{sname}，请下一位同事正对摄像头，没有其他人我就返回主页。"
                            if expect_next
                            else f"已检测到{sname}，今天已完成{action_zh}无需重复打卡。还有其他员工要{action_zh}吗？没有就返回主页。"
                        ),
                    }
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": mid,
                    "matched_staff_name": sname,
                    "confidence": round(mscore, 3),
                    "needs_confirm": True,
                    "answer": f"已检测到{sname}，相似度百分之{pct}，请问{sname}是否现在确认{action_zh}？",
                }
            if not has_enr and p_cnt == 1:
                att_proactive["prompted_key"] = ("yolo", cur_staff.get("id"))
                att_proactive["prompted_at"] = time.monotonic()
                sname = str(cur_staff.get("name") or cur_staff.get("id") or "员工")
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": cur_staff.get("id"),
                    "matched_staff_name": sname,
                    "needs_confirm": True,
                    "answer": f"已检测到员工在镜头前，当前工号{sname}，请问是否现在确认{action_zh}？",
                }
            if p_cnt > 1:
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": None,
                    "answer": f"检测到{p_cnt}张人脸，请需要{action_zh}的员工单人正对摄像头。",
                }
            if has_enr and p_cnt == 1:
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": None,
                    "answer": "检测到未录入人脸，禁止代打卡，请已录入员工正对摄像头。",
                }
            if wait_status == "timeout":
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": None,
                    "timed_out": True,
                    "answer": f"暂未检测到待{action_zh}员工正对摄像头。还有人要{action_zh}吗？没有的话我就返回主页。",
                }
            if expect_next:
                return {
                    "ok": True,
                    "page": "attendance",
                    "matched_staff_id": None,
                    "answer": f"请下一位要{action_zh}的同事正对摄像头。",
                }
            prefix = f"已打开实时{action_zh}，" if just_opened else ""
            return {
                "ok": True,
                "page": "attendance",
                "matched_staff_id": None,
                "answer": f"{prefix}请员工正对摄像头。",
            }

        def _hook_open_attendance(args: dict) -> dict:
            if state.page == "patrol":
                return {
                    "ok": False,
                    "error": "patrol_armed",
                    "answer": "当前处于闭店值守，请先刷员工脸关闭闭店值守后再打卡。",
                }
            sim_m = args.get("sim_mode")
            if sim_m in ("real", "sim_in", "sim_out"):
                state.attendance_sim_mode = sim_m
            d_raw = str(args.get("direction") or "").strip().lower()
            direction = "out" if d_raw in ("out", "sign_out", "clock_out", "签退", "下班") else "in"
            wait_sec = float(args.get("wait_seconds") or 12.0)
            state.attendance_voice_session = True
            state.attendance_voice_direction = direction
            state.attendance_last_punched_id = None
            state.attendance_voice_auto_return_at = 0.0
            just_opened = state.page != "attendance"
            if just_opened:
                _navigate_to_page("attendance", async_face=True)
            # 主动守候摄像头 YOLO/人脸检测（最长 12s）：一识别到员工立即返回，触发 O5 主动开口询问是否确认签到！
            wst = _wait_attendance_detection(direction, max_wait=wait_sec, skip_staff_id=None)
            return _describe_attendance_face_prompt(
                direction, just_opened=just_opened, expect_next=False, wait_status=wst
            )

        def _hook_check_attendance_face(args: dict) -> dict:
            if state.page == "patrol":
                return {
                    "ok": False,
                    "error": "patrol_armed",
                    "answer": "当前处于闭店值守，请先刷员工脸关闭闭店值守后再打卡。",
                }
            d_raw = str(args.get("direction") or "").strip().lower()
            if d_raw in ("out", "sign_out", "clock_out", "签退", "下班"):
                direction = "out"
            elif d_raw in ("in", "sign_in", "clock_in", "签到", "上班"):
                direction = "in"
            else:
                direction = state.attendance_voice_direction or "in"
            wait_sec = float(args.get("wait_seconds") or 12.0)
            state.attendance_voice_session = True
            state.attendance_voice_direction = direction
            if state.attendance_voice_auto_return_at > 0:
                state.attendance_voice_auto_return_at = time.monotonic() + 25.0
            if state.page != "attendance":
                _navigate_to_page("attendance", async_face=True)
            # 主动等待下一位员工站到镜头前（自动忽略刚签过到的同事），检测到即刻返回触发 O5 主动询问！
            wst = _wait_attendance_detection(
                direction, max_wait=wait_sec, skip_staff_id=state.attendance_last_punched_id
            )
            return _describe_attendance_face_prompt(
                direction,
                just_opened=False,
                expect_next=bool(state.attendance_last_punched_id),
                wait_status=wst,
            )

        def _hook_confirm_attendance(args: dict) -> dict:
            attendance_wait_cancel_ev.set()
            if state.page == "patrol":
                return {
                    "ok": False,
                    "error": "patrol_armed",
                    "answer": "当前处于闭店值守，请先刷员工脸关闭闭店值守后再打卡。",
                }
            d_raw = str(args.get("direction") or "").strip().lower()
            if d_raw in ("out", "sign_out", "clock_out", "签退", "下班"):
                direction = "out"
            elif d_raw in ("in", "sign_in", "clock_in", "签到", "上班"):
                direction = "in"
            else:
                direction = state.attendance_voice_direction or "in"
            action_zh = "签退" if direction == "out" else "签到"
            state.attendance_voice_session = True
            state.attendance_voice_direction = direction
            sim_m = args.get("sim_mode")
            if sim_m in ("real", "sim_in", "sim_out"):
                state.attendance_sim_mode = sim_m
            if state.page != "attendance":
                _navigate_to_page("attendance", async_face=True)
                _wait_fresh_face_frame(max_wait=1.35, require_face=True)
            elif (time.monotonic() - state.attendance_face_updated_at) > 1.5:
                _wait_fresh_face_frame(max_wait=0.8, require_face=True)
            out = state.execute_attendance_punch(direction=direction, via="voice")
            res = out["result"]
            staff = out["staff"]
            verdict = out["verdict"]
            if res.get("recorded"):
                # 留在打卡页保持相机与 NPU 热待命，供下一位员工连续刷脸；25 秒无人续签自动回主页
                state.attendance_last_punched_id = staff["id"]
                state.attendance_voice_auto_return_at = time.monotonic() + 25.0
                sim_tag = "模拟时段" if out["is_sim"] else ""
                conf = verdict.get("confidence")
                conf_part = f"相似度百分之{int(round(float(conf) * 100))}，" if conf is not None else ""
                clk_t = str(res.get("clock_time") or "")[:5]
                clk_part = f"时间{clk_t}，" if clk_t else ""
                return {
                    "ok": True,
                    "recorded": True,
                    "stay_on_attendance": True,
                    "staff_id": staff["id"],
                    "staff_name": staff["name"],
                    "direction": direction,
                    "confidence": conf,
                    "answer": (
                        f"{sim_tag}{staff['name']}{action_zh}成功，{clk_part}{conf_part}"
                        f"今日在岗{state.metrics['clocked_in']}人。"
                        f"请问还有其他人要{action_zh}吗？如果有请正对摄像头，没有就返回主页。"
                    ),
                }
            if res.get("duplicate"):
                state.attendance_last_punched_id = staff["id"]
                state.attendance_voice_auto_return_at = time.monotonic() + 20.0
                return {
                    "ok": False,
                    "recorded": False,
                    "duplicate": True,
                    "answer": f"{staff['name']}今天已{action_zh}过。还有其他人要{action_zh}吗？没有就返回主页。",
                }
            reason = str(res.get("reason") or verdict.get("reason") or "")
            if reason == "outside_window":
                from src.modules.attendance import window_text
                hm = out["moment"].strftime("%H点%M分")
                return {
                    "ok": False,
                    "recorded": False,
                    "reason": reason,
                    "answer": f"当前{hm}不在考勤时段内，{window_text()}；如需演示请说模拟{action_zh}。",
                }
            if reason in ("face_unregistered", "face_mismatch"):
                return {
                    "ok": False,
                    "recorded": False,
                    "reason": reason,
                    "answer": f"{action_zh}拦截：{verdict['detail']}。",
                }
            return {
                "ok": False,
                "recorded": False,
                "reason": reason,
                "answer": f"{action_zh}拦截：未检测到单人正脸，请单人正对摄像头后再说确认{action_zh}。",
            }

        def _hook_finish_attendance(args: dict) -> dict:
            attendance_wait_cancel_ev.set()
            direction = state.attendance_voice_direction or "in"
            action_zh = "签退" if direction == "out" else "签到"
            state.reset_attendance_voice_session()
            if state.page == "attendance":
                _navigate_to_page("home")
            state.refresh_metrics()
            state.set_toast(f"实时{action_zh}已结束，已返回主页", C_BLUE, duration=2.4)
            return {
                "ok": True,
                "page": "home",
                "clocked_in": state.metrics["clocked_in"],
                "answer": f"好的，本次{action_zh}结束，今日共在岗{state.metrics['clocked_in']}人，已返回主页。",
            }

        def _hook_go_home(args: dict) -> dict:
            attendance_wait_cancel_ev.set()
            if state.page == "patrol":
                return _hook_set_patrol_mode({"action": "close"})
            if state.page == "home":
                if state.voice_modal_open:
                    state.voice_modal_open = False
                    return {"ok": True, "page": "home", "answer": "已关闭弹窗，当前就在主页。"}
                return {"ok": True, "page": "home", "answer": "当前已经在主页了。"}
            _navigate_to_page("home")
            state.refresh_metrics()
            state.set_toast("语音已返回松果掌柜主页", C_BLUE, duration=2.0)
            return {"ok": True, "page": "home", "answer": "已返回主页。"}

        def _hook_set_store_location(args: dict) -> dict:
            loc = str(args.get("location") or "").strip()
            if not loc:
                return {"ok": False, "answer": "请告诉我门店所在的城市或区县名称。"}
            try:
                prof = weather_store.save_store_location(target_db, loc)
            except Exception as exc:
                return {"ok": False, "error": str(exc), "answer": f"设置门店位置失败：{exc}"}
            try:
                wx = weather_store.refresh_store_weather(target_db)
                state.refresh_weather_cache()
                state.set_toast(f"门店位置已设为「{prof['display_name']}」· {wx['summary']}", C_GREEN, duration=3.5)
                return {
                    "ok": True,
                    "profile": prof,
                    "weather": wx,
                    "answer": f"门店位置已设为{prof['display_name']}。{weather_store.format_voice_weather_answer(wx)}",
                }
            except Exception:
                state.refresh_weather_cache()
                state.set_toast(f"门店位置已设为「{prof['display_name']}」", C_GREEN, duration=3.0)
                return {
                    "ok": True,
                    "profile": prof,
                    "answer": f"门店位置已设为{prof['display_name']}，当地天气稍后会自动更新。",
                }

        def _hook_query_weather(args: dict) -> dict:
            loc_over = str(args.get("location") or "").strip() or None
            force_ref = bool(args.get("refresh", False))
            if not loc_over:
                cur = weather_store.get_latest_weather(target_db)
                if not cur.get("configured"):
                    if state.page != "patrol":
                        _navigate_to_page("location")
                    state.set_toast("尚未设置门店位置，请点选或语音告诉松果所在城市", C_AMBER, duration=3.4)
                    return {
                        "ok": False,
                        "need_location": True,
                        "answer": "还没有设置门店位置，已为您打开位置设置页；您可以点选城市，或直接告诉我店在哪个城市。",
                    }
                if cur.get("has_weather") and not force_ref:
                    return {
                        "ok": True,
                        "weather": cur,
                        "cached": True,
                        "answer": weather_store.format_voice_weather_answer(cur),
                    }
            try:
                wx = weather_store.refresh_store_weather(target_db, location_override=loc_over)
                if not loc_over:
                    state.refresh_weather_cache()
                return {
                    "ok": True,
                    "weather": wx,
                    "cached": False,
                    "answer": weather_store.format_voice_weather_answer(wx),
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc), "answer": "暂时拉取不到天气信息，请稍后再试。"}

        def _hook_list_staff_members(args: dict) -> dict:
            rows = staff_store.list_staff(target_db, q=args.get("q"))
            return {
                "ok": True,
                "staff": rows,
                "count": len(rows),
                "answer": staff_store.format_voice_roster_answer(rows),
            }

        def _hook_add_staff_member(args: dict) -> dict:
            try:
                created = staff_store.add_staff(
                    target_db,
                    name=args.get("name", ""),
                    staff_id=args.get("staff_id") or args.get("id"),
                    role=args.get("role"),
                    phone=args.get("phone"),
                    note=args.get("note"),
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "answer": str(exc)}
            state.reload_roster()
            threading.Thread(
                target=_prewarm_staff_checkin_clips,
                name="pineakeeper-staff-clip-add",
                daemon=True,
            ).start()
            state.set_toast(f"语音已新增员工：{created['id']} {created['name']}", C_GREEN, duration=3.2)
            return {
                "ok": True,
                "staff": created,
                "answer": f"已新增员工{created['name']}，工号{created['id']}，岗位{created['role']}。",
            }

        def _hook_update_staff_member(args: dict) -> dict:
            target_key = str(args.get("target") or args.get("staff_id") or args.get("id") or "").strip()
            try:
                updated = staff_store.update_staff(
                    target_db,
                    target_key,
                    name=args["name"] if "name" in args and args["name"] is not None else None,
                    role=args["role"] if "role" in args and args["role"] is not None else None,
                    phone=args["phone"] if "phone" in args and args["phone"] is not None else None,
                    note=args["note"] if "note" in args and args["note"] is not None else None,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "answer": str(exc)}
            state.reload_roster()
            threading.Thread(
                target=_prewarm_staff_checkin_clips,
                name="pineakeeper-staff-clip-upd",
                daemon=True,
            ).start()
            state.set_toast(f"语音已更新员工：{updated['id']} {updated['name']}", C_GREEN, duration=3.2)
            return {
                "ok": True,
                "staff": updated,
                "answer": f"已将{updated['id']}更新为{updated['name']}，岗位{updated['role']}。",
            }

        runtime_hooks.update(
            {
                "set_web_service": _hook_set_web_service,
                "set_patrol_mode": _hook_set_patrol_mode,
                "open_attendance": _hook_open_attendance,
                "check_attendance_face": _hook_check_attendance_face,
                "confirm_attendance": _hook_confirm_attendance,
                "finish_attendance": _hook_finish_attendance,
                "go_home": _hook_go_home,
                "set_store_location": _hook_set_store_location,
                "query_weather": _hook_query_weather,
                "list_staff_members": _hook_list_staff_members,
                "add_staff_member": _hook_add_staff_member,
                "update_staff_member": _hook_update_staff_member,
            }
        )

        def _handle_tamper_evidence_and_vlm(alert_id: int, detail: str):
            def _job():
                if not imu_vlm_lock.acquire(blocking=False):
                    return
                try:
                    # 1. 瞬时补光抓拍 1920x1080 高清取证图，随后立即拉起高频频闪警示
                    ev_path = None
                    try:
                        hd_jpg, _ = _capture_alert_hd_jpeg(with_light=True)
                        if hd_jpg:
                            ev_path = feishu_notify.save_alert_evidence(
                                target_db, alert_id, hd_jpg, kind="tamper"
                            )
                    except Exception:
                        ev_path = None
                    if fill_light is not None:
                        fill_light.trigger_alert_strobe()

                    # 2. 推送飞书红色防搬动告警卡（配了 App ID 自动随卡附 1080p 高清大图）
                    if feishu_notify.is_enabled(target_db, "notify_alert"):
                        fres = feishu_notify.push_tamper_alert(
                            target_db, alert_id, detail, image_path=ev_path
                        )
                        if fres.get("ok") and fres.get("image_sent"):
                            state.set_toast("防搬动高清照已发至飞书群", C_RED, duration=3.5)

                    # 3. 追加 MiniCPM-V 双帧视觉复核
                    res = _run_patrol_once(force_review=True)
                    st = res.get("status", "unknown")
                    state.patrol_last_msg = f"防搬动复核：{st} · {res.get('detail', '')}"
                    state.refresh_metrics()
                finally:
                    imu_vlm_lock.release()
            threading.Thread(target=_job, name="pineakeeper-imu-evidence", daemon=True).start()

        state.callbacks["on_enter_patrol"] = _on_enter_patrol
        state.callbacks["on_leave_patrol"] = _on_leave_patrol
        state.callbacks["on_leave_receipt"] = _on_leave_receipt

        # 后台预合成唤醒短应答音 + 打卡主动询问 O5 同款声线短音频，绝不阻塞首屏启动
        def _prewarm_o5_voice_clips() -> None:
            wake_word.ensure_wake_ack_wav(
                target_db, wake_cfg_box["cfg"].get("reply_text", wake_word.DEFAULT_REPLY_TEXT)
            )
            for p in state.roster[:6]:
                sid = str(p.get("id") or "").strip()
                sname = str(p.get("name") or sid).strip()
                if not sid or not sname:
                    continue
                wake_word.ensure_o5_voice_clip(target_db, f"att_ask_in_{sid}", f"已检测到{sname}，请问是否确认签到？")
                wake_word.ensure_o5_voice_clip(target_db, f"att_done_in_{sid}", f"检测到{sname}，今天已完成签到。")
            wake_word.ensure_o5_voice_clip(target_db, "att_ask_in_yolo", "已检测到员工，请问是否确认签到？")
            wake_word.ensure_o5_voice_clip(target_db, "att_stranger", "未录入人脸，禁止代打卡。")
            wake_word.ensure_o5_voice_clip(
                target_db,
                "idle_att_home",
                "实时打卡长时间未检测到人脸，且实时语音已关闭，已为您自动返回主页。",
                max_dur_sec=10.0,
            )
            wake_word.ensure_o5_voice_clip(
                target_db,
                "idle_rcp_home",
                "拍单核账长时间未使用拍照功能，已为您自动关闭相机并返回主页。",
                max_dur_sec=10.0,
            )

        threading.Thread(
            target=_prewarm_o5_voice_clips,
            name="pineakeeper-wake-ack-init",
            daemon=True,
        ).start()

        # 早(05-10点)/中(11-16点)/晚(17-23点) 门店天气自动定时更新线程（各时段最多查 1 次，失败退避 10 分钟）
        def _weather_auto_scheduler() -> None:
            # 启动后稍等 2 秒避开首帧渲染与唤醒模型加载尖峰
            if stop_event.wait(timeout=2.0):
                return
            next_retry_after = 0.0
            while state.running and not stop_event.is_set():
                now_m = time.monotonic()
                if now_m >= next_retry_after:
                    try:
                        with weather_op_lock:
                            wx = weather_store.maybe_auto_refresh_weather(target_db)
                        if wx is not None:
                            state.refresh_weather_cache()
                    except Exception:
                        next_retry_after = time.monotonic() + 600.0
                if stop_event.wait(timeout=300.0):
                    break

        threading.Thread(
            target=_weather_auto_scheduler,
            name="pineakeeper-weather-sched",
            daemon=True,
        ).start()

        # 先画第一帧让用户瞬间看到「松果掌柜」，再按省流设置进入离线待唤醒或直连 O5
        if start_voice and wake_cfg_box["cfg"].get("enabled") and wake_ctrl.available:
            state.voice_state = "wake_loading"
            state.voice_ticker = "正在加载离线唤醒，等待麦克风就绪…"
        disp.show(render_frame(state, image, mirror_buf=mirror_buf))
        if start_voice:
            with voice_mode_lock:
                if wake_cfg_box["cfg"].get("enabled") and wake_ctrl.available:
                    _enter_standby_locked(update_ticker=True)
                else:
                    _activate_o5_locked(from_wake=False)
        else:
            state.voice_state = "off"

        last_metrics_at = time.monotonic()
        last_imu_at = 0.0
        last_render_at = 0.0
        last_render_key: Optional[tuple] = None
        low_bat_warned = False
        att_no_face_idle_since: list[Optional[float]] = [None]
        rcp_idle_since: list[Optional[float]] = [None]
        state.callbacks["on_receipt_idle_stay"] = lambda: rcp_idle_since.__setitem__(0, time.monotonic())
        state.callbacks["on_attendance_idle_stay"] = lambda: att_no_face_idle_since.__setitem__(0, time.monotonic())
        while state.running and not stop_event.is_set():
            if state.pin_stage:
                state.expire_pin()
            # 1. 读取触屏与机身实体按键，即时处理声光反馈
            tx, ty, pressed = ts.read()
            t_ev = state.handle_touch_event(int(tx), int(ty), bool(pressed))
            had_input = bool(pressed) or (t_ev.get("event") not in ("idle", "hold"))
            if key_watcher is not None and key_watcher.available:
                kev = key_watcher.poll()
                if kev is not None:
                    state.handle_physical_key(kev)
                    had_input = True
            if had_input and state.page == "attendance":
                att_no_face_idle_since[0] = None
                if state.attendance_voice_auto_return_at > 0:
                    state.attendance_voice_auto_return_at = time.monotonic() + 25.0
            if had_input and state.page == "receipt" and not state.receipt_idle_modal_open:
                rcp_idle_since[0] = time.monotonic()

            # 2. 按需刷新数据库指标（仅文件变更时查询，空闲 0.03ms 跳过）、网页连接状态与板载电量
            now = time.monotonic()
            if now - last_metrics_at >= 1.0:
                state.refresh_metrics(force=False)
                if web_ctrl is not None:
                    state.web_status = web_ctrl.status()
                if battery_mon is not None:
                    bat = battery_mon.read()
                    state.battery = bat
                    if bat.get("low") and not low_bat_warned:
                        low_bat_warned = True
                        state.set_toast(f"设备电量偏低（{bat.get('percent')}%），请及时充电", C_RED, duration=4.5)
                        audio.play("error")
                    elif not bat.get("low"):
                        low_bat_warned = False
                last_metrics_at = now

                # 2.15 语音连续签到静默无人续签兜底：确认后 25 秒若无新员工入画则自动返回主页释放相机与 NPU
                if (
                    state.page == "attendance"
                    and state.attendance_voice_session
                    and state.attendance_voice_auto_return_at > 0
                    and now >= state.attendance_voice_auto_return_at
                ):
                    mid_now = state.attendance_matched_staff_id
                    has_new_waiting = bool(mid_now and mid_now != state.attendance_last_punched_id)
                    if not has_new_waiting:
                        _navigate_to_page("home")
                        state.refresh_metrics()
                        state.set_toast("无人继续签到，已自动返回主页", C_BLUE, duration=2.4)
                    else:
                        state.attendance_voice_auto_return_at = now + 15.0

                # 2.16 实时打卡页：长时间无人脸且实时语音 O5 已关闭 -> 弹出10秒倒计时窗 -> 结束自动返回主页、播报原因并写日志
                att_idle_eligible = (
                    state.page == "attendance"
                    and (not voice.is_active())
                    and state.attendance_person_count == 0
                    and (not state.attendance_faces)
                    and (not face_enroll_req.get("staff_id"))
                    and (not att_proactive["speaking"])
                )
                if att_idle_eligible:
                    if state.attendance_idle_modal_open:
                        if state.attendance_idle_deadline > 0 and now >= state.attendance_idle_deadline:
                            state.dismiss_attendance_idle_modal()
                            att_no_face_idle_since[0] = None
                            _navigate_to_page("home")
                            detail = (
                                f"实时打卡连续{int(ATTENDANCE_NO_FACE_IDLE_SEC)}秒未检测到人脸且实时语音已关闭，"
                                f"{int(ATTENDANCE_IDLE_COUNTDOWN_SEC)}秒倒计时结束已自动返回主页释放相机与NPU"
                            )
                            record_system_event(
                                target_db,
                                page="attendance",
                                reason="attendance_no_face_idle",
                                detail=detail,
                                spoken=True,
                                moment=state.now_dt(),
                            )
                            state.refresh_metrics()
                            state.set_toast("长时间未检测到人脸且语音已关，已自动返回主页", C_BLUE, duration=3.8)
                            _speak_idle_return_async(
                                "idle_att_home",
                                "实时打卡长时间未检测到人脸，且实时语音已关闭，已为您自动返回主页。",
                            )
                    else:
                        if att_no_face_idle_since[0] is None:
                            att_no_face_idle_since[0] = now
                        elif (now - att_no_face_idle_since[0]) >= ATTENDANCE_NO_FACE_IDLE_SEC:
                            state.open_attendance_idle_modal(countdown_sec=ATTENDANCE_IDLE_COUNTDOWN_SEC)
                            audio.play("tap")
                else:
                    att_no_face_idle_since[0] = None
                    if state.attendance_idle_modal_open:
                        state.dismiss_attendance_idle_modal()

                # 2.17 拍单核账页：长时间未使用拍照取景功能 -> 弹出10秒倒计时窗 -> 结束自动返回主页、播报原因并写日志
                rcp_in_preview = (
                    state.page == "receipt"
                    and (not state.receipt_busy)
                    and (not receipt_capture_req.is_set())
                    and (
                        state.receipt_preview_mode
                        or (state.current_stall_draft() is None and state.current_pending_receipt() is None)
                    )
                )
                if rcp_in_preview:
                    if state.receipt_idle_modal_open:
                        if state.receipt_idle_deadline > 0 and now >= state.receipt_idle_deadline:
                            state.dismiss_receipt_idle_modal()
                            rcp_idle_since[0] = None
                            _navigate_to_page("home")
                            detail = (
                                f"拍单核账连续{int(RECEIPT_IDLE_WARN_SEC)}秒未使用拍照功能，"
                                f"{int(RECEIPT_IDLE_COUNTDOWN_SEC)}秒倒计时结束已自动返回主页并关闭相机与补光灯"
                            )
                            record_system_event(
                                target_db,
                                page="receipt",
                                reason="receipt_idle_timeout",
                                detail=detail,
                                spoken=True,
                                moment=state.now_dt(),
                            )
                            state.refresh_metrics()
                            state.set_toast("长时间未使用拍单功能，已自动返回主页", C_AMBER, duration=3.8)
                            _speak_idle_return_async(
                                "idle_rcp_home",
                                "拍单核账长时间未使用拍照功能，已为您自动关闭相机并返回主页。",
                            )
                    else:
                        if rcp_idle_since[0] is None:
                            rcp_idle_since[0] = now
                        elif (now - rcp_idle_since[0]) >= RECEIPT_IDLE_WARN_SEC:
                            state.open_receipt_idle_modal(countdown_sec=RECEIPT_IDLE_COUNTDOWN_SEC)
                            audio.play("tap")
                else:
                    rcp_idle_since[0] = None
                    if state.receipt_idle_modal_open:
                        state.dismiss_receipt_idle_modal()

                # 2.2 语音省流自动休眠检查（先自动清理已过期待核草稿，杜绝内存中过期草稿永久锁死自动休眠）
                if state.stall_drafts_list:
                    cur_dt = state.now_dt()
                    has_expired = False
                    for _dr in state.stall_drafts_list:
                        exp_s = _dr.get("expires_at")
                        if exp_s:
                            try:
                                if cur_dt > datetime.fromisoformat(str(exp_s)):
                                    has_expired = True
                                    break
                            except ValueError:
                                pass
                    if has_expired:
                        state._reload_pending_receipts()
                        state.refresh_metrics(force=True)

                if voice.is_active():
                    req_at = sleep_requested_at[0]
                    idle_limit = int(wake_cfg_box["cfg"].get("idle_sleep_sec") or 0)
                    wake_on = bool(wake_cfg_box["cfg"].get("enabled"))
                    if req_at > 0 and now >= req_at:
                        with voice_mode_lock:
                            if voice.is_active():
                                voice.stop()
                                _enter_standby_locked(update_ticker=True)
                                state.set_toast(f"已进入省流待命（喊「{state.wake_primary_phrase}」即醒）", C_BLUE, duration=2.6)
                    else:
                        do_sleep, eff_idle = should_auto_sleep_o5(
                            wake_enabled=wake_on,
                            idle_limit_sec=idle_limit,
                            voice_state=state.voice_state,
                            idle_elapsed_sec=(now - voice_activity_at[0]),
                            page=state.page,
                            has_active_draft=bool(state.stall_drafts_list),
                        )
                        if do_sleep:
                            with voice_mode_lock:
                                if voice.is_active():
                                    voice.stop()
                                    _enter_standby_locked(update_ticker=True)
                                    state.set_toast(
                                        f"静默 {eff_idle} 秒已自动省流休眠，喊「{state.wake_primary_phrase}」即醒",
                                        C_BLUE,
                                        duration=3.0,
                                    )

            # 2.5 六轴 IMU 轮询（~10Hz）：俯拍切拍单 / 稳拍提示 / 闭店防搬动触发 MiniCPM-V
            if imu_reader.available and (now - last_imu_at) >= 0.10:
                last_imu_at = now
                sample = imu_reader.read(ts=now)
                if sample is not None:
                    g = gesture_guard.update(sample, page=state.page)
                    state.imu_steady = g["steady"]
                    state.imu_gyro_dps = g["gyro_dps"]
                    state.imu_tilt_deg = g["tilt_deg"]
                    if g["auto_open_receipt"] and state.page == "home" and not state.pin_stage:
                        state.page = "receipt"
                        state.receipt_preview_mode = True
                        state._reload_pending_receipts()
                        state.set_toast("检测到俯拍手势 · 已自动进入拍单取景", C_BLUE, duration=2.4)
                        audio.play("tap")
                    if state.page == "patrol" and tamper_guard.armed:
                        evt = tamper_guard.update(sample)
                        if evt is not None:
                            rec = imu_guard.record_tamper_event(target_db, evt["detail"])
                            state.imu_patrol_status = f"物理防搬动告警 · {evt['detail']}"
                            state.patrol_last_msg = f"[六轴告警] {evt['detail']}，正在高清抓拍并推飞书..."
                            state.set_toast(f"防搬动告警：{evt['detail']}", C_RED, duration=4.0)
                            if voice is not None and voice.is_active():
                                with voice_mode_lock:
                                    if voice.is_active():
                                        voice.stop()
                                        _enter_standby_locked(update_ticker=False)
                            spoken = alarm_speaker.speak_alarm("tamper") if alarm_speaker is not None else "off"
                            if spoken != "playing":
                                audio.play("error")
                            state.refresh_metrics()
                            _handle_tamper_evidence_and_vlm(int(rec["alert_id"]), evt["detail"])
                        else:
                            if tamper_guard.baseline is None:
                                state.imu_patrol_status = f"{imu_reader.chip_name} 正在校准静置基准，请放稳设备..."
                            else:
                                state.imu_patrol_status = f"{imu_reader.chip_name} 静置守护中 · 偏移 {tamper_guard.last_tilt_deg:.1f}°"

            # 3. 实时取景（打卡/闭店人脸验证 640x480；拍单 1600x900 所见即所得）
            cam_frame = None
            yolo_boxes = []
            patrol_verifying = state.page == "patrol" and state.patrol_verify_active
            if patrol_verifying and not patrol_voice_verify_in_progress[0] and state.patrol_verify_until > 0 and now > state.patrol_verify_until:
                state.cancel_patrol_face_verify(toast="员工人脸验证超时，继续保持闭店值守")
                patrol_verifying = False
            need_preview = (
                (state.page == "attendance" and (not state.attendance_idle_modal_open))
                or patrol_verifying
                or (
                    state.page == "receipt"
                    and (not state.receipt_idle_modal_open)
                    and (
                        state.receipt_preview_mode
                        or (state.current_stall_draft() is None and state.current_pending_receipt() is None)
                    )
                    and (not state.receipt_busy or receipt_capture_req.is_set())
                )
            )
            auto_disarm_candidate = None
            with cam_lock:
                if fill_light is not None:
                    fill_light.set_active(bool(need_preview and state.page == "receipt" and not state.receipt_busy))
                if need_preview:
                    try:
                        want_w, want_h = RECEIPT_SIZE if state.page == "receipt" else (SCREEN_W, SCREEN_H)
                        c = _ensure_preview_cam(want_w, want_h)
                        raw_frame = c.read()
                        if raw_frame is not None:
                            if state.page == "receipt":
                                # C++ 硬件缩放到 400x225（保持 16:9 原画幅零裁切）供屏幕流畅预览与定格显示
                                cam_frame = raw_frame.resize(400, 225)
                                if receipt_capture_req.is_set():
                                    receipt_capture_req.clear()
                                    if fill_light is not None:
                                        fill_light.set_active(False)
                                    state.receipt_frozen_rgb = cam_frame.to_bytes()
                                    state.receipt_frozen_size = (400, 225)
                                    state.receipt_stage_text = "① 已拍下 1600×900 原图（可移开纸单）"
                                    jpeg = raw_frame.to_jpeg(85).to_bytes()
                                    sz = (int(raw_frame.width()), int(raw_frame.height()))
                                    _scan_receipt_jpeg_async(jpeg, sz)
                            else:
                                cam_frame = raw_frame
                                if face_rec is not None and face_rec.available:
                                    if state.page == "attendance":
                                        pend_sid = face_enroll_req.get("staff_id")
                                        if pend_sid:
                                            face_enroll_req["staff_id"] = None
                                            eres = face_rec.enroll(cam_frame, pend_sid)
                                            if eres.get("ok"):
                                                state.enrolled_staff_ids = face_rec.enrolled_ids
                                                state.has_enrolled_face_file = face_rec.has_saved_faces_file()
                                                sname = state.staff_name_by_id(pend_sid)
                                                msg = f"已录入 {pend_sid} {sname} 人脸特征（纯本地存储）"
                                                state.attendance_last_msg = msg
                                                state.set_toast(msg, C_GREEN, duration=3.2)
                                                audio.play("confirm")
                                            else:
                                                emsg = f"人脸录入未完成：{eres.get('error', '请重试')}"
                                                state.attendance_last_msg = emsg
                                                state.set_toast(emsg, C_RED, duration=3.2)
                                                audio.play("error")
                                    faces_out, _ = face_rec.recognize_frame(cam_frame)
                                    state.enrolled_staff_ids = face_rec.enrolled_ids
                                    state.update_attendance_faces(faces_out)
                                    face_frame_event.set()
                                    # 闭店刷脸核验窗开启时，连续 2 帧识别同一员工后进入本机口令核验
                                    if patrol_verifying and not patrol_voice_verify_in_progress[0]:
                                        ver = face_id.evaluate_staff_face_verification(
                                            faces=faces_out, enrolled_ids=state.enrolled_staff_ids
                                        )
                                        if ver["verified"]:
                                            sid_v = str(ver["staff_id"])
                                            if state.patrol_verify_last_sid == sid_v:
                                                state.patrol_verify_streak += 1
                                            else:
                                                state.patrol_verify_last_sid = sid_v
                                                state.patrol_verify_streak = 1
                                            if state.patrol_verify_streak >= 2:
                                                auto_disarm_candidate = (sid_v, ver.get("confidence"))
                                        else:
                                            state.patrol_verify_streak = 0
                                            state.patrol_verify_last_sid = None
                                else:
                                    det = _ensure_yolo()
                                    if det is not None:
                                        det_in = (
                                            cam_frame
                                            if (cam_frame.width() == det.input_width() and cam_frame.height() == det.input_height())
                                            else cam_frame.resize(det.input_width(), det.input_height())
                                        )
                                        sx = cam_frame.width() / float(det_in.width())
                                        sy = cam_frame.height() / float(det_in.height())
                                        objs = det.detect(det_in, conf_th=0.45, iou_th=0.45)
                                        for o in objs:
                                            if o.class_id == 0:
                                                yolo_boxes.append((int(o.x * sx), int(o.y * sy), int(o.w * sx), int(o.h * sy)))
                                        state.attendance_person_count = len(yolo_boxes)
                                        state.attendance_face_updated_at = time.monotonic()
                                        face_frame_event.set()
                    except Exception:
                        if receipt_capture_req.is_set():
                            receipt_capture_req.clear()
                            state.receipt_busy = False
                        _close_preview_cam()
                else:
                    _close_preview_cam()
            if auto_disarm_candidate is not None and state.patrol_verify_active:
                sid_d, conf_d = auto_disarm_candidate
                state.disarm_patrol_verified(staff_id=sid_d, confidence=conf_d, via="face_auto")
                audio.play("tap")

            # 3.5 打卡页实时入画/再次入画主动语音询问（覆盖手动点进实时打卡 + 同一员工离开>=2s后再进入 + 换下一位员工）
            if (
                state.page == "attendance"
                and need_preview
                and not att_proactive["in_flight_tool"]
                and not att_proactive["speaking"]
                and not face_enroll_req.get("staff_id")
            ):
                now_p = time.monotonic()
                with state._lock:
                    mid_p = state.attendance_matched_staff_id
                    p_cnt_p = state.attendance_person_count
                    has_enr_p = bool(state.enrolled_staff_ids) or bool(state.has_enrolled_face_file)
                    cur_st_p = state.active_staff()
                if mid_p:
                    cur_key_p: Optional[tuple] = ("staff", mid_p)
                    need_streak = 2
                elif (not has_enr_p) and p_cnt_p == 1:
                    cur_key_p = ("yolo", cur_st_p.get("id"))
                    need_streak = 2
                elif has_enr_p and p_cnt_p == 1 and not mid_p:
                    cur_key_p = ("stranger",)
                    need_streak = 6
                else:
                    cur_key_p = None
                    need_streak = 2

                if cur_key_p is None:
                    if p_cnt_p == 0:
                        if att_proactive["absent_since"] is None:
                            att_proactive["absent_since"] = now_p
                        elif (now_p - att_proactive["absent_since"]) >= 2.0:
                            # 离开镜头 >= 2 秒后清空已播报标记，再次正对摄像头立即重新主动询问！
                            att_proactive["prompted_key"] = None
                    att_proactive["cand_key"] = None
                    att_proactive["cand_streak"] = 0
                else:
                    att_proactive["absent_since"] = None
                    if att_proactive["cand_key"] == cur_key_p:
                        att_proactive["cand_streak"] += 1
                    else:
                        att_proactive["cand_key"] = cur_key_p
                        att_proactive["cand_streak"] = 1
                    voice_quiet = (not voice.is_active()) or ((now_p - voice_activity_at[0]) >= 3.5)
                    if (
                        att_proactive["cand_streak"] >= need_streak
                        and cur_key_p != att_proactive["prompted_key"]
                        and voice_quiet
                    ):
                        att_dir = state.attendance_voice_direction or ("out" if state.attendance_sim_mode == "sim_out" else "in")
                        act_zh = "签退" if att_dir == "out" else "签到"
                        if cur_key_p[0] == "staff":
                            sid_p = str(cur_key_p[1])
                            sname_p = state.staff_name_by_id(sid_p)
                            done_p = state.has_staff_punched_today(sid_p, att_dir)
                            if done_p:
                                ck, tx, wake_after = f"att_done_{att_dir}_{sid_p}", f"检测到{sname_p}，今天已完成{act_zh}。", False
                            else:
                                ck, tx, wake_after = f"att_ask_{att_dir}_{sid_p}", f"已检测到{sname_p}，请问是否确认{act_zh}？", True
                        elif cur_key_p[0] == "yolo":
                            ck, tx, wake_after = f"att_ask_{att_dir}_yolo", f"已检测到员工，请问是否确认{act_zh}？", True
                        else:
                            ck, tx, wake_after = "att_stranger", "未录入人脸，禁止代打卡。", False
                        _trigger_attendance_proactive_voice(
                            ck, tx, prompted_key=cur_key_p, wake_o5_after=wake_after
                        )

            # 4. 脏检查 + 自适应帧率推屏（静止页零重绘 CPU < 2%；仅在可见动画或触控发生时连续刷新）
            now_r = time.monotonic()
            ripples_active = state.prune_expired_ripples(now_r)
            marquee_active = (
                state.page == "home"
                and not state.pin_stage
                and not state.voice_modal_open
                and now_r < state.voice_highlight_until
                and len(state.voice_ticker) > 24
            )
            voice_waves_active = state.voice_state == "online" and not state.pin_stage
            has_anim = (
                need_preview
                or had_input
                or ripples_active
                or marquee_active
                or voice_waves_active
            )
            if has_anim:
                if need_preview:
                    min_render_interval = 0.025
                elif ripples_active or marquee_active:
                    min_render_interval = 0.06
                else:
                    min_render_interval = 0.10
                if had_input or (now_r - last_render_at) >= min_render_interval:
                    frame_img = render_frame(
                        state, image, camera_frame=cam_frame, yolo_boxes=yolo_boxes, mirror_buf=mirror_buf
                    )
                    disp.show(frame_img)
                    last_render_at = now_r
                    last_render_key = None
            else:
                rkey = state.visual_state_key(now_r)
                if rkey != last_render_key:
                    frame_img = render_frame(
                        state, image, camera_frame=cam_frame, yolo_boxes=yolo_boxes, mirror_buf=mirror_buf
                    )
                    disp.show(frame_img)
                    last_render_at = now_r
                    last_render_key = rkey
            time.sleep(0.02 if need_preview else (0.025 if (ripples_active or marquee_active) else 0.04))

        return 0
    finally:
        stop_event.set()
        if wake_ctrl is not None:
            try:
                wake_ctrl.stop()
            except Exception:
                pass
        if voice is not None:
            voice.stop()
        if web_ctrl is not None:
            try:
                web_ctrl.stop()
            except Exception:
                pass
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        if server_thread is not None:
            server_thread.join(timeout=2.0)
        if cam is not None:
            try:
                cam.close()
            except Exception:
                pass
        if audio is not None:
            audio.close()
        if fill_light is not None:
            try:
                fill_light.close()
            except Exception:
                pass
        if key_watcher is not None:
            try:
                key_watcher.close()
            except Exception:
                pass
        if face_rec is not None:
            try:
                face_rec.close()
            except Exception:
                pass
        if alarm_speaker is not None:
            try:
                alarm_speaker.stop()
            except Exception:
                pass
        if disp is not None:
            try:
                disp.close()
            except Exception:
                pass
            disp = None
        import gc
        gc.collect()
        release_app_busy(busy_path)
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass
        if escaped_launcher:
            _restore_launcher()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="松果掌柜（PineaKeeper）统一板端触屏＋实时语音应用")
    ap.add_argument("--demo", action="store_true", help="使用独立演示目录与账本")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="持久化 SQLite 业务库路径")
    ap.add_argument("--port", type=int, default=8001, help="本地回环工具服务端口（默认 8001）")
    ap.add_argument("--web-port", "--mirror-port", dest="mirror_port", type=int, default=DEFAULT_WEB_PORT, help="局域网网页工作台与投屏端口（默认 8088，0 为禁用）")
    ap.add_argument("--web-on", action="store_true", help="启动时默认开启局域网网页工作台（默认关闭，需在设备屏幕点开）")
    ap.add_argument("--enable-stock", action="store_true", help="开启货位盘点与留货扩展模块（备齐箱子/袋装后启用）")
    ap.add_argument("--no-voice", action="store_true", help="启动时不自动拉起 O5 语音（可在顶栏随时点开）")
    ap.add_argument("--grant-seconds", type=int, default=3600, help="本地拍摄与草稿在场授权窗口秒数")
    raw = sys.argv[1:] if argv is None else list(argv)
    # MaixCAM2 桌面 launcher 拉起 Python 应用时会传入空字符串参数 ""，予以过滤
    cleaned = [a for a in raw if isinstance(a, str) and a.strip() != ""]
    return ap.parse_args(cleaned)


def main(argv=None) -> int:
    args = parse_args(argv)
    from src import store_data
    return run_app(
        db_path=store_data.demo_for(args.db) if args.demo else args.db,
        port=args.port,
        mirror_port=args.mirror_port,
        web_on=args.web_on,
        enable_stock=args.enable_stock,
        start_voice=not args.no_voice,
        grant_seconds=args.grant_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
