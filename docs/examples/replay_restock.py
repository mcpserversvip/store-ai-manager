"""早市 AI 店长方案的可执行算例。仅合成输入，不调用模型、数据库或通知服务。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional


@dataclass(frozen=True)
class Snapshot:
    """同一班次、同一商品。账面输入只包含已确认流水，观察值为可见整箱数。"""

    opening: int = 6
    received: int = 0
    sold: int = 3
    visible: Optional[int] = 2
    threshold: int = 3
    target: int = 6
    pending: bool = False
    unit: str = "箱"
    region_ok: bool = True
    same_revision: bool = True
    fresh: bool = True
    sku_ok: bool = True
    request_open: bool = False


def decide(s: Snapshot) -> str:
    """返回建议，绝不据此改账。需由上游判断盘点范围、商品、版本和未结事项。"""
    counts = (s.opening, s.received, s.sold, s.threshold, s.target)
    if any(type(n) is not int or n < 0 for n in counts) or not 0 < s.threshold <= s.target:
        return "复核配置或数量"
    if s.unit != "箱" or not s.sku_ok:
        return "复核商品或单位"
    if s.pending:
        return "先核单"
    balance = s.opening + s.received - s.sold
    if balance < 0:
        return "复核负结存"
    if not (s.same_revision and s.fresh and s.region_ok):
        return "重拍或人工盘点"
    if type(s.visible) is not int or s.visible < 0:
        return "重拍或人工盘点"
    if balance != s.visible:
        return "复核差异"
    if balance >= s.threshold:
        return "无需补货"
    if s.request_open:
        return "已有建议待处理"
    return f"建议补{s.target - balance}箱"


def main() -> None:
    print("合成算例 | 只比较决策规则，非模型或真机实测")
    base = Snapshot()
    low = replace(base, sold=4)
    cases = [
        ("看见两箱，账有三箱", base, "复核差异"),
        ("移开遮挡，恰好三箱", replace(base, visible=3), "无需补货"),
        ("第二笔销售尚未确认", replace(base, pending=True), "先核单"),
        ("第二笔已确认并重拍", low, "建议补4箱"),
        ("重复盘点，建议仍在途", replace(low, request_open=True), "已有建议待处理"),
        ("调入到货并重新盘点", replace(low, received=4, visible=6), "无需补货"),
        ("确认售罄，货位清晰", replace(base, sold=6, visible=0), "建议补6箱"),
        ("可见数未知", replace(low, visible=None), "重拍或人工盘点"),
        ("模型报告遮挡", replace(low, region_ok=False, visible=None), "重拍或人工盘点"),
        ("版本未变但照片过期", replace(low, fresh=False), "重拍或人工盘点"),
        ("触发线改为两箱", replace(low, threshold=2), "无需补货"),
        ("镜头移位", replace(low, region_ok=False), "重拍或人工盘点"),
        ("旧照片对应新流水", replace(low, same_revision=False), "重拍或人工盘点"),
        ("散称未换算", replace(low, unit="斤"), "复核商品或单位"),
        ("货签不符", replace(low, sku_ok=False), "复核商品或单位"),
        ("货比账多", replace(base, visible=4), "复核差异"),
        ("账面负数", replace(base, sold=7), "复核负结存"),
        ("配置目标低于阈值", replace(low, target=2), "复核配置或数量"),
        ("模型误返布尔值", replace(low, visible=False), "重拍或人工盘点"),
    ]
    for i, (name, snapshot, expected) in enumerate(cases, 1):
        actual = decide(snapshot)
        if actual != expected:
            raise AssertionError(f"{name} 应为 {expected}，得到 {actual}")
        print(f"{i:02d}  {name} → {actual}")
    print(f"通过 {len(cases)} 条规则检查。可见数与账面同时错误时，本规则无法发现。")


if __name__ == "__main__":
    main()
