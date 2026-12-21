"""仅用假 SDK、假 HTTP 响应和临时文件验证 MAP 客户端分流。"""
from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import wave

# 客户端导入时自动加载仓库 .env。单独运行这些测试也不读取本机文件。
with patch.object(Path, "exists", return_value=False):
    from src.clients import minicpm


CHAT_URL = minicpm.BASE_URL + "/chat/completions"
MESSAGES = [{"role": "user", "content": "测试消息"}]
RESPONSE = b'{"choices":[{"message":{"content":"ok","reasoning":"test"}}]}'


def _audio():
    buf = BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\x10\x00" * 4800)
    return buf.getvalue()


class DeviceClientTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.firmware = self.root / "firmware"
        (self.firmware / "map_demos").mkdir(parents=True)
        self.wav = self.root / "test.wav"

        self.env = {}
        self._patch(patch.object(minicpm, "os", SimpleNamespace(environ=self.env, getenv=self.env.get)))
        self._patch(patch.object(minicpm, "_FIRMWARE", self.firmware))
        self._patch(patch.object(sys, "path", sys.path.copy()))
        self.http = self._patch(patch("urllib.request.urlopen"))
        self.auth = SimpleNamespace(signer=object(), api_key="mock-device")
        self.config = Mock()
        self.config.has_credentials.return_value = True
        self.config.relay_enabled.return_value = False
        self.config.credentials.return_value = self.auth
        self.sdk = SimpleNamespace(
            config=self.config, devsig=Mock(), speech=Mock(),
            vision=SimpleNamespace(chat_url=Mock(return_value=CHAT_URL)),
        )
        self.device_http = Mock()
        self._patch(patch.dict(sys.modules, {
            "map_demos": self.sdk,
            "map_demos.map_http": SimpleNamespace(open_no_redirect=self.device_http),
        }))

    def _patch(self, change):
        self.addCleanup(change.stop)
        return change.start()

    def test_key_takes_precedence_even_on_board(self):
        self.env["MAP_API_KEY"] = "  mock-user  "
        self.http.return_value = BytesIO(RESPONSE)
        reply = minicpm.chat("text", MESSAGES, max_tokens=23, stream=False)
        self.assertEqual(reply.content, "ok")
        req = self.http.call_args.args[0]
        self.assertEqual((req.get_method(), req.full_url), ("POST", CHAT_URL))
        self.assertEqual(req.get_header("Authorization"), "Bearer mock-user")
        self.assertEqual(json.loads(req.data), {
            "model": "text", "messages": MESSAGES, "max_tokens": 23, "stream": False,
        })
        self.config.credentials.assert_not_called()
        self.device_http.assert_not_called()

    def test_missing_sdk_and_no_personal_key_fails_before_network(self):
        with patch.object(minicpm, "_FIRMWARE", self.root / "absent"):
            self.assertIsNone(minicpm._device_client())
            with self.assertRaisesRegex(RuntimeError, "MAP_API_KEY"):
                minicpm.chat("text", MESSAGES)
        self.http.assert_not_called()
        self.device_http.assert_not_called()

    def test_invalid_device_configuration_stops_before_request(self):
        for attribute, value in [
            (self.config.relay_enabled, True),
            (self.config.has_credentials, False),
            (self.sdk.vision.chat_url, "https://example.invalid/other"),
            (self.config.credentials, SimpleNamespace(signer=None)),
        ]:
            with self.subTest(setting=attribute), patch.object(attribute, "return_value", value):
                with self.assertRaises(RuntimeError):
                    minicpm.chat("text", MESSAGES)
        self.sdk.devsig.build.assert_not_called()
        self.device_http.assert_not_called()
        self.http.assert_not_called()

    def test_device_chat_uses_sdk_request_and_jev_options(self):
        self.env["MAP_API_KEY"] = "   "
        signed = SimpleNamespace(url=CHAT_URL + "?mock=1", body=b"SDK body",
                                 headers={"X-Test": "from-sdk"})
        self.sdk.devsig.build.return_value = signed
        self.device_http.return_value = BytesIO(RESPONSE)
        options = {"mode": "score", "category": "text"}
        reply = minicpm.chat("jev", MESSAGES, max_tokens=None, stream=False,
                             minicpm_ocr_jev=options)
        self.sdk.devsig.build.assert_called_once_with(
            self.auth.signer, "POST", CHAT_URL, api_key="mock-device",
            payload={"model": "jev", "messages": MESSAGES, "stream": False,
                     "minicpm_ocr_jev": options},
        )
        self.device_http.assert_called_once()
        req = self.device_http.call_args.args[0]
        self.assertEqual((req.get_method(), req.full_url, req.data),
                         ("POST", signed.url, signed.body))
        self.assertEqual(req.get_header("X-test"), "from-sdk")
        self.assertIsNone(req.get_header("Authorization"))
        self.assertEqual((reply.content, reply.reasoning), ("ok", "test"))
        self.http.assert_not_called()

    def test_http_errors_do_not_echo_response_body(self):
        self.env["MAP_API_KEY"] = "mock-user"
        self.http.side_effect = HTTPError(CHAT_URL, 403, "do-not-log", {}, BytesIO(b"do-not-log"))
        with self.assertRaisesRegex(RuntimeError, "^MAP HTTP 403$"):
            minicpm.chat("text", MESSAGES)

    def test_device_tts_uses_sdk(self):
        def synthesize(key, text, out_path, signer):
            streamed = bytearray(_audio())
            streamed[4:8] = streamed[40:44] = b"\xff" * 4
            Path(out_path).write_bytes(streamed)

        self.sdk.speech.synthesize_wav.side_effect = synthesize
        result = minicpm.tts("请复核", str(self.wav))
        self.sdk.speech.synthesize_wav.assert_called_once_with(
            self.auth.api_key, "请复核", str(self.wav), signer=self.auth.signer,
        )
        self.assertEqual(result, str(self.wav))
        self.assertEqual(self.wav.read_bytes(), _audio())
        self.http.assert_not_called()
        self.device_http.assert_not_called()

    def test_device_tts_rejects_bad_header_and_truncated_pcm(self):
        streamed = bytearray(_audio()[:-1])
        streamed[4:8] = streamed[40:44] = b"\xff" * 4
        for bad in (b"not a waveform", streamed):
            with self.subTest(size=len(bad)):
                self.sdk.speech.synthesize_wav.side_effect = lambda *a, **kw: self.wav.write_bytes(bad)
                with self.assertRaises(RuntimeError):
                    minicpm.tts("提示", str(self.wav))

    def test_personal_tts_assembles_stream_and_stops_at_done(self):
        self.env["MAP_API_KEY"] = "mock-user"
        audio = _audio()
        self.http.return_value = BytesIO(
            b'data: {"type":"speech.audio.delta","delta":{"audio":"%s"}}\n'
            b'data: {"type":"speech.audio.delta","audio":"%s"}\n'
            b'data: {"type":"speech.audio.done"}\n'
            b'data: [DONE]\n'
            b'data: {"audio":"QQ=="}\n' % (b64encode(audio[:48]), b64encode(audio[48:]))
        )
        self.assertEqual(minicpm.tts("提示", str(self.wav), timeout=7), str(self.wav))
        self.assertEqual(self.wav.read_bytes(), audio)
        req = self.http.call_args.args[0]
        self.assertEqual(req.full_url, minicpm.BASE_URL + "/audio/speech")
        self.assertEqual(req.get_header("Authorization"), "Bearer mock-user")
        self.assertEqual(req.get_header("Accept"), "text/event-stream")
        self.assertEqual(json.loads(req.data),
                         {"model": "VoxCPM2", "input": "提示", "stream": True})
        self.assertEqual(self.http.call_args.kwargs["timeout"], 7)
        self.sdk.speech.synthesize_wav.assert_not_called()

    def test_personal_tts_empty_stream_does_not_create_audio(self):
        self.env["MAP_API_KEY"] = "mock-user"
        self.http.return_value = BytesIO(b"data: [DONE]\n")
        with self.assertRaises(RuntimeError):
            minicpm.tts("提示", str(self.wav))
        self.assertFalse(self.wav.exists())


if __name__ == "__main__":
    unittest.main()
