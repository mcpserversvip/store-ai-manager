"""单一商品整箱交易。只回放已分类的合成事件，不接实时语音，不写业务数据。"""


def main() -> None:
    print("离线合成算例｜人工指定订单号，分批到货各有收货单号。无实时语音或实际业务写入。")
    # A01、A02 已交付并核准。P03 全单打包、整单交付，T01 可分批到货。
    shelf, sales, price = 2, 320, 80
    reserved = {}  # 已留货，尚在货架
    packed = {}    # 已拣出，尚未交物流
    transit = {}   # 按调货单记录未到数量
    seen = {}      # (动作, 业务单号, 收货批次) → 已处理数量

    def snapshot():
        waiting = sum(packed.values())
        available = shelf - sum(reserved.values())
        return shelf, waiting, sum(transit.values()), available, sales

    def apply(action, ref, qty, batch=""):
        nonlocal shelf, sales
        if action == "询价":
            return "未预留"
        key = (action, ref, batch)
        if key in seen:
            return "重复忽略" if seen[key] == qty else "数量冲突待核"
        if type(qty) is not int or qty <= 0:
            raise ValueError("仅支持正整数箱")
        if action == "预留":
            if qty > shelf - sum(reserved.values()):
                return "可售不足"
            reserved[ref] = qty
        elif action == "打包" and reserved.get(ref) == qty:
            packed[ref] = reserved.pop(ref)
            shelf -= qty
        elif action == "调出":
            transit[ref] = qty
        elif action == "收货" and batch and qty <= transit.get(ref, 0):
            transit[ref] -= qty
            shelf += qty
        elif action == "交付核准" and packed.get(ref) == qty:
            sales += packed.pop(ref) * price
        else:
            raise ValueError(f"请复核 {action} {ref} 的前置状态或数量")
        seen[key] = qty
        return "已处理"

    # 每行核对五个结果，顺序为货架、待发、在途、可售、累计销售额。
    steps = [
        ("现场询价",       ("询价", "Q01", 2),          "未预留",   (2, 0, 0, 2, 320)),
        ("电话确认留货",   ("预留", "P03", 2),          "已处理",   (2, 0, 0, 0, 320)),
        ("网单复述同号",   ("预留", "P03", 2),          "重复忽略", (2, 0, 0, 0, 320)),
        ("现场再要一箱",   ("预留", "P04", 1),          "可售不足", (2, 0, 0, 0, 320)),
        ("拣出打包",       ("打包", "P03", 2),          "已处理",   (0, 2, 0, 0, 320)),
        ("冻库已发四箱",   ("调出", "T01", 4),          "已处理",   (0, 2, 4, 0, 320)),
        ("首批实收",       ("收货", "T01", 2, "R1"),    "已处理",   (2, 2, 2, 2, 320)),
        ("重复扫码首批",   ("收货", "T01", 2, "R1"),    "重复忽略", (2, 2, 2, 2, 320)),
        ("交物流并核销售", ("交付核准", "P03", 2),      "已处理",   (2, 0, 2, 2, 480)),
        ("重复确认交付",   ("交付核准", "P03", 2),      "重复忽略", (2, 0, 2, 2, 480)),
        ("余货到齐",       ("收货", "T01", 2, "R2"),    "已处理",   (4, 0, 0, 4, 480)),
    ]
    for i, (label, event, expected_status, expected) in enumerate(steps, 1):
        status = apply(*event)
        actual = snapshot()
        if (status, actual) != (expected_status, expected):
            raise AssertionError(f"{label} 得到 {status} {actual}，应为 {expected_status} {expected}")
        _, waiting, incoming, available, _ = actual
        print(f"{i:02} {event[1]} {label}（{status}）｜货架 {shelf}、待发 {waiting}、"
              f"在途 {incoming}、可售 {available} 箱、销售 {sales} 元")
    print(f"{len(steps)} 步核对通过。档口实有 {shelf + sum(packed.values())} 箱，"
          f"可售 {shelf - sum(reserved.values())} 箱，累计销售 {sales} 元。")


if __name__ == "__main__":
    main()
