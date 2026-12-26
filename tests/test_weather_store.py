"""门店位置配置、早/中/晚三次自动天气查询与销售天气记录单元测试。"""
from __future__ import annotations

import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from board import pineakeeper, pineakeeper_web
from src import chestnut_ops, weather_store

SHANGHAI = timezone(timedelta(hours=8))


def _fake_open_meteo(url: str) -> dict:
    if "geocoding-api.open-meteo.com" in url:
        return {
            "results": [
                {
                    "name": "迁西",
                    "admin1": "河北省",
                    "country_code": "CN",
                    "latitude": 40.1436,
                    "longitude": 118.3008,
                }
            ]
        }
    return {
        "current": {
            "temperature_2m": 18.4,
            "relative_humidity_2m": 46,
            "weather_code": 0,
            "wind_speed_10m": 8.5,
        },
        "daily": {
            "temperature_2m_min": [9.2],
            "temperature_2m_max": [21.6],
            "weather_code": [0],
        },
    }


def _fake_wttr_only(url: str) -> dict:
    if "api.open-meteo.com" in url or "geocoding-api.open-meteo.com" in url:
        raise OSError("open-meteo unreachable")
    return {
        "current_condition": [
            {
                "temp_C": "12",
                "humidity": "68",
                "windspeedKmph": "11",
                "lang_zh": [{"value": "小雨"}],
            }
        ],
        "weather": [{"mintempC": "8", "maxtempC": "15"}],
    }


class WeatherStoreTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = pineakeeper.ensure_persistent_db(Path(self.td.name) / "store.db")

    def tearDown(self):
        self.td.cleanup()

    def test_store_location_private_file_and_morning_noon_evening_schedule(self):
        # 未设置门店位置时：自动刷新跳过，get_latest_weather 标记 configured=False
        self.assertFalse(weather_store.get_latest_weather(self.db_path)["configured"])
        self.assertIsNone(weather_store.maybe_auto_refresh_weather(self.db_path, http_get=_fake_open_meteo))

        # 保存门店位置并校验 0o600 私有权限
        prof = weather_store.save_store_location(self.db_path, "迁西")
        self.assertEqual(prof["location"], "迁西")
        self.assertAlmostEqual(prof["latitude"], 40.1436, places=3)
        pfile = weather_store.profile_path_for_db(self.db_path)
        self.assertEqual(stat.S_IMODE(os.stat(pfile).st_mode), 0o600)

        calls: list[str] = []

        def tracked_get(url: str) -> dict:
            calls.append(url)
            return _fake_open_meteo(url)

        # 凌晨 03:30 静默不自动查
        dt_03 = datetime(2026, 12, 26, 3, 30, tzinfo=SHANGHAI)
        self.assertIsNone(weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_03))
        self.assertEqual(len(calls), 0)

        # 早(07:30) 查一次，同早时段 09:00 不重复查
        dt_m1 = datetime(2026, 12, 26, 7, 30, tzinfo=SHANGHAI)
        dt_m2 = datetime(2026, 12, 26, 9, 0, tzinfo=SHANGHAI)
        wx_m = weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_m1)
        self.assertIsNotNone(wx_m)
        self.assertEqual(wx_m["slot"], "morning")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_m2))
        self.assertEqual(len(calls), 1)

        # 中(12:15) 查一次，15:40 不重复查
        dt_n1 = datetime(2026, 12, 26, 12, 15, tzinfo=SHANGHAI)
        dt_n2 = datetime(2026, 12, 26, 15, 40, tzinfo=SHANGHAI)
        wx_n = weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_n1)
        self.assertEqual(wx_n["slot"], "noon")
        self.assertEqual(len(calls), 2)
        self.assertIsNone(weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_n2))
        self.assertEqual(len(calls), 2)

        # 晚(18:30) 查一次，21:00 不重复查 → 当日共恰好 3 次（早/中/晚）
        dt_e1 = datetime(2026, 12, 26, 18, 30, tzinfo=SHANGHAI)
        dt_e2 = datetime(2026, 12, 26, 21, 0, tzinfo=SHANGHAI)
        wx_e = weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_e1)
        self.assertEqual(wx_e["slot"], "evening")
        self.assertEqual(len(calls), 3)
        self.assertIsNone(weather_store.maybe_auto_refresh_weather(self.db_path, http_get=tracked_get, now_fn=lambda: dt_e2))
        self.assertEqual(len(calls), 3)

        latest = weather_store.get_latest_weather(self.db_path, biz_date="2026-12-26")
        self.assertTrue(latest["configured"])
        self.assertTrue(latest["has_weather"])
        self.assertEqual(latest["today_slots"], ["morning", "noon", "evening"])
        self.assertIn("晴", latest["summary"])
        self.assertIn("18℃", latest["summary"])

    def test_wttr_fallback_and_sales_confirm_records_weather_in_ledger_and_csv(self):
        weather_store.save_store_location(self.db_path, "某小镇", http_get=_fake_wttr_only)
        dt = datetime(2026, 12, 26, 13, 0, tzinfo=SHANGHAI)
        wx = weather_store.refresh_store_weather(self.db_path, http_get=_fake_wttr_only, now_fn=lambda: dt)
        self.assertEqual(wx["source"], "wttr.in")
        self.assertIn("小雨", wx["summary"])
        self.assertIn("12℃", wx["summary"])

        # 确认一笔销售单时自动带入当前门店天气，库房取货不填销售天气
        sale_d = chestnut_ops.create_draft(
            self.db_path,
            kind="sale",
            customer="老王",
            biz_date="2026-12-26",
            lines=[{"variety": "迁西板栗", "grade": "大标", "qty": 2, "unit": "袋", "bag_weight_jin": 50, "amount": 300}],
        )
        res = chestnut_ops.confirm_draft(self.db_path, sale_d["draft_id"], version=sale_d["version"])
        self.assertTrue(res["ok"])
        self.assertIn("某小镇", res["weather_summary"])
        self.assertIn("小雨", res["weather_summary"])

        rows = pineakeeper_web.query_ledger_rows(self.db_path, biz_date="2026-12-26")
        self.assertEqual(len(rows), 1)
        self.assertIn("小雨", rows[0]["weather_summary"])

        csv_txt = pineakeeper_web.build_ledger_csv(rows).decode("utf-8-sig")
        self.assertIn("当时天气", csv_txt)
        self.assertIn("某小镇 · 小雨 12℃", csv_txt)


if __name__ == "__main__":
    unittest.main()
