"""N02 交付通道分离回归：识别、通知、播放三路故障独立注入。

只用假 HTTP（send_card/urlopen mock）、假播放器（subprocess mock）、临时库，禁联网。
覆盖卡片验收：识别失败只留 unknown；已确认告警跨重启存在；补发不重拍、不新增告警、
不重发成功通道；off/failed/running/sent/played 含义分开；语音节流不吞事件；
空对象、布尔 false、矛盾状态码和畸形回执不得记成功；running 中断禁止盲重试。
"""
from contextlib import closing
from datetime import datetime
import json
import os
import tempfile
from pathlib import Path
import unittest
import urllib.request
from unittest.mock import patch

from src import db
from src.clients import feishu
from src.modules import patrol

YES = '{"person_in_zone": true, "evidence": "入口有一人"}'
NO = '{"person_in_zone": false, "evidence": "未检测到人员"}'
NIGHT = datetime(2026, 12, 21, 17, 30)
# 模块导入时捕获真实客户端函数：setUp 的 send_card mock 会遮蔽模块属性，
# 客户端层测试需要绕过 mock 直接调用真实实现。
REAL_SEND_CARD = feishu.send_card


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self._start(patch.object(db, "DB_PATH", self.root / "test.db"))
        self._start(patch("urllib.request.urlopen", side_effect=AssertionError("禁止联网")))
        self.vision = self._start(patch.object(patrol.minicpm, "ask_vision"))
        self.card = self._start(patch.object(patrol.feishu, "send_card", return_value={"code": 0}))
        self.tts = self._start(patch.object(patrol.minicpm, "tts", return_value="demo.wav"))
        self.player = self._start(patch.object(patrol.subprocess, "run"))

    def _start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def _run(self, *outputs, now=NIGHT, **kwargs):
        self.vision.side_effect = outputs
        return patrol.check_once(iter(["one.jpg", "two.jpg"]).__next__, now=now, **kwargs)

    def _read(self, sql):
        with closing(db.conn()) as c:
            return c.execute(sql).fetchall()

    def test_identification_failure_leaves_unknown_only(self):
        # 识别失败：只留 unknown，不落告警，交付通道零调用
        row = self._run(TimeoutError("模型超时"), send=True, speak=True)
        self.assertEqual(row["status"], "unknown")
        self.assertIsNone(row["alert_id"])
        self.assertEqual((row["feishu"], row["voice"]), ("off", "off"))
        self.card.assert_not_called()
        self.player.assert_not_called()
        self.tts.assert_not_called()
        self.assertFalse(self._read("SELECT * FROM alerts"))
        self.assertEqual(len(self._read("SELECT * FROM patrol_checks")), 1)

    def test_send_failure_keeps_alert_and_retries_by_id(self):
        # 正式告警已写入后发送失败：告警仍在、feishu=failed；按原号补发成功；
        # 补发不重拍（视觉调用数不变）、不新增告警、成功通道不重发
        self.vision.side_effect = [YES, YES]
        self.card.side_effect = [TimeoutError("网络中断")]
        initial = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=NIGHT, send=True)
        self.assertEqual(initial["status"], "alert")
        self.assertEqual(initial["feishu"], "failed")
        self.assertEqual(initial["voice"], "off")  # 未请求 speak
        alert_id = initial["alert_id"]
        self.assertEqual(len(self._read("SELECT * FROM alerts")), 1)
        vision_calls = self.vision.call_count
        # 按原 alert_id 补发明确失败的通道（deliver 自开新连接，等价重启后重试）
        self.card.side_effect = [{"code": 0}]
        retry = patrol.deliver(alert_id, send=True)
        self.assertEqual(retry["feishu"], "sent")
        self.assertEqual(self.vision.call_count, vision_calls)  # 不重拍
        self.assertEqual(len(self._read("SELECT * FROM alerts")), 1)  # 不新增告警
        # 成功通道不重发：第三次补发不再调用 send_card
        again = patrol.deliver(alert_id, send=True)
        self.assertEqual(again["feishu"], "sent")
        self.assertEqual(self.card.call_count, 2)

    def test_playback_failure_states_and_retry(self):
        # 播放失败状态分开：synthesis_failed → playback_failed → played；played 为终态
        self.vision.side_effect = [YES, YES]
        self.tts.side_effect = OSError("合成失败")
        initial = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=NIGHT, speak=True)
        self.assertEqual(initial["voice"], "synthesis_failed")
        self.assertEqual(initial["feishu"], "off")  # 未请求 send
        alert_id = initial["alert_id"]
        self.tts.side_effect = None
        self.player.side_effect = FileNotFoundError("aplay")
        retry = patrol.deliver(alert_id, speak=True, wav="cached.wav")
        self.assertEqual(retry["voice"], "playback_failed")
        self.player.side_effect = None
        final = patrol.deliver(alert_id, speak=True, wav="cached.wav")
        self.assertEqual(final["voice"], "played")
        self.assertIsNotNone(final["played_at"])
        # played 为终态：不再重播
        self.player.side_effect = FileNotFoundError("aplay")
        again = patrol.deliver(alert_id, speak=True, wav="cached.wav")
        self.assertEqual(again["voice"], "played")
        self.assertEqual(self.player.call_count, 2)  # 仅 playback_failed 与 played 两次尝试

    def test_unclear_receipts_never_recorded_as_success(self):
        # 空对象、布尔 false、矛盾状态码、畸形回执一律不记成功；一致的成功回执才记 sent
        shapes = [({}, "failed"), (False, "failed"), ({"code": 0, "StatusCode": 500}, "failed"),
                  ({"code": "0"}, "failed"), ({"code": False}, "failed"), ("success", "failed"),
                  ([1, 2], "failed"), ({"StatusCode": 500}, "failed"),
                  ({"code": 0}, "sent"), ({"StatusCode": 0}, "sent"),
                  ({"code": 0, "StatusCode": 0}, "sent")]
        for i, (shape, expected) in enumerate(shapes):
            self.card.side_effect = [shape]
            row = self._run(YES, YES, send=True, now=NIGHT.replace(day=10 + i))
            self.assertEqual(row["feishu"], expected, f"回执 {shape!r} 应为 {expected}")
        # 三个 sent 形态各落一条已通知告警
        self.assertEqual(self._read("SELECT COUNT(*) AS n FROM alerts WHERE notified=1")[0]["n"], 3)

    def test_running_state_blocks_blind_retry(self):
        # running 中断（外部是否收到不明）：禁止盲重试，状态保持 running
        self.vision.side_effect = [YES, YES]
        initial = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=NIGHT)
        alert_id = initial["alert_id"]
        self.assertEqual(initial["feishu"], "off")
        # 模拟认领后、回执前进程中断：状态停在 running
        with closing(db.conn()) as c, c:
            c.execute("UPDATE patrol_checks SET feishu='running' WHERE alert_id=?", (alert_id,))
        row = patrol.deliver(alert_id, send=True)
        self.assertEqual(row["feishu"], "running")
        self.card.assert_not_called()  # 回执不明，不盲重试

    def test_default_channels_off_zero_calls(self):
        # 默认不传 --send/--speak：通知与播放调用为 0，告警仍本地留存
        row = self._run(YES, YES)
        self.assertEqual(row["status"], "alert")
        self.assertIsNotNone(row["alert_id"])
        self.assertEqual((row["feishu"], row["voice"]), ("off", "off"))
        self.card.assert_not_called()
        self.player.assert_not_called()
        self.tts.assert_not_called()

    def test_restart_keeps_alert_without_reshoot_or_duplicate(self):
        # 关连接重开原库（deliver 每次自开独立连接）：已确认告警仍在，
        # 补发不重拍、不新增告警、不重发成功通道
        self.vision.side_effect = [YES, YES]
        initial = patrol.check_once(iter(["1.jpg", "2.jpg"]).__next__, now=NIGHT,
                                    send=True, speak=True)
        alert_id = initial["alert_id"]
        self.assertEqual((initial["feishu"], initial["voice"]), ("sent", "played"))
        vision_calls, card_calls = self.vision.call_count, self.card.call_count
        retry = patrol.deliver(alert_id, send=True, speak=True)
        self.assertEqual((retry["feishu"], retry["voice"]), ("sent", "played"))
        self.assertEqual(self.vision.call_count, vision_calls)  # 不重拍
        self.assertEqual(self.card.call_count, card_calls)  # 不重发
        self.assertEqual(self.player.call_count, 1)  # played 终态不重播
        self.assertEqual(len(self._read("SELECT * FROM alerts")), 1)  # 不新增告警
        rows = self._read("SELECT alert_id, feishu, voice, played_at FROM patrol_checks ORDER BY id")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["alert_id"], rows[0]["feishu"], rows[0]["voice"]),
                         (alert_id, "sent", "played"))
        self.assertIsNotNone(rows[0]["played_at"])

    def test_voice_throttle_does_not_swallow_event(self):
        # 10 分钟语音节流：第二个告警的播音被抑制，但事件与飞书通道不受影响——不吞事件
        a = self._run(YES, YES, send=True, speak=True)
        self.assertEqual((a["feishu"], a["voice"]), ("sent", "played"))
        self._run(NO)  # 明确空场，允许新事件
        b = self._run(YES, YES, send=True, speak=True)
        self.assertEqual(b["status"], "alert")
        self.assertNotEqual(a["alert_id"], b["alert_id"])
        self.assertEqual(b["feishu"], "sent")  # 通知通道独立，不受语音节流影响
        self.assertEqual(b["voice"], "throttled")  # 语音被节流
        self.assertEqual(len(self._read("SELECT id FROM alerts ORDER BY id")), 2)  # 两事件都正式留存
        self.assertEqual(self.player.call_count, 1)  # 被节流者不再播音
        checks = self._read("SELECT voice FROM patrol_checks ORDER BY id")
        self.assertEqual([r["voice"] for r in checks], ["played", "off", "throttled"])

    def test_send_card_rejects_conflicting_receipt(self):
        # 客户端层：两键并存且冲突显式抛出；code!=0 抛出；一致回执正常返回
        class Resp:
            def __init__(self, payload):
                self._body = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.dict(os.environ, {"FEISHU_WEBHOOK": "https://example.invalid/hook"}):
            with patch.object(urllib.request, "urlopen",
                              return_value=Resp({"code": 0, "StatusCode": 500})):
                with self.assertRaises(RuntimeError):
                    REAL_SEND_CARD("alert", "复核", {})
            with patch.object(urllib.request, "urlopen", return_value=Resp({"code": 500})):
                with self.assertRaises(RuntimeError):
                    REAL_SEND_CARD("alert", "复核", {})
            with patch.object(urllib.request, "urlopen", return_value=Resp({"code": 0})):
                self.assertEqual(REAL_SEND_CARD("alert", "复核", {})["code"], 0)


if __name__ == "__main__":
    unittest.main()
