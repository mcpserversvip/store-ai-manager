"""双层告警语音（VoxCPM2 店长声纹克隆优先 + 端侧 MeloTTS-ZH 离线兜底）离线回归测试。"""
from __future__ import annotations

import tempfile
import time
import unittest
import wave
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui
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
        return bytes(44100)


def _write_fake_mono_wav(path: Path, sr: int = 48000, frames: int = 12000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames * 2))
    return path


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
                self.assertEqual(wf.getnchannels(), 2)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 48000)
                self.assertGreater(wf.getnframes(), 10000)

    def test_voxcpm2_boss_clone_priority_and_melotts_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "tts_cache"
            # 1. 先准备好端侧 MeloTTS 离线兜底音频
            offline_tts.synthesize_wav_with_melotts(
                offline_tts.ALARM_PHRASES["tamper"], cdir / "alarm_tamper.wav", tts_instance=FakeMeloTTS()
            )
            clk = FakeClock(200.0)
            played: list[str] = []

            def fake_player(p: Path) -> int:
                played.append(p.name)
                return 0

            # 2. 模拟断网：VoxCPM2 抛错 -> 无缝自动回退播放端侧 MeloTTS alarm_tamper.wav
            def failing_vox(text, out_p, ref_p):
                raise OSError("offline")

            sp = offline_tts.OfflineAlarmSpeaker(
                cdir,
                is_voice_active=lambda: False,
                throttle_sec=12.0,
                player=fake_player,
                tts_fn=failing_vox,
                clock=clk,
            )
            self.assertEqual(sp.voice_status()["engine"], "melotts_offline")
            self.assertEqual(sp.speak_alarm("tamper"), "playing")
            for _ in range(40):
                if played:
                    break
                time.sleep(0.02)
            self.assertEqual(played[-1], "alarm_tamper.wav")
            self.assertEqual(sp.history[-1]["tier"], "melotts_offline")

            # 3. 录制店长原声并经 VoxCPM2 克隆 -> 优先播放 vox_alarm_tamper.wav
            clone_refs: list[Path | None] = []

            def ok_vox(text, out_p, ref_p):
                clone_refs.append(ref_p)
                _write_fake_mono_wav(Path(out_p), sr=48000)
                return out_p

            sp._tts_fn = ok_vox
            sp._recorder = lambda p, dur: _write_fake_mono_wav(p, sr=16000)

            cres = sp.record_and_clone_boss_voice(duration_sec=5)
            self.assertTrue(cres["ok"])
            self.assertEqual(cres["engine"], "voxcpm2_cloned")
            self.assertEqual(len(clone_refs), 2)
            self.assertTrue(all(r is not None and r.name == "boss_voice_ref.wav" for r in clone_refs))
            self.assertEqual(sp.voice_status()["engine"], "voxcpm2_cloned")

            # 输出必须是 48kHz 立体声 WAV
            with wave.open(str(cdir / "vox_alarm_tamper.wav"), "rb") as wf:
                self.assertEqual((wf.getnchannels(), wf.getframerate()), (2, 48000))

            clk.advance(20.0)
            self.assertEqual(sp.speak_alarm("tamper"), "playing")
            for _ in range(40):
                if len(played) >= 2:
                    break
                time.sleep(0.02)
            self.assertEqual(played[-1], "vox_alarm_tamper.wav")
            self.assertEqual(sp.history[-1]["tier"], "voxcpm2_cloned")

    def test_speaker_throttle_voice_mutex_and_patrol_ui(self):
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "tts_cache"
            offline_tts.synthesize_wav_with_melotts(
                offline_tts.ALARM_PHRASES["tamper"], cdir / "alarm_tamper.wav", tts_instance=FakeMeloTTS()
            )
            clk = FakeClock(500.0)
            voice_on = True
            sp = offline_tts.OfflineAlarmSpeaker(
                cdir,
                is_voice_active=lambda: voice_on,
                throttle_sec=12.0,
                player=lambda p: 0,
                clock=clk,
            )
            # O5 在线时禁止抢声卡与录音
            self.assertEqual(sp.speak_alarm("tamper", allow_live_vox=False), "skipped_voice_active")
            self.assertFalse(sp.record_and_clone_boss_voice()["ok"])

            # 闭店页顶栏【录店长声】按钮与渲染验证
            db = pineakeeper.ensure_persistent_db(Path(td) / "store.db")
            st = pineakeeper_ui.PineaKeeperState(db, clock=clk)
            st.page = "patrol"
            st.offline_tts_ready = True
            st.boss_voice_cloned = True
            st.alarm_voice_label = "VoxCPM2 店长原声克隆"
            btn_ids = {b.id for b in st.current_buttons()}
            self.assertIn("pat_clone_voice", btn_ids)
            im = pineakeeper_render.ModernRenderer().render(st)
            self.assertEqual(im.size, (640, 480))


if __name__ == "__main__":
    unittest.main()
