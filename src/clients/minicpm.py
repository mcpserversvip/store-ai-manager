"""MAP 平台统一客户端（api.modelbest.cn，OpenAI 兼容 HTTP）——能力单出口。

电脑端使用 urllib，松果 CAM 可复用固件的设备绑定和 MAP SDK。
模型选型与接口要点见《模型接口分析.md》：
- 视觉：MiniCPM-V-4.7-1B / 35B-A3B（限时免费）
- 文本+工具：MiniCPM5-15B-A2.5B
- OCR：MiniCPM-OCR-1.0（限时免费）；质检：MiniCPM-OCR-Jev（限时免费）
- TTS：VoxCPM2（endpoint 待 D0 核实，见 probe_api.py）
"""
from __future__ import annotations  # py3.9 兼容：int | None 注解延迟求值

import base64
import json
import os
import struct
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

BASE_URL = "https://api.modelbest.cn/v1"

MODELS = {
    "vision": "MiniCPM-V-4.7-1B",
    "vision_pro": "MiniCPM-V-4.7-35B-A3B",
    "text": "MiniCPM5-15B-A2.5B",
    "ocr": "MiniCPM-OCR-1.0",
    "jev": "MiniCPM-OCR-Jev",
    "tts": "VoxCPM2",          # POST /v1/audio/speech（2026-12-17 实证 0.6s/48kHz）
    # 未接入（待拍板）：
    # "realtime_o45": "MiniCPM-o-4.5-Realtime"   # WSS /v1/realtime；o5-realtime 绑板后确认
}

_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}

_timeout = 120
_FIRMWARE = Path("/maixapp/modelbest/current/apps/map_vision_cam2")

# 自动加载仓库根 .env（key 永不进命令行/仓库；.gitignore 已挡）
_env_file = Path(__file__).resolve().parent.parent.parent / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())


def _api_key() -> str:
    """key 只从环境变量读，永不进仓库（.gitignore 已挡 .env）。"""
    key = os.environ.get("MAP_API_KEY", "").strip()
    if not key:
        raise RuntimeError("MAP_API_KEY 未设置：cp .env.example .env 并填入 platform.modelbest.cn 创建的 key")
    return key


def _device_client():
    """板上复用原厂 MAP SDK。个人密钥已配置时沿用原有请求方式。"""
    if os.getenv("MAP_API_KEY", "").strip() or not (_FIRMWARE / "map_demos").is_dir():
        return None
    if str(_FIRMWARE) not in sys.path:
        sys.path.insert(0, str(_FIRMWARE))
    from map_demos import config, devsig, speech, vision
    from map_demos.map_http import open_no_redirect

    if (config.relay_enabled() or not config.has_credentials()
            or vision.chat_url() != BASE_URL + "/chat/completions"):
        raise RuntimeError("请检查板端 MAP 绑定及网络模式")
    auth = config.credentials()
    if auth.signer is None:
        raise RuntimeError("缺少板端绑定，请检查设备或显式设置 MAP_API_KEY")
    return SimpleNamespace(auth=auth, sdk=devsig, speech=speech, open=open_no_redirect)


def image_data_url(path) -> str:
    """图片 → base64 data URL（接口分析：图片走 image_url 内联）。"""
    p = Path(path)
    mime = _MIME.get(p.suffix.lower(), "image/jpeg")
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


def chat(model: str, messages: list, max_tokens: int | None = 800, **extra):
    """OpenAI 兼容 POST /chat/completions。返回 SimpleNamespace(content=..., reasoning=...)。
    max_tokens=None 时不发送该字段（Jev 等分类接口禁止设置）。
    extra 顶层字段透传（如 minicpm_ocr_jev 配置对象、stream=False）。"""
    payload = {"model": model, "messages": messages, **extra}
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    url = f"{BASE_URL}/chat/completions"
    device = _device_client()
    if device:
        signed = device.sdk.build(device.auth.signer, "POST", url, payload=payload,
                                  api_key=device.auth.api_key)
        req = urllib.request.Request(signed.url, data=signed.body, headers=signed.headers, method="POST")
        opener = device.open
    else:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Authorization": f"Bearer {_api_key()}",
                                              "Content-Type": "application/json"},
                                     method="POST")
        opener = urllib.request.urlopen
    try:
        with opener(req, timeout=_timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"MAP HTTP {e.code}") from e
    msg = body["choices"][0]["message"]
    return SimpleNamespace(content=msg.get("content"), reasoning=msg.get("reasoning"))


def ask_vision(prompt: str, image_paths: list, model: str = None, max_tokens: int = 800) -> str:
    """图像理解：prompt + 若干图片（花名册参考图与现场帧可同送，D1 单调用比对）。"""
    model = model or MODELS["vision"]
    content = [{"type": "text", "text": prompt}]
    for ip in image_paths:
        content.append({"type": "image_url", "image_url": {"url": image_data_url(ip)}})
    msg = chat(model, [{"role": "user", "content": content}], max_tokens=max_tokens)
    if not msg.content:
        # 接口分析要点：空 content = 预算被思考吃光或截断，显式报错不静默
        raise RuntimeError(f"视觉调用返回空 content，加大 max_tokens 或降图片体积（原始返回：{str(msg)[:200]}）")
    return msg.content


def ocr(image_path, prompt: str = "Text Recognition:", model: str = None) -> str:
    """MiniCPM-OCR 识别。手写本用 Text Recognition:，印刷单据表格用 Table Recognition:。"""
    return ask_vision(prompt, [image_path], model or MODELS["ocr"], max_tokens=2000)


