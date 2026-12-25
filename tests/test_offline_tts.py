"""端侧离线中文语音告警播报（src/offline_tts.py · MeloTTS-ZH）离线回归测试。"""
from __future__ import annotations

import tempfile
import time
import unittest
import wave
from pathlib import Path

from src import offline_tts


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class FakeMeloTTS:
    def samplerate(self) -> int:
        return 44100

    def infer(self, text: str, output_pcm: bool = False):
        assert output_pcm is True
        # 22050 samples (~0.5s) 16-bit mono PCM
        return bytes(44100)


class OfflineTtsTests(unittest.TestCase):
    def test_sanitize_and_synthesize_wav_atomic(self):
        self.assertEqual(
            offline_tts.sanitize_for_melotts("警告！闭店期间，检测到异常移动！已通知店长。"),
            "警告 闭店期间 检测到异常移动 已通知店长",
        )
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "alarm_tamper.wav"
            out = offline_tts.synthesize_wav_with_melotts(
                "警告！闭店期间检测到异常移动！", wav_p, tts_instance=FakeMeloTTS()
            )
            self.assertEqual(out, wav_p)
            self.assertTrue(wav_p.is_file())
            with wave.open(str(wav_p), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 44100)
                self.assertGreater(wf.getnframes(), 10000)

    def test_speaker_throttle_and_voice_mutex(self):
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "tts_cache"
            offline_tts.synthesize_wav_with_melotts(
                offline_tts.ALARM_PHRASES["tamper"], cdir / "alarm_tamper.wav", tts_instance=FakeMeloTTS()
            )
            clk = FakeClock(200.0)
            voice_on = False
            played: list[str] = []

            def fake_player(p: Path) -> int:
                played.append(p.name)
                return 0

            sp = offline_tts.OfflineAlarmSpeaker(
                cdir,
                is_voice_active=lambda: voice_on,
                throttle_sec=12.0,
                player=fake_player,
                clock=clk,
            )
            self.assertTrue(sp.is_ready("tamper"))
            self.assertFalse(sp.is_ready("intrusion"))

            # 1. O5 语音在线时严禁抢占声卡
            voice_on = True
            self.assertEqual(sp.speak_alarm("tamper"), "skipped_voice_active")

            # 2. 闭店模式 O5 暂停后正常播报
            voice_on = False
            self.assertEqual(sp.speak_alarm("tamper"), "playing")
            for _ in range(30):
                if played:
                    break
                time.sleep(0.02)
            self.assertEqual(played, ["alarm_tamper.wav"])

            # 3. 12 秒节流窗内不重复叠音
            clk.advance(5.0)
            self.assertEqual(sp.speak_alarm("tamper"), "throttled")

            # 4. 超过节流窗后可再次播报
            clk.advance(10.0)
            self.assertEqual(sp.speak_alarm("tamper"), "playing")


if __name__ == "__main__":
    unittest.main()
