"""调度工具的独立测试。只在临时目录放模拟签核，绝不占用主台账。"""
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import agent_plan as plan


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cards = plan.parse_cards()

    def status(self, key):
        return plan.scan(self.cards, self.base)[key][0]

    def start(self, key, route=None):
        return plan.begin(self.cards, self.base, key, "mock-author", route)

    def prepare(self, key, route=None):
        d = self.start(key, route)
        report = plan.object_at(d / "report.json")
        for field in "version commands observed negative limits rollback".split():
            report[field] = "fixture"
        if "released" in report:
            report.update(resources="mock", device="mock", trial_ids="fixture", released=True)
        report["state"] = "review"
        save(d / "report.json", report)
        (d / "evidence.md").write_text("fixture", encoding="utf-8")
        return d

    def sign(self, d, reviewer="mock-review", verdict="pass"):
        save(d / "review.json", dict(token=plan.review_token(d), reviewer=reviewer,
                                    independent="fixture", verdict=verdict))

    def accept(self, key, route=None):
        self.sign(self.prepare(key, route))
        self.assertEqual(self.status(key), "通过")

    def test_roots_and_briefs(self):
        self.assertEqual(len(self.cards), 47)
        s = plan.scan(self.cards, self.base)
        self.assertEqual({k for k, (v, _) in s.items() if v == "可领取"},
                         {"B01", "B02", "K01", "N01", "C01", "T01"})
        for k in self.cards:
            brief = plan.brief(self.cards, k, s[k][0])
            self.assertIn("begin " + k + " --owner", brief)
            self.assertIn("反例｜", brief)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_graph_rejects_unknown_cycle_and_colliding_writers(self):
        for f in plan.PLAN.glob("[0-9][0-9]-*.md"):
            shutil.copyfile(f, self.base / f.name)
        f = next(self.base.glob("01-*.md"))
        original = f.read_text(encoding="utf-8")
        for a, b, expected in [("20 | -", "20 | Z99", "不存在"),
                               ("20 | -", "20 | B01", "成环"),
                               ("scripts/build_candidate.py", "scripts/check_capture.py", "写入冲突")]:
            f.write_text(original.replace(a, b), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, expected):
                plan.parse_cards(self.base)

    def test_code_inputs_exist_or_are_delivered_upstream(self):
        def available(key):
            files = set()
            for dep in self.cards[key]["deps"]:
                files.update(self.cards[dep]["files"])
                files.update(available(dep))
            return files

        for key, card in self.cards.items():
            inputs = card["body"].splitlines()[2]
            for path in re.findall(r"[a-z]+/[.a-zA-Z0-9_/-]+\.(?:py|yaml|json|jpg)", inputs):
                self.assertTrue((plan.ROOT / path).is_file() or path in available(key),
                                key + " 缺输入 " + path)

    def test_early_duplicate_and_claim_lock(self):
        with self.assertRaisesRegex(ValueError, "等待"):
            self.start("N02")
        self.start("N01")
        with self.assertRaisesRegex(ValueError, "进行中"):
            self.start("N01")
        with plan.coordinator_lock(self.base):
            with self.assertRaises(FileExistsError):
                self.start("B02")

    def test_self_approval_and_rework(self):
        d = self.prepare("N01")
        self.assertEqual(self.status("N01"), "待复核")
        self.sign(d, " MOCK-Author ")
        self.assertIn("不可自签", self.status("N01"))
        self.sign(d, verdict="rework")
        self.assertEqual(self.status("N01"), "返工")
        self.assertEqual(self.status("N02"), "等待 N01")

    def test_missing_evidence_and_unauthorized_path(self):
        d = self.prepare("K01")
        proof = d / "evidence.md"
        proof.unlink()
        self.assertIn("缺失", self.status("K01"))
        proof.write_text("   \n", encoding="utf-8")
        self.assertIn("内容为空", self.status("K01"))
        p = d / "report.json"
        save(p, dict(plan.object_at(p), changed=["board/main.py"]))
        self.assertIn("超出授权", self.status("K01"))

    def test_stale_evidence_invalidates_child_even_after_resign(self):
        self.accept("N01")
        self.accept("N02")
        d = self.base / "N01"
        (d / "evidence.md").write_text("changed", encoding="utf-8")
        self.assertIn("需要重新复核", self.status("N01"))
        self.assertIn("上游未通过", self.status("N02"))
        self.sign(d)
        self.assertIn("前置证据已改变", self.status("N02"))

    def test_exclusive_device_and_release_on_block(self):
        self.accept("B01")
        self.accept("C01")
        p = self.start("H01") / "report.json"
        for state in ["doing", "blocked", "review"]:
            save(p, dict(plan.object_at(p), state=state, resources="mock", limits="mock"))
            with self.assertRaisesRegex(ValueError, "板子已被占用"):
                self.start("C02")
        save(p, dict(plan.object_at(p), state="blocked", released=True))
        self.assertEqual(self.status("H01"), "阻塞")
        self.start("C02")

    def test_gates_and_tiers(self):
        for k in ("B01", "B02", "N01", "N02", "K01", "B03", "K02", "N03", "N04"):
            self.accept(k)
        d = self.prepare("G24")
        self.assertIn("released", plan.object_at(d / "report.json"))
        self.sign(d)
        with self.assertRaisesRegex(ValueError, "指定"):
            self.start("G26")
        for tier in ("receipt", "stock", "reserve"):
            with self.assertRaisesRegex(ValueError, "专项卡"):
                self.start("G26", tier)
        self.accept("G26", "core")
        self.assertEqual(self.status("F05"), "可领取")

    def test_complete_graph_in_sandbox(self):
        for k in self.cards:
            self.accept(k, "reserve" if k == "G26" else None)
        self.assertTrue(all(v for _, v in plan.scan(self.cards, self.base).values()))
        self.assertIn("J04", plan.object_at(self.base / "G26/report.json")["parents"])


if __name__ == "__main__":
    unittest.main()
