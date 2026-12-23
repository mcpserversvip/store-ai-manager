"""M01 对账回归：19 条独立算例逐一映射到 reconcile.decide＋反例＋契约函数。纯离线、不调模型。

算例与 docs/examples/replay_restock.py 同源（同一把尺）；保留未知与差异原因码。
"""
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from src import reconcile
from src.reconcile import Snapshot, decide

# 19 条独立算例：(名称, 快照构造, 期望决策, 期望原因码)
def _cases():
    base = Snapshot()
    low = replace(base, sold=4)  # 账 2、可见 2
    return [
        ("01 看见两箱账有三箱", base, "复核差异", reconcile.RC_DISCREPANCY),
        ("02 移开遮挡恰好三箱", replace(base, visible=3), "无需补货", reconcile.RC_NO_RESTOCK),
        ("03 第二笔销售尚未确认", replace(base, pending=True), "先核单", reconcile.RC_PENDING_RECEIPT),
        ("04 第二笔已确认并重拍", low, "建议补4箱", reconcile.RC_RESTOCK),
        ("05 重复盘点建议仍在途", replace(low, request_open=True), "已有建议待处理", reconcile.RC_REQUEST_OPEN),
        ("06 调入到货并重新盘点", replace(low, received=4, visible=6), "无需补货", reconcile.RC_NO_RESTOCK),
        ("07 确认售罄货位清晰", replace(base, sold=6, visible=0), "建议补6箱", reconcile.RC_RESTOCK),
        ("08 可见数未知", replace(low, visible=None), "重拍或人工盘点", reconcile.RC_UNKNOWN_VISIBLE),
        ("09 模型报告遮挡", replace(low, region_ok=False, visible=None), "重拍或人工盘点", reconcile.RC_STALE),
        ("10 版本未变但照片过期", replace(low, fresh=False), "重拍或人工盘点", reconcile.RC_STALE),
        ("11 触发线改为两箱", replace(low, threshold=2), "无需补货", reconcile.RC_NO_RESTOCK),
        ("12 镜头移位", replace(low, region_ok=False), "重拍或人工盘点", reconcile.RC_STALE),
        ("13 旧照片对应新流水", replace(low, same_revision=False), "重拍或人工盘点", reconcile.RC_STALE),
        ("14 散称未换算", replace(low, unit="斤"), "复核商品或单位", reconcile.RC_BAD_SKU),
        ("15 货签不符", replace(low, sku_ok=False), "复核商品或单位", reconcile.RC_BAD_SKU),
        ("16 货比账多", replace(base, visible=4), "复核差异", reconcile.RC_DISCREPANCY),
        ("17 账面负数", replace(base, sold=7), "复核负结存", reconcile.RC_NEGATIVE),
        ("18 配置目标低于阈值", replace(low, target=2), "复核配置或数量", reconcile.RC_BAD_CONFIG),
        ("19 模型误返布尔值", replace(low, visible=False), "重拍或人工盘点", reconcile.RC_UNKNOWN_VISIBLE),
    ]


class DecideTests(unittest.TestCase):
    def test_19_cases_mapped_one_by_one(self):
        for name, snap, decision, rc in _cases():
            with self.subTest(case=name):
                r = decide(snap)
                self.assertEqual(r["decision"], decision)
                self.assertEqual(r["reason_code"], rc)

    def test_clear_cases_zero_two_three(self):
        # 验收明示：清楚的 0 补 6、2 补 4、3 不补
        self.assertEqual(decide(Snapshot(sold=6, visible=0))["suggest_qty"], 6)   # 0 → 补 6
        self.assertEqual(decide(Snapshot(sold=4, visible=2))["suggest_qty"], 4)   # 2 → 补 4
        r3 = decide(Snapshot(sold=3, visible=3))                                   # 3 → 不补
        self.assertEqual(r3["reason_code"], reconcile.RC_NO_RESTOCK)
        self.assertIsNone(r3["suggest_qty"])

    def test_counterexamples_never_suggest_restock(self):
        # 反例：null/布尔/错货签/过期/移位/遮挡/负数/未确认交付 → 一律不推调货
        bad = [
            replace(Snapshot(sold=4), visible=None),          # null
            replace(Snapshot(sold=4), visible=False),         # 布尔数
            replace(Snapshot(sold=4), sku_ok=False),          # 错货签
            replace(Snapshot(sold=4), fresh=False),           # 过期
            replace(Snapshot(sold=4), region_ok=False),       # 移位/遮挡
            replace(Snapshot(sold=7), visible=-1),            # 负数
            replace(Snapshot(sold=4), pending=True),          # 未确认交付
        ]
        for snap in bad:
            with self.subTest(snap=snap):
                self.assertNotEqual(decide(snap)["reason_code"], reconcile.RC_RESTOCK)

    def test_discrepancy_and_unknown_reason_codes_distinct(self):
        # 保留差异与未知原因码（不混为一谈）
        self.assertEqual(decide(Snapshot())["reason_code"], reconcile.RC_DISCREPANCY)
        self.assertEqual(decide(replace(Snapshot(sold=4), visible=None))["reason_code"],
                         reconcile.RC_UNKNOWN_VISIBLE)


class ContractTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.conn = sqlite3.connect(Path(directory.name) / "stock.db", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

    def test_record_snapshot_roundtrip(self):
        # 快照带机位、时间、商品、单位、区域有效性、physical_version、取证号
        snap = Snapshot(sku="SKU001", unit="箱", visible=2)
        rec = reconcile.record_snapshot(self.conn, snap, physical_version=7,
                                        evidence_no="EV-001", camera="cam-front",
                                        now=datetime(2026, 12, 23, 9, 0, 0))
        self.assertEqual(rec["physical_version"], 7)
        latest = reconcile.latest_snapshot(self.conn, "SKU001")
        self.assertIsNotNone(latest)
        self.assertEqual(latest["visible"], 2)
        self.assertEqual(latest["camera"], "cam-front")
        self.assertEqual(latest["evidence_no"], "EV-001")
        self.assertEqual(latest["physical_version"], 7)

    def test_is_expired_and_future_rejected(self):
        now = datetime(2026, 12, 23, 12, 0, 0)
        fresh_ts = (now - timedelta(minutes=10)).isoformat()
        old_ts = (now - timedelta(minutes=45)).isoformat()
        future_ts = (now + timedelta(minutes=5)).isoformat()
        self.assertEqual(reconcile.is_expired(fresh_ts, now=now, ttl_minutes=30), (False, False))
        self.assertEqual(reconcile.is_expired(old_ts, now=now, ttl_minutes=30), (True, False))
        # 未来时间戳也拒绝
        expired, future = reconcile.is_expired(future_ts, now=now, ttl_minutes=30)
        self.assertTrue(expired)
        self.assertTrue(future)
        # TTL 可配置
        self.assertEqual(reconcile.is_expired(old_ts, now=now, ttl_minutes=60), (False, False))

    def test_expected_visible_on_shelf(self):
        # 复核实有减待发等于架上应见数
        self.assertEqual(reconcile.expected_visible_on_shelf(2, 2), 0)
        self.assertEqual(reconcile.expected_visible_on_shelf(6, 0), 6)
        # 未知待发区拒绝计算（未知不等同零）
        with self.assertRaises(ValueError):
            reconcile.expected_visible_on_shelf(2, None)
        with self.assertRaises(ValueError):
            reconcile.expected_visible_on_shelf(None, 0)


class ConfigTests(unittest.TestCase):
    def test_stall_demo_config(self):
        # 演示配置：SKU001、每箱 80、期初 6、严格小于 3 补至 6、过期 30 分钟
        path = Path(__file__).resolve().parent.parent / "config" / "stall_demo.yaml"
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))["stall_demo"]
        self.assertEqual(cfg["sku_id"], "SKU001")
        self.assertEqual(cfg["price_per_box"], 80)
        self.assertEqual(cfg["opening"], 6)
        self.assertEqual(cfg["reorder_threshold"], 3)
        self.assertEqual(cfg["target_stock"], 6)
        self.assertEqual(cfg["snapshot_ttl_minutes"], 30)

    def test_generic_config_unchanged(self):
        # 反例：通用阈值不修改（inventory.yaml 的 10 / 50 保持）
        path = Path(__file__).resolve().parent.parent / "config" / "inventory.yaml"
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))["inventory"]
        sku1 = next(s for s in cfg["skus"] if s["id"] == "SKU001")
        self.assertEqual(sku1["reorder_threshold"], 10)
        self.assertEqual(sku1["target_stock"], 50)


if __name__ == "__main__":
    unittest.main()