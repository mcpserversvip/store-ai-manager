#!/usr/bin/env python3
"""只读解析任务卡，按需创建本机交接目录。不执行卡片里的命令，不连接板子。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs/执行计划"
RUN = ROOT / "data/执行记录"
ROUTES = {"core": [], "receipt": ["L02"], "stock": ["M02"], "reserve": ["J04"]}
FIELDS = ("读入", "写入", "执行", "验收", "反例", "证据")
PHYSICAL = {"真机", "现场", "终审"}  # 三次终审均含板端抽验
RESULTS = {"doing": "进行中", "blocked": "阻塞", "review": "待复核"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(content):
    return hashlib.sha256(content).hexdigest()


def parse_cards(path=PLAN):
    cards = {}
    for source in sorted(path.glob("[0-9][0-9]-*.md")):
        for raw in re.split(r"(?m)^## ", source.read_text(encoding="utf-8"))[1:]:
            body = raw.split("\n# ", 1)[0].strip()
            header, meta, *rows = body.splitlines()
            key, title = header.split(" ", 1)
            require(re.fullmatch(r"[A-Z][0-9]{2}", key) and title and key not in cards, header)
            day, priority, owner, mode, minutes, deps = meta.removeprefix("> ").split(" | ")
            require(priority in {"P0", "P1", "P2", "可选"} and int(minutes) > 0, key + " 优先级或工时")
            require(mode in PHYSICAL | {"离线", "交付"}, key + " 未知环境")
            require(day == "后续" or re.fullmatch(r"12-(2[2-9]|3[01])", day), key + " 日期")
            fields = {}
            for line in filter(str.strip, rows):
                name, content = line.removeprefix("- ").split("｜", 1)
                require(name not in fields and content.strip(), key + " 字段空或重复")
                fields[name] = content
            require(tuple(fields) == FIELDS, key + " 缺少任务字段")
            files = fields["写入"].split() if fields["写入"] != "-" else []
            require(all(not Path(f).is_absolute() and ".." not in Path(f).parts for f in files), key)
            cards[key] = dict(title=title, day=day, priority=priority, owner=owner, mode=mode,
                              minutes=int(minutes), deps=[] if deps == "-" else deps.split(),
                              files=files, body=body, source=source.name)
    require("G26" in cards, "缺少 G26")
    ancestors = {}

    def walk(k, stack):
        require(k in cards, f"{stack} 引用不存在的 {k}")
        require(k not in stack, f"依赖成环 {stack} → {k}")
        if k not in ancestors:
            direct = set(cards[k]["deps"])
            if k == "G26":
                direct.update(d for ds in ROUTES.values() for d in ds)
            result = direct.copy()
            for d in direct:
                result.update(walk(d, stack + [k]))
                require(cards[d]["day"] <= cards[k]["day"], k + " 早于前置 " + d)
            ancestors[k] = result
        return ancestors[k]

    writers = {}
    for key, card in cards.items():
        walk(key, [])
        for file in card["files"]:
            for other in writers.setdefault(file, []):
                require(other in ancestors[key] or key in ancestors[other],
                        f"无先后顺序的写入冲突 {key} 和 {other} {file}")
            writers[file].append(key)
    return cards


def object_at(path):
    result = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(result, dict), str(path) + " 应是 JSON 对象")
    return result


def filled(obj, names):
    for key in names.split():
        require(isinstance(obj.get(key), str) and obj[key].strip(), key + " 必填")


def proof(directory, name):
    file = directory / name
    require(file.is_file() and not file.is_symlink(), name + " 缺失或链接")
    content = file.read_bytes()
    require(content.decode("utf-8").strip(), name + " 内容为空")
    return digest(content)


def review_token(directory):
    return digest((proof(directory, "report.json") + proof(directory, "evidence.md")).encode())


def dependencies(cards, key, route):
    extra = ROUTES[route] if key == "G26" else []
    return cards[key]["deps"] + extra


def scan(cards, base):
    states = {}

    def visit(key):
        if key in states:
            return states[key]
        folder = base / key
        try:
            if folder.exists():
                report = object_at(folder / "report.json")
                route = report.get("route")
                require(route in ROUTES if key == "G26" else route is None, "路线缺失或错误")
            else:
                route = "core"
            deps = dependencies(cards, key, route)
            parents = {k: visit(k)[1] for k in deps}
            missing = [k for k in deps if not parents[k]]
            if not folder.exists():
                result = ("等待 " + " ".join(missing) if missing else "可领取", "")
            elif missing:
                result = ("上游未通过 " + " ".join(missing), "")
            else:
                filled(report, "owner state")
                require(report.get("id") == key and report["state"] in RESULTS, "卡号或状态错误")
                require(report.get("parents") == parents, "前置证据已改变，需重新复测")
                require(report.get("card") == digest(cards[key]["body"].encode()), "任务卡已变更")
                status = report["state"]
                review = folder / "review.json"
                if status != "review":
                    require(not review.exists(), "修改自检前先归档旧复核")
                    if status == "blocked":
                        filled(report, "limits")
                        if cards[key]["mode"] in PHYSICAL:
                            filled(report, "resources")
                    result = (RESULTS[status], "")
                else:
                    filled(report, "version commands observed negative limits rollback")
                    changed = report.get("changed")
                    require(isinstance(changed, list) and all(f in cards[key]["files"] for f in changed),
                            "changed 超出授权或格式错误")
                    if cards[key]["mode"] in PHYSICAL:
                        filled(report, "device trial_ids resources")
                        require(report.get("released") is True, "还未确认现场资源释放")
                    token = review_token(folder)
                    result = ("待复核", "")
                    if review.exists():
                        v = object_at(review)
                        filled(v, "reviewer independent verdict")
                        require(v["reviewer"].strip().casefold() != report["owner"].strip().casefold(),
                                "执行者不可自签")
                        require(v.get("token") == token, "报告或证据变更，需要重新复核")
                        require(v["verdict"] in {"pass", "rework"}, "复核只能 pass 或 rework")
                        result = (("通过", digest((token + proof(folder, "review.json")).encode()))
                                  if v["verdict"] == "pass" else ("返工", ""))
        except (OSError, ValueError, TypeError) as exc:
            result = ("异常 " + str(exc), "")
        states[key] = result
        return result
    for k in cards:
        visit(k)
    return states


def physical_owner(base, cards):
    for k, card in cards.items():
        path = base / k
        if card["mode"] not in PHYSICAL or not path.exists():
            continue
        try:
            report = object_at(path / "report.json")
            if (report.get("state") in {"review", "blocked"}
                    and isinstance(report.get("resources"), str) and report["resources"].strip()
                    and report.get("released") is True):
                continue
        except (OSError, ValueError):
            pass
        return k
    return None


@contextmanager
def coordinator_lock(base):
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = base / ".claim"
    lock.mkdir()
    try:
        yield
    finally:
        lock.rmdir()


def begin(cards, base, key, owner, route=None):
    require(bool(owner.strip()), "必须填写执行者标识")
    require(route in ROUTES if key == "G26" else route is None, "仅 G26 必须指定 --route")
    with coordinator_lock(base):
        states = scan(cards, base)
        require(states[key][0] == "可领取", key + " 当前 " + states[key][0])
        deps = dependencies(cards, key, route)
        parents = {k: states[k][1] for k in deps}
        require(all(parents.values()), "该路线的专项卡尚未通过")
        card = cards[key]
        fields = dict(id=key, owner=owner, state="doing", route=route,
                      card=digest(card["body"].encode()), parents=parents,
                      version="", changed=[], commands="", observed="", negative="",
                      limits="", rollback="")
        if card["mode"] in PHYSICAL:
            busy = physical_owner(base, cards)
            require(not busy, "板子已被占用 " + str(busy))
            fields.update(device="", trial_ids="", resources="", released=False)
        directory = base / key
        directory.mkdir(mode=0o700)
        (directory / "report.json").write_text(json.dumps(fields, ensure_ascii=False, indent=2)+"\n",
                                                encoding="utf-8")
        return directory


def brief(cards, key, state):
    card = cards[key]
    route = " --route <core|receipt|stock|reserve>" if key == "G26" else ""
    role = "独立验收员，与主审分开签核" if card['mode'] == "终审" else card["owner"]
    return f"""你是本项目的{role}。只处理 {key}，当前状态为{state}。从项目根目录工作。