def jev_score(image_path, candidate_text: str, region: str = "text") -> float:
    """Jev 质检（官方格式，2026-12-17 探针实证修正）。

    要点（docs/minicpm_ocr_jev_api_en.md）：
    - 顶层 minicpm_ocr_jev 配置对象：{"mode":"score","category":"text|formula|table"}
    - 禁止设置 temperature/top_p/max_tokens/prompt
    - messages = 原图 image_url + 候选文本 text
    - 响应 content 是 JSON 字符串：results[0].verdict=="scored" 时 prob_yes 即 0~1 分
    解析失败/verdict 异常 → 显式抛错，不静默给 0 分（显式失败优于静默降级）。
    """
    msg = chat(
        MODELS["jev"],
        [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": image_data_url(image_path)}},
            {"type": "text", "text": candidate_text},
        ]}],
        max_tokens=None,
        minicpm_ocr_jev={"mode": "score", "category": region},
        stream=False,
    )
    try:
        j = json.loads(msg.content)
        item = j["results"][0]
        if item.get("verdict") != "scored":
            raise RuntimeError(f"Jev verdict={item.get('verdict')}: {item.get('detail', '')}")
        return float(item["prob_yes"])
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise RuntimeError(f"Jev 响应解析失败: {e}；raw={str(msg)[:200]}") from e


def _finish_wav(path):
    """MAP 流式 PCM 使用未定长度。仅在收到完整文件后补写标准 44 字节头中的占位符。"""
    path = Path(path)
    size = path.stat().st_size
    with path.open("r+b") as f:
        head = f.read(44)
        if size <= 44 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise RuntimeError("语音未返回有效 WAV")
        if (head[12:22] == b"fmt \x10\0\0\0\x01\0" and head[36:40] == b"data"
                and head[4:8] == head[40:44] == b"\xff" * 4):
            align = int.from_bytes(head[32:34], "little")
            if not align or (size - 44) % align:
                raise RuntimeError("语音 PCM 帧截断")
            f.seek(4)
            f.write(struct.pack("<I", size - 8))
            f.seek(40)
            f.write(struct.pack("<I", size - 44))
    return str(path)


def tts(
    text: str,
    out_path: str = "/tmp/tts_out.wav",
    timeout: int = 60,
    *,
    reference_wav: bytes | str | Path | None = None,
) -> str:
    """VoxCPM2 语音生成与音色克隆（POST /v1/audio/speech，实测 1.07s~1.25s 出 48kHz wav）。

    - 声音描述写文本前括号：如 "(严肃威严男声)警告！"
    - 音色克隆：传入 reference_wav（WAV 字节流或本地 .wav 路径，<=5 MiB），自动编码为 ref_audio data URL
    - SSE 分片：speech.audio.delta 携带 base64 音频，至 speech.audio.done/[DONE]
    返回输出文件路径；未收集到音频显式抛错，不静默返回空文件。
    """
    ref_bytes: bytes | None = None
    if reference_wav is not None:
        ref_bytes = Path(reference_wav).read_bytes() if isinstance(reference_wav, (str, Path)) else bytes(reference_wav)
        if not (12 <= len(ref_bytes) <= 5 * 1024 * 1024 and ref_bytes[:4] == b"RIFF" and ref_bytes[8:12] == b"WAVE"):
            raise ValueError("reference_wav 须为有效 WAV 数据（<=5 MiB）")

    device = _device_client()
    if device:
        if ref_bytes is not None:
            device.speech.synthesize_wav(
                device.auth.api_key, text, out_path, reference_wav=ref_bytes, signer=device.auth.signer
            )
        else:
            device.speech.synthesize_wav(device.auth.api_key, text, out_path, signer=device.auth.signer)
        return _finish_wav(out_path)

    payload = {"model": MODELS.get("tts", "VoxCPM2"), "input": text, "stream": True}
    if ref_bytes is not None:
        payload["response_format"] = "wav"
        payload["ref_audio"] = "data:audio/wav;base64," + base64.b64encode(ref_bytes).decode("ascii")
    req = urllib.request.Request(
        f"{BASE_URL}/audio/speech",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {_api_key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    audio = b""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    ev = json.loads(data)
                except json.JSONDecodeError:
                    continue
                delta = ev.get("delta") or {}
                b64 = delta.get("audio") or ev.get("audio")
                if b64:
                    audio += base64.b64decode(b64)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"TTS HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from e
    if not audio:
        raise RuntimeError("TTS 未收集到音频分片——检查 endpoint/分片格式")
    Path(out_path).write_bytes(audio)
    return _finish_wav(out_path)


def extract_json(out: str):
    """保留最外层数组或对象，容忍围栏和普通文字，拒绝截断或拼接的结果。"""
    if not isinstance(out, str):
        raise ValueError("模型未返回 JSON 文本")
    s = out.strip()
    if "```" in s:
        s = s.split("```", 2)[1].strip()
        if s[:4].lower() == "json":
            s = s[4:].strip()
    # 不从坏数组中截取内部的某一行，否则可能把残缺的账页当完整单据。
    start = next((i for i, char in enumerate(s) if char in "[{"), None)
    if start is None:
        raise ValueError("模型输出无 JSON 对象或数组")
    end = max(s.rfind("}"), s.rfind("]"))
    return json.loads(s[start:end + 1])
