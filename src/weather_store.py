#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）门店位置配置与早/中/晚自动天气服务（零第三方依赖）。

核心能力：
- 门店位置私有持久化于 `<db_dir>/store_profile.json`（权限 `0o600`，绝不进仓）；
- 天气快照持久化于 SQLite `weather_snapshots` 表，支持按天记录「早(05:00-10:59)/中(11:00-16:59)/晚(17:00-23:59)」三时段各查一次；
- 默认数据源：Open-Meteo 免费开源接口（零 API Key，支持中文城市地理编码 + Asia/Shanghai 实时与当日温差），失败自动回落 wttr.in；
- 为主页展示、O5 实时语音查天气（默认查门店位置）与确认销售入账记录当时天气提供统一数据源。
"""
from __future__ import annotations

import json
import os
import sqlite3
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

SHANGHAI = timezone(timedelta(hours=8))

SLOT_LABELS = {
    "morning": "早",
    "noon": "中",
    "evening": "晚",
}

# 常用板栗主产区与全国主要城市预置坐标（板端触屏一键选定，零地理编码延迟）
PRESET_LOCATIONS: list[dict[str, Any]] = [
    {"name": "迁西", "display_name": "河北·迁西", "latitude": 40.1436, "longitude": 118.3008},
    {"name": "北京", "display_name": "北京市", "latitude": 39.9042, "longitude": 116.4074},
    {"name": "上海", "display_name": "上海市", "latitude": 31.2304, "longitude": 121.4737},
    {"name": "杭州", "display_name": "浙江·杭州", "latitude": 30.2741, "longitude": 120.1551},
    {"name": "广州", "display_name": "广东·广州", "latitude": 23.1291, "longitude": 113.2644},
    {"name": "深圳", "display_name": "广东·深圳", "latitude": 22.5431, "longitude": 114.0579},
    {"name": "成都", "display_name": "四川·成都", "latitude": 30.5728, "longitude": 104.0668},
    {"name": "南京", "display_name": "江苏·南京", "latitude": 32.0603, "longitude": 118.7969},
    {"name": "武汉", "display_name": "湖北·武汉", "latitude": 30.5928, "longitude": 114.3055},
    {"name": "西安", "display_name": "陕西·西安", "latitude": 34.3416, "longitude": 108.9398},
    {"name": "郑州", "display_name": "河南·郑州", "latitude": 34.7466, "longitude": 113.6253},
    {"name": "天津", "display_name": "天津市", "latitude": 39.0842, "longitude": 117.2009},
    {"name": "青岛", "display_name": "山东·青岛", "latitude": 36.0671, "longitude": 120.3826},
    {"name": "苏州", "display_name": "江苏·苏州", "latitude": 31.2989, "longitude": 120.5853},
    {"name": "沈阳", "display_name": "辽宁·沈阳", "latitude": 41.8057, "longitude": 123.4315},
    {"name": "昆明", "display_name": "云南·昆明", "latitude": 24.8801, "longitude": 102.8329},
]

_PRESET_BY_NAME: dict[str, dict[str, Any]] = {}
for _p in PRESET_LOCATIONS:
    _PRESET_BY_NAME[_p["name"]] = _p
    _PRESET_BY_NAME[_p["name"] + "市"] = _p
    _PRESET_BY_NAME[_p["name"] + "县"] = _p
    _PRESET_BY_NAME[_p["display_name"]] = _p

_WMO_ZH = {
    0: "晴",
    1: "晴转多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "浓毛毛雨",
    56: "冻毛毛雨",
    57: "冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "大冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨",
}

_WTTR_EN_ZH = {
    "sunny": "晴",
    "clear": "晴",
    "partly cloudy": "多云",
    "cloudy": "阴",
    "overcast": "阴",
    "mist": "薄雾",
    "fog": "雾",
    "light rain": "小雨",
    "moderate rain": "中雨",
    "heavy rain": "大雨",
    "patchy rain possible": "零星小雨",
    "light snow": "小雪",
    "moderate snow": "中雪",
    "heavy snow": "大雪",
    "thunder": "雷阵雨",
}


def wmo_code_to_zh(code: Any) -> str:
    try:
        return _WMO_ZH.get(int(code), "多云")
    except (TypeError, ValueError):
        return "多云"


def profile_path_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "store_profile.json"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS weather_snapshots(
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             biz_date TEXT NOT NULL,
             slot TEXT NOT NULL,
             location TEXT NOT NULL,
             condition TEXT NOT NULL,
             temp_c REAL,
             temp_low_c REAL,
             temp_high_c REAL,
             humidity INTEGER,
             wind_kmh REAL,
             summary TEXT NOT NULL,
             source TEXT NOT NULL DEFAULT 'open-meteo',
             fetched_at TEXT NOT NULL,
             UNIQUE(biz_date, slot, location)
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_weather_date_loc ON weather_snapshots(biz_date, location, id)"
    )


def current_weather_slot(dt: Optional[datetime] = None) -> str:
    """将任意时刻映射到早/中/晚三个业务时段之一（手动刷新始终落入当前时段）。"""
    h = (dt or datetime.now(SHANGHAI)).hour
    if h < 11:
        return "morning"
    if h < 17:
        return "noon"
    return "evening"


def auto_weather_slot(dt: Optional[datetime] = None) -> Optional[str]:
    """自动定时刷新时段：早(05:00-10:59)、中(11:00-16:59)、晚(17:00-23:59)各查一次；凌晨0-4点静默不查。"""
    h = (dt or datetime.now(SHANGHAI)).hour
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 17:
        return "noon"
    if h >= 17:
        return "evening"
    return None


def load_store_profile(db_path: Path) -> dict[str, Any]:
    """读取私有门店位置配置；未设置时 location 为空字符串。"""
    p = profile_path_for_db(db_path)
    base: dict[str, Any] = {
        "store_name": "松果板栗档口",
        "location": "",
        "display_name": "",
        "latitude": None,
        "longitude": None,
        "updated_at": "",
    }
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base["store_name"] = str(raw.get("store_name") or base["store_name"]).strip()
            base["location"] = str(raw.get("location") or "").strip()
            base["display_name"] = str(raw.get("display_name") or base["location"]).strip()
            if raw.get("latitude") is not None and raw.get("longitude") is not None:
                base["latitude"] = float(raw["latitude"])
                base["longitude"] = float(raw["longitude"])
            base["updated_at"] = str(raw.get("updated_at") or "")
    except Exception:
        pass
    return base


def _http_get_json(url: str, *, timeout: float = 8.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "PineaKeeper/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def geocode_location(
    location: str,
    *,
    http_get: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """将中文城市/区县名称解析为经纬度（优先命中内置常用城市，否则调用 Open-Meteo 地理编码）。"""
    loc = str(location or "").strip()
    if not loc:
        raise ValueError("门店位置不能为空")
    hit = _PRESET_BY_NAME.get(loc)
    if hit is not None:
        return {
            "location": hit["name"],
            "display_name": hit["display_name"],
            "latitude": float(hit["latitude"]),
            "longitude": float(hit["longitude"]),
        }
    # 尝试去掉尾部“市/县/区”再匹配内置表
    stripped = loc.rstrip("市县区")
    if stripped and stripped in _PRESET_BY_NAME:
        hit2 = _PRESET_BY_NAME[stripped]
        return {
            "location": loc,
            "display_name": loc,
            "latitude": float(hit2["latitude"]),
            "longitude": float(hit2["longitude"]),
        }

    getter = http_get or _http_get_json
    candidates = [loc]
    if stripped and stripped != loc:
        candidates.append(stripped)
    # 若输入类似「河北省迁西县」或「浙江杭州」，补充后段地名作为候选
    for sep in ("省", "市", "·", " ", "/"):
        if sep in loc:
            tail = loc.split(sep)[-1].strip().rstrip("市县区")
            if tail and tail not in candidates:
                candidates.append(tail)

    for cand in candidates:
        url = (
            "https://geocoding-api.open-meteo.com/v1/search?name="
            + urllib.parse.quote(cand)
            + "&count=5&language=zh&format=json"
        )
        try:
            data = getter(url)
        except Exception:
            continue
        results = (data or {}).get("results") or []
        if not results:
            continue
        # 优先选择中国大陆/港澳台结果
        cn = [r for r in results if str(r.get("country_code") or "").upper() in ("CN", "HK", "MO", "TW")]
        best = cn[0] if cn else results[0]
        name = str(best.get("name") or cand)
        admin1 = str(best.get("admin1") or "").strip()
        disp = f"{admin1}·{name}" if admin1 and admin1 not in name else name
        return {
            "location": loc,
            "display_name": disp,
            "latitude": float(best["latitude"]),
            "longitude": float(best["longitude"]),
        }

    # 即使离线或地理编码暂不可达，仍允许保存位置名称（后续有网时可由 wttr.in 或重试地理编码解析）
    return {
        "location": loc,
        "display_name": loc,
        "latitude": None,
        "longitude": None,
    }


def save_store_location(
    db_path: Path,
    location: str,
    *,
    store_name: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    display_name: Optional[str] = None,
    http_get: Optional[Callable[[str], Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> dict[str, Any]:
    """保存门店位置至私有 `store_profile.json`（权限 0o600）。"""
    loc = str(location or "").strip()
    if not loc:
        raise ValueError("请输入门店所在城市或区县")
    if len(loc) > 40:
        raise ValueError("门店位置名称过长")
    cur = load_store_profile(db_path)
    if latitude is None or longitude is None:
        geo = geocode_location(loc, http_get=http_get)
        latitude = geo.get("latitude")
        longitude = geo.get("longitude")
        if not display_name:
            display_name = geo.get("display_name") or loc
        loc = geo.get("location") or loc
    now = now_fn() if now_fn else datetime.now(SHANGHAI)
    profile = {
        "store_name": str(store_name or cur.get("store_name") or "松果板栗档口").strip(),
        "location": loc,
        "display_name": str(display_name or loc).strip(),
        "latitude": float(latitude) if latitude is not None else None,
        "longitude": float(longitude) if longitude is not None else None,
        "updated_at": now.replace(microsecond=0).isoformat(),
    }
    p = profile_path_for_db(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return profile


def _format_weather_summary(
    condition: str,
    temp_c: Optional[float],
    low_c: Optional[float],
    high_c: Optional[float],
) -> str:
    parts = [condition or "未知"]
    if temp_c is not None:
        parts.append(f"{round(float(temp_c))}℃")
    if low_c is not None and high_c is not None:
        parts.append(f"({round(float(low_c))}~{round(float(high_c))}℃)")
    return " ".join(parts)


def fetch_weather_online(
    location: str,
    *,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    http_get: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """实时拉取指定位置天气（优先 Open-Meteo，异常时自动回落 wttr.in）。"""
    getter = http_get or _http_get_json
    loc = str(location or "").strip()
    if not loc:
        raise ValueError("尚未设置门店位置")

    lat, lon, disp = latitude, longitude, loc
    if lat is None or lon is None:
        geo = geocode_location(loc, http_get=getter)
        lat, lon = geo.get("latitude"), geo.get("longitude")
        disp = geo.get("display_name") or loc

    # 1. 首选 Open-Meteo（零 Key、结构清晰、支持中国时区与当日温差）
    if lat is not None and lon is not None:
        wx_url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={float(lat):.4f}&longitude={float(lon):.4f}"
            "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min,weather_code"
            "&timezone=Asia%2FShanghai&forecast_days=1"
        )
        try:
            data = getter(wx_url)
            cur = (data or {}).get("current") or {}
            daily = (data or {}).get("daily") or {}
            temp_c = float(cur["temperature_2m"]) if cur.get("temperature_2m") is not None else None
            hum = int(round(float(cur["relative_humidity_2m"]))) if cur.get("relative_humidity_2m") is not None else None
            wind = round(float(cur["wind_speed_10m"]), 1) if cur.get("wind_speed_10m") is not None else None
            code = cur.get("weather_code")
            if code is None and daily.get("weather_code"):
                code = daily["weather_code"][0]
            cond = wmo_code_to_zh(code)
            low_c = float(daily["temperature_2m_min"][0]) if daily.get("temperature_2m_min") else None
            high_c = float(daily["temperature_2m_max"][0]) if daily.get("temperature_2m_max") else None
            return {
                "location": loc,
                "display_name": disp,
                "latitude": float(lat),
                "longitude": float(lon),
                "condition": cond,
                "temp_c": round(temp_c, 1) if temp_c is not None else None,
                "temp_low_c": round(low_c, 1) if low_c is not None else None,
                "temp_high_c": round(high_c, 1) if high_c is not None else None,
                "humidity": hum,
                "wind_kmh": wind,
                "summary": _format_weather_summary(cond, temp_c, low_c, high_c),
                "source": "open-meteo",
            }
        except Exception:
            pass

    # 2. 兜底 wttr.in JSON
    wttr_url = f"https://wttr.in/{urllib.parse.quote(loc)}?format=j1&lang=zh"
    data = getter(wttr_url)
    cc = ((data or {}).get("current_condition") or [{}])[0]
    wd = ((data or {}).get("weather") or [{}])[0]
    raw_desc = ""
    for k in ("lang_zh", "weatherDesc"):
        arr = cc.get(k)
        if isinstance(arr, list) and arr and isinstance(arr[0], dict) and arr[0].get("value"):
            raw_desc = str(arr[0]["value"]).strip()
            break
    cond = _WTTR_EN_ZH.get(raw_desc.lower(), raw_desc or "多云")
    temp_c = float(cc["temp_C"]) if cc.get("temp_C") is not None else None
    hum = int(cc["humidity"]) if cc.get("humidity") is not None else None
    wind = float(cc["windspeedKmph"]) if cc.get("windspeedKmph") is not None else None
    low_c = float(wd["mintempC"]) if wd.get("mintempC") is not None else None
    high_c = float(wd["maxtempC"]) if wd.get("maxtempC") is not None else None
    return {
        "location": loc,
        "display_name": disp,
        "latitude": lat,
        "longitude": lon,
        "condition": cond,
        "temp_c": round(temp_c, 1) if temp_c is not None else None,
        "temp_low_c": round(low_c, 1) if low_c is not None else None,
        "temp_high_c": round(high_c, 1) if high_c is not None else None,
        "humidity": hum,
        "wind_kmh": wind,
        "summary": _format_weather_summary(cond, temp_c, low_c, high_c),
        "source": "wttr.in",
    }


def _save_snapshot(
    db_path: Path,
    wx: dict[str, Any],
    *,
    biz_date: str,
    slot: str,
    fetched_at: str,
) -> dict[str, Any]:
    with closing(sqlite3.connect(Path(db_path), timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        ensure_schema(conn)
        conn.execute(
            """INSERT INTO weather_snapshots
               (biz_date, slot, location, condition, temp_c, temp_low_c, temp_high_c,
                humidity, wind_kmh, summary, source, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(biz_date, slot, location) DO UPDATE SET
                 condition=excluded.condition,
                 temp_c=excluded.temp_c,
                 temp_low_c=excluded.temp_low_c,
                 temp_high_c=excluded.temp_high_c,
                 humidity=excluded.humidity,
                 wind_kmh=excluded.wind_kmh,
                 summary=excluded.summary,
                 source=excluded.source,
                 fetched_at=excluded.fetched_at""",
            (
                biz_date,
                slot,
                wx["location"],
                wx["condition"],
                wx.get("temp_c"),
                wx.get("temp_low_c"),
                wx.get("temp_high_c"),
                wx.get("humidity"),
                wx.get("wind_kmh"),
                wx["summary"],
                wx.get("source", "open-meteo"),
                fetched_at,
            ),
        )
        conn.commit()
    out = dict(wx)
    out.update({"biz_date": biz_date, "slot": slot, "slot_zh": SLOT_LABELS.get(slot, slot), "fetched_at": fetched_at})
    return out


def refresh_store_weather(
    db_path: Path,
    *,
    location_override: Optional[str] = None,
    slot_override: Optional[str] = None,
    http_get: Optional[Callable[[str], Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> dict[str, Any]:
    """拉取并落盘当前时段天气；未传 location_override 时默认使用已设置的门店位置。"""
    now = now_fn() if now_fn else datetime.now(SHANGHAI)
    day = now.date().isoformat()
    slot = slot_override or current_weather_slot(now)
    profile = load_store_profile(db_path)

    if location_override and str(location_override).strip():
        loc = str(location_override).strip()
        lat, lon = None, None
        save_to_db = (loc == profile.get("location"))
    else:
        loc = str(profile.get("location") or "").strip()
        if not loc:
            raise ValueError("尚未设置门店位置，请先设置门店所在城市")
        lat, lon = profile.get("latitude"), profile.get("longitude")
        save_to_db = True

    wx = fetch_weather_online(loc, latitude=lat, longitude=lon, http_get=http_get)
    # 若门店位置首次解析到了经纬度，顺手回填缓存避免下次重复地理编码
    if save_to_db and profile.get("latitude") is None and wx.get("latitude") is not None:
        try:
            save_store_location(
                db_path,
                loc,
                store_name=profile.get("store_name"),
                latitude=wx["latitude"],
                longitude=wx["longitude"],
                display_name=wx.get("display_name") or loc,
                now_fn=lambda: now,
            )
        except Exception:
            pass
    fetched_at = now.replace(microsecond=0).isoformat()
    if save_to_db:
        saved = _save_snapshot(db_path, wx, biz_date=day, slot=slot, fetched_at=fetched_at)
        saved["configured"] = True
        saved["today_slots"] = list_today_slots(db_path, biz_date=day, location=loc)
        return saved
    wx.update({"biz_date": day, "slot": slot, "slot_zh": SLOT_LABELS.get(slot, slot), "fetched_at": fetched_at})
    return wx


def list_today_slots(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
    location: Optional[str] = None,
) -> list[str]:
    day = biz_date or datetime.now(SHANGHAI).date().isoformat()
    loc = location if location is not None else load_store_profile(db_path).get("location", "")
    if not loc or not Path(db_path).is_file():
        return []
    try:
        with closing(sqlite3.connect(Path(db_path), timeout=3)) as conn:
            has_t = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='weather_snapshots'"
            ).fetchone()
            if not has_t:
                return []
            rows = conn.execute(
                "SELECT slot FROM weather_snapshots WHERE biz_date=? AND location=?",
                (day, loc),
            ).fetchall()
        order = ("morning", "noon", "evening")
        got = {str(r[0]) for r in rows}
        return [s for s in order if s in got]
    except sqlite3.Error:
        return []


def maybe_auto_refresh_weather(
    db_path: Path,
    *,
    http_get: Optional[Callable[[str], Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> Optional[dict[str, Any]]:
    """按「早(05-10点)/中(11-16点)/晚(17-23点)各查一次」策略自动刷新门店天气；已查过或未设位置则跳过。"""
    profile = load_store_profile(db_path)
    loc = str(profile.get("location") or "").strip()
    if not loc:
        return None
    now = now_fn() if now_fn else datetime.now(SHANGHAI)
    slot = auto_weather_slot(now)
    if slot is None:
        return None
    day = now.date().isoformat()
    if slot in list_today_slots(db_path, biz_date=day, location=loc):
        return None
    return refresh_store_weather(db_path, slot_override=slot, http_get=http_get, now_fn=lambda: now)


def get_latest_weather(
    db_path: Path,
    *,
    biz_date: Optional[str] = None,
) -> dict[str, Any]:
    """获取门店位置配置及当日最新天气快照（纯本地读取 <1ms，不发起网络请求）。"""
    profile = load_store_profile(db_path)
    loc = str(profile.get("location") or "").strip()
    day = biz_date or datetime.now(SHANGHAI).date().isoformat()
    base: dict[str, Any] = {
        "configured": bool(loc),
        "store_name": profile.get("store_name") or "松果板栗档口",
        "location": loc,
        "display_name": profile.get("display_name") or loc,
        "latitude": profile.get("latitude"),
        "longitude": profile.get("longitude"),
        "has_weather": False,
        "biz_date": day,
        "slot": "",
        "slot_zh": "",
        "condition": "",
        "temp_c": None,
        "temp_low_c": None,
        "temp_high_c": None,
        "humidity": None,
        "wind_kmh": None,
        "summary": "",
        "fetched_at": "",
        "today_slots": [],
    }
    if not loc or not Path(db_path).is_file():
        return base
    try:
        with closing(sqlite3.connect(Path(db_path), timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            has_t = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='weather_snapshots'"
            ).fetchone()
            if not has_t:
                return base
            row = conn.execute(
                """SELECT * FROM weather_snapshots
                   WHERE biz_date=? AND location=?
                   ORDER BY fetched_at DESC, id DESC LIMIT 1""",
                (day, loc),
            ).fetchone()
            slots = [
                str(r[0])
                for r in conn.execute(
                    "SELECT slot FROM weather_snapshots WHERE biz_date=? AND location=?",
                    (day, loc),
                ).fetchall()
            ]
        order = ("morning", "noon", "evening")
        base["today_slots"] = [s for s in order if s in set(slots)]
        if row is not None:
            slot = str(row["slot"] or "")
            base.update(
                {
                    "has_weather": True,
                    "slot": slot,
                    "slot_zh": SLOT_LABELS.get(slot, slot),
                    "condition": str(row["condition"] or ""),
                    "temp_c": row["temp_c"],
                    "temp_low_c": row["temp_low_c"],
                    "temp_high_c": row["temp_high_c"],
                    "humidity": row["humidity"],
                    "wind_kmh": row["wind_kmh"],
                    "summary": str(row["summary"] or ""),
                    "source": str(row["source"] or ""),
                    "fetched_at": str(row["fetched_at"] or ""),
                }
            )
    except sqlite3.Error:
        pass
    return base


def current_sales_weather_tag(db_path: Path, *, biz_date: Optional[str] = None) -> str:
    """生成写入销售流水的简明天气标签（如 `迁西 · 晴 6℃ (-4~8℃)`），无天气缓存时返回空串。"""
    wx = get_latest_weather(db_path, biz_date=biz_date)
    if not wx.get("has_weather") or not wx.get("summary"):
        return ""
    loc = wx.get("location") or ""
    return f"{loc} · {wx['summary']}" if loc else str(wx["summary"])


def format_voice_weather_answer(wx: dict[str, Any]) -> str:
    """生成适合 O5 口播的简短中文天气答复。"""
    loc = wx.get("display_name") or wx.get("location") or "当地"
    cond = wx.get("condition") or "多云"
    parts = [f"{loc}今天{cond}"]
    if wx.get("temp_c") is not None:
        parts.append(f"当前{round(float(wx['temp_c']))}度")
    if wx.get("temp_low_c") is not None and wx.get("temp_high_c") is not None:
        parts.append(f"全天{round(float(wx['temp_low_c']))}到{round(float(wx['temp_high_c']))}度")
    if wx.get("humidity") is not None:
        parts.append(f"湿度百分之{int(wx['humidity'])}")
    return "，".join(parts) + "。"