先读 docs/执行计划/执行约定.md、docs/执行计划/接口与真值.md 和本卡读入资料。
元数据依次为日期、优先级、角色、环境、主动分钟、前置卡。写入限定仓库路径，- 表示仅交证据。
{card['body']}

先核查分配和前置复核。仅在主工作区首次领取时使用下句，尖括号替换为实际值。
python3 scripts/agent_plan.py begin {key} --owner <执行者唯一标识>{route}
若未分配或缺少上游、实机、现场人员或必要授权，报告缺口。
禁止直接改默认应用或真实库、未经授权采集、对外发送、提交推送或替自己签核。
在 data/执行记录/{key}/ 下完成 report.json 和 evidence.md，附可复现命令、结果与限制。
执行 python3 scripts/agent_plan.py check；返回编号、版本、变更、验证、证据位置和风险，交主审。"""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["list", "check", "ready", "show", "begin", "review-template"])
    p.add_argument("id", nargs="?")
    p.add_argument("--owner")
    p.add_argument("--route", choices=ROUTES)
    args = p.parse_args()
    cards = parse_cards()
    states = scan(cards, RUN)
    key = args.id
    if args.action in {"show", "begin", "review-template"}:
        require(key in cards, "请指定有效任务编号")
    else:
        require(key is None, "此命令不接受任务编号")
    if args.action == "begin":
        require(args.owner is not None, "请传入 --owner")
        print(begin(cards, RUN, key, args.owner, args.route))
    elif args.action == "show":
        print(brief(cards, key, states[key][0]))
    elif args.action == "review-template":
        require(states[key][0] == "待复核", states[key][0])
        d = RUN / key
        token = review_token(d)
        print(json.dumps(dict(token=token, reviewer="", independent="", verdict=""), indent=2))
    elif args.action == "check":
        for k, (status, _) in states.items():
            if status.startswith(("异常", "上游未通过")):
                print(k, status)
        bad = sum(s.startswith(("异常", "上游未通过")) for s, _ in states.values())
        print(f"任务 {len(cards)}，独立复核通过 {sum(bool(v) for _, v in states.values())}，"
              f"记录异常 {bad}。本命令不验证业务能力或现场真实性。")
        return int(bool(bad))
    else:
        busy = physical_owner(RUN, cards)
        for k, c in cards.items():
            state = states[k][0]
            if c["mode"] in PHYSICAL and busy and state == "可领取":
                state = "等设备 " + busy
            if args.action == "ready" and state != "可领取":
                continue
            print(c["day"], k, c["priority"], c["mode"], c["owner"], str(c["minutes"])+"分",
                  c["title"], "｜", state)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        sys.exit(f"未执行：{exc}")
