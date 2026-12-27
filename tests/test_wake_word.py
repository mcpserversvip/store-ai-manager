"""端侧 NPU 离线语音唤醒与自定义唤醒词回归测试（路线 C）。"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock
import urllib.error
import urllib.request
from pathlib import Path

from board import pineakeeper, pineakeeper_render, pineakeeper_ui, pineakeeper_web
from src import wake_word


class WakeWordTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = pineakeeper.ensure_persistent_db(self.root / "store.db")

    def tearDown(self):
        self.td.cleanup()

    def test_empty_audio_recovers_without_treating_silence_as_failure(self):
        stop, listen = threading.Event(), threading.Event()
        listen.set()
        rec, app = Mock(), Mock()
        app.need_exit.return_value = True
        rec.record.side_effect = [b"", bytes(3200)]
        frame = wake_word._read_wake_frame(rec, app, stop, listen, Mock())
        self.assertEqual(frame, bytes(3200))
        app.set_exit_flag.assert_called_once_with(False)

    def test_empty_audio_timeout_and_pause(self):
        stop, listen = threading.Event(), threading.Event()
        listen.set()
        rec, app = Mock(), Mock()
        rec.record.return_value = b""
        with self.assertRaises(TimeoutError):
            wake_word._read_wake_frame(rec, app, stop, listen, Mock(), clock=Mock(side_effect=[0, 2]))
        rec.record.side_effect = lambda ms: listen.clear()
        self.assertIsNone(wake_word._read_wake_frame(rec, app, stop, listen, Mock()))
        app.set_exit_flag.assert_not_called()

    def test_chinese_to_pinyin_builtin_and_melotts_lexicon(self):
        # 1. 内置常用字兜底转换（离线开发机零依赖可用）
        self.assertEqual(wake_word.chinese_to_pinyin("你好松果", lexicon_path="/nonexistent"), "ni3 hao3 song1 guo3")
        self.assertEqual(wake_word.chinese_to_pinyin("小栗子", lexicon_path="/nonexistent"), "xiao3 li4 zi1")
        # 直接输入空格带调拼音也可通过并把轻声 5 规范化为 1
        self.assertEqual(wake_word.chinese_to_pinyin("xiao3 li4 zi5", lexicon_path="/nonexistent"), "xiao3 li4 zi1")

        # 2. 模拟板载 melotts-lexicon.txt（含零声母 AA/EE/OO、特殊韵母 i0/ir 与 [jqxy]v -> u）
        lex = self.root / "fake_lexicon.txt"
        lex.write_text(
            "!excl eh k\n"
            "爱 AA ai 4 4\n"
            "儿 EE er 2 2\n"
            "欧 OO ou 1 1\n"
            "知 zh ir 1 1\n"
            "思 s i0 1 1\n"
            "月 y ve 4 4\n"
            "云 y vn 2 2\n"
            "绿 l v 4 4\n",
            encoding="utf-8",
        )
        self.assertEqual(wake_word.chinese_to_pinyin("爱月云", lexicon_path=lex), "ai4 yue4 yun2")
        self.assertEqual(wake_word.chinese_to_pinyin("知思儿欧", lexicon_path=lex), "zhi1 si1 er2 ou1")
        self.assertEqual(wake_word.chinese_to_pinyin("绿月", lexicon_path=lex), "lv4 yue4")

        # 非法长度或未知字符清晰报错
        with self.assertRaises(ValueError):
            wake_word.chinese_to_pinyin("一", lexicon_path=lex)
        with self.assertRaises(ValueError):
            wake_word.chinese_to_pinyin("你好123", lexicon_path=lex)

        # 3. 验证 sherpa-onnx 声母+Unicode标调韵母切分（完全对齐 WenetSpeech tokens.txt）
        self.assertEqual(
            wake_word.pinyin_to_sherpa_tokens("ni3 hao3 song1 guo3"),
            "n ǐ h ǎo s ōng g uǒ",
        )
        self.assertEqual(
            wake_word.pinyin_to_sherpa_tokens("song1 guo3 zhang3 gui4"),
            "s ōng g uǒ zh ǎng g uì",
        )
        self.assertEqual(
            wake_word.pinyin_to_sherpa_tokens("ni3 hao3 xiao3 li4"),
            "n ǐ h ǎo x iǎo l ì",
        )
        self.assertEqual(
            wake_word.pinyin_to_sherpa_tokens("lv4 yue4 er2"),
            "l ǜ y uè ér",
        )
        self.assertAlmostEqual(wake_word._sherpa_threshold_from_gate(0.04), 0.22)
        self.assertAlmostEqual(wake_word._sherpa_threshold_from_gate(0.28), 0.28)
        # 4. 验证普通话三声连读变调自动展开
        self.assertEqual(
            wake_word.expand_tone_sandhi_pinyins("ni3 hao3 song1 guo3"),
            ["ni3 hao3 song1 guo3", "ni2 hao3 song1 guo3"],
        )
        self.assertEqual(
            wake_word.expand_tone_sandhi_pinyins("ni3 hao3 xiao3 li4"),
            ["ni3 hao3 xiao3 li4", "ni2 hao2 xiao3 li4", "ni3 hao2 xiao3 li4"],
        )
        self.assertEqual(
            wake_word.expand_tone_sandhi_pinyins("song1 guo3 zhang3 gui4"),
            ["song1 guo3 zhang3 gui4", "song1 guo2 zhang3 gui4"],
        )
        # 5. 验证无缓冲短读管道循环读满精确字节（防 arecord 6400B > 4096B 误判 EOF）
        import io

        class _ShortPipe:
            def __init__(self, data: bytes, step: int = 1000):
                self._buf = io.BytesIO(data)
                self._step = step

            def read(self, n: int) -> bytes:
                return self._buf.read(min(n, self._step))

        self.assertEqual(len(wake_word._read_exact(_ShortPipe(b"x" * 6400, step=1024), 6400)), 6400)
        self.assertEqual(len(wake_word._read_exact(_ShortPipe(b"x" * 2500, step=1024), 6400)), 2500)

    def test_config_save_load_0600_and_validation(self):
        # 默认配置
        default = wake_word.load_config(self.db_path)
        self.assertTrue(default["enabled"])
        self.assertEqual(default["idle_sleep_sec"], 60)
        self.assertEqual(wake_word.primary_phrase(default), "你好松果")

        # 保存自定义中文唤醒词（自动转拼音 + 0600 权限）
        saved = wake_word.save_config(
            self.db_path,
            {
                "enabled": True,
                "idle_sleep_sec": 90,
                "reply_text": "老板我在！",
                "keywords": [
                    {"phrase": "小栗子"},
                    {"phrase": "松果掌柜", "pinyin": "song1 guo3 zhang3 gui4", "gate": 0.03},
                ],
            },
            lexicon_path="/nonexistent",
        )
        self.assertEqual(saved["keywords"][0]["pinyin"], "xiao3 li4 zi1")
        self.assertEqual(saved["idle_sleep_sec"], 90)
        cfg_file = wake_word.config_path_for_db(self.db_path)
        self.assertEqual(stat.S_IMODE(os.stat(cfg_file).st_mode), 0o600)

        reloaded = wake_word.load_config(self.db_path, lexicon_path="/nonexistent")
        self.assertEqual(reloaded, saved)

        # 重复拼音 / 越界门限 / 超过 6 个唤醒词拦截
        with self.assertRaises(ValueError):
            wake_word.save_config(self.db_path, {"keywords": []})
        with self.assertRaises(ValueError):
            wake_word.save_config(
                self.db_path,
                {"keywords": [{"phrase": "你好松果", "gate": 0.99}]},
                lexicon_path="/nonexistent",
            )
        with self.assertRaises(ValueError):
            wake_word.save_config(
                self.db_path,
                {"keywords": [{"phrase": "你好松果"}, {"phrase": "你好松果"}]},
                lexicon_path="/nonexistent",
            )

    def test_wake_ack_wav_fallback_and_worker_controller(self):
        # 0. 验证存在 O5 参考音色时，优先以 reference_wav 传给 VoxCPM2 克隆同款声线
        fake_ref = self.root / "ref_o5.wav"
        wake_word._write_chime_wav_48k(fake_ref)
        seen_calls: list[dict] = []

        def fake_tts(text, out_path, timeout=15, reference_wav=None):
            seen_calls.append({"text": text, "ref": reference_wav})
            wake_word._write_chime_wav_48k(Path(out_path))
            return out_path

        wav_o5 = wake_word.ensure_wake_ack_wav(
            self.db_path, "在呢，请说。", force=True, reference_wav=fake_ref, tts_fn=fake_tts
        )
        self.assertTrue(wav_o5.is_file())
        self.assertEqual(seen_calls[-1]["text"], "在呢，请说。")
        self.assertEqual(seen_calls[-1]["ref"], str(fake_ref))

        # 1. TTS 失败时自动回退生成 48kHz 立体声清脆双音 WAV，绝不阻断唤醒
        def failing_tts(*args, **kwargs):
            raise RuntimeError("offline")

        wav = wake_word.ensure_wake_ack_wav(
            self.db_path, "在呢，请说。", force=True, reference_wav=None, tts_fn=failing_tts
        )
        self.assertTrue(wav.is_file() and wav.stat().st_size > 4096)

        # 2. 模拟独立轻量子进程：启动置 54 增益 -> ready -> 命中唤醒词回调 on_wake 并退出释麦
        fake_worker = self.root / "fake_wake_worker.py"
        fake_worker.write_text(
            "import json, sys, time\n"
            "print(json.dumps({'event':'ready','count':1}), flush=True)\n"
            "time.sleep(0.12)\n"
            "print(json.dumps({'event':'wake','phrase':'小栗子','score':0.42}), flush=True)\n",
            encoding="utf-8",
        )
        woke: list[tuple[str, float]] = []
        states: list[str] = []
        gains: list[int] = []
        ctrl = wake_word.WakeWordController(
            on_wake=lambda p, s: woke.append((p, s)),
            on_state_change=states.append,
            gain_setter=lambda g: gains.append(g) or True,
            worker_cmd_builder=lambda cfg: [sys.executable, "-u", str(fake_worker)],
        )
        ctrl.start(wake_word.DEFAULT_CONFIG)
        for _ in range(40):
            if woke:
                break
            time.sleep(0.05)
        ctrl.stop()
        self.assertEqual(gains, [54])
        self.assertIn("listening", states)
        self.assertEqual(woke, [("小栗子", 0.42)])
        self.assertFalse(ctrl.is_active())

        # 3. 验证热常驻模式（PAUSE / RESUME 50ms 热切换不杀模型进程）
        hot_worker = self.root / "hot_wake_worker.py"
        hot_worker.write_text(
            "import json, sys\n"
            "print(json.dumps({'event':'ready'}), flush=True)\n"
            "for ln in sys.stdin:\n"
            "    c = ln.strip()\n"
            "    if c == 'PAUSE':\n"
            "        print(json.dumps({'event':'paused'}), flush=True)\n"
            "    elif c == 'RESUME':\n"
            "        print(json.dumps({'event':'resumed'}), flush=True)\n"
            "        print(json.dumps({'event':'wake','keep_alive':True,'phrase':'你好小栗','score':1.0}), flush=True)\n"
            "    elif c == 'QUIT':\n"
            "        break\n",
            encoding="utf-8",
        )
        woke2: list[tuple[str, float]] = []
        ctrl2 = wake_word.WakeWordController(
            on_wake=lambda p, s: woke2.append((p, s)),
            gain_setter=lambda g: True,
            worker_cmd_builder=lambda cfg: [sys.executable, "-u", str(hot_worker)],
        )
        try:
            ctrl2.start(wake_word.DEFAULT_CONFIG)
            for _ in range(30):
                if ctrl2.state == "listening":
                    break
                time.sleep(0.05)
            self.assertEqual(ctrl2.state, "listening")
            pid1 = ctrl2._proc.pid
            self.assertEqual(ctrl2.pause(), "paused")
            self.assertFalse(ctrl2.is_active())
            # 热恢复：同一个 PID 瞬间恢复并触发唤醒！
            self.assertEqual(ctrl2.start(wake_word.DEFAULT_CONFIG), "loading")
            self.assertEqual(ctrl2._proc.pid, pid1)
            for _ in range(30):
                if woke2:
                    break
                time.sleep(0.05)
            self.assertEqual(woke2, [("你好小栗", 1.0)])
            self.assertEqual(ctrl2.state, "paused")
        finally:
            ctrl2.stop()

    def test_standby_ui_render_and_web_custom_wake_api(self):
        # 1. 验证主页「待唤醒」顶栏胶囊渲染无异常
        st = pineakeeper_ui.PineaKeeperState(self.db_path)
        st.voice_state = "standby"
        st.wake_primary_phrase = "小栗子"
        im = pineakeeper_render.ModernRenderer().render(st)
        self.assertEqual(im.size, (640, 480))

        # 2. 验证网页端 /api/wake 与 /api/wake/pinyin 鉴权与热更新回调
        auth = pineakeeper_web.WebAuthManager()
        changed: list[str] = []
        srv = pineakeeper_web.make_web_console_server(
            self.db_path,
            auth=auth,
            port=0,
            on_data_change=changed.append,
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 未登录访问 /api/wake 必须 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/wake", timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # 模拟扫码登录换 Cookie
            sid = auth.login_with_token(auth.qr_token)
            self.assertIsNotNone(sid)
            hdrs = {"Cookie": f"{pineakeeper_web.WebAuthManager.COOKIE_NAME}={sid}", "Content-Type": "application/json"}

            # 预览汉字转拼音
            req_py = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/wake/pinyin",
                data=json.dumps({"phrase": "小栗子"}, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_py, timeout=3) as r:
                py_res = json.loads(r.read().decode("utf-8"))
            self.assertTrue(py_res["ok"])
            self.assertEqual(py_res["pinyin"], "xiao3 li4 zi1")

            # 保存自定义唤醒词并触发热生效回调
            req_save = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/wake",
                data=json.dumps(
                    {
                        "enabled": True,
                        "idle_sleep_sec": 45,
                        "reply_text": "在呢！",
                        "keywords": [{"phrase": "小栗子", "pinyin": "xiao3 li4 zi1", "gate": 0.06}],
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_save, timeout=3) as r:
                sv = json.loads(r.read().decode("utf-8"))
            self.assertTrue(sv["ok"])
            self.assertEqual(sv["wake"]["keywords"][0]["phrase"], "小栗子")
            self.assertIn("wake_config_updated", changed)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_adaptive_voice_gate_and_rotating_log(self):
        # 1. 安静房间底噪 ~0.017：旧逻辑会永久锁死在 0.002，新自适应门限在 0.5s 标定后安静期全跳过、开口即触发
        gate = wake_word.AdaptiveVoiceGate()
        for _ in range(12):
            v, _ = gate.update(0.017)
        self.assertFalse(v)
        self.assertGreater(gate.floor, 0.014)
        self.assertGreater(gate.threshold, 0.025)

        # 正常人声开口（0.065 RMS）立即放行
        voiced, _ = gate.update(0.065)
        self.assertTrue(voiced)

        # 环境底噪抬升到 0.032（市场嘈杂背景）也能逐步自适应，绝不锁死
        for _ in range(80):
            v_bg, _ = gate.update(0.032)
        self.assertFalse(v_bg)
        self.assertTrue(gate.update(0.095)[0])

        # 2. 日志轮转严格封顶，不撑爆内存盘 /tmp
        log_f = self.root / "wake_rot.log"
        for i in range(40):
            wake_word._append_rotating_log(log_f, f"line-{i} " + ("x" * 120), max_bytes=1024, keep_bytes=384)
        self.assertLessEqual(log_f.stat().st_size, 1400)
        self.assertIn("line-39", log_f.read_text(encoding="utf-8"))

        # 3. O5 同款音色打卡主动播报短音频缓存与同步播放
        fake_ref = self.root / "o5_ref_clip.wav"
        wake_word._write_chime_wav_48k(fake_ref)
        calls: list[tuple[str, str]] = []

        def fake_tts(text, out_path, timeout=15, reference_wav=None):
            calls.append((text, str(reference_wav)))
            wake_word._write_chime_wav_48k(Path(out_path))
            return Path(out_path)

        clip1 = wake_word.ensure_o5_voice_clip(
            self.db_path,
            "att_ask_in_S001",
            "已检测到员工一，请问是否确认签到？",
            reference_wav=fake_ref,
            tts_fn=fake_tts,
        )
        self.assertTrue(clip1.is_file())
        self.assertEqual(len(calls), 1)
        # 命中缓存不重复请求 VoxCPM2
        clip2 = wake_word.ensure_o5_voice_clip(
            self.db_path,
            "att_ask_in_S001",
            "已检测到员工一，请问是否确认签到？",
            reference_wav=fake_ref,
            tts_fn=fake_tts,
        )
        self.assertEqual(clip1, clip2)
        self.assertEqual(len(calls), 1)
        played_cmds: list[list[str]] = []

        class _OkRes:
            returncode = 0

        ok_play = wake_word.play_o5_voice_clip_sync(
            self.db_path,
            "att_ask_in_S001",
            "已检测到员工一，请问是否确认签到？",
            runner=lambda cmd, **kw: (played_cmds.append(list(cmd)) or _OkRes()),
        )
        self.assertTrue(ok_play)
        self.assertEqual(len(played_cmds), 1)


if __name__ == "__main__":
    unittest.main()
