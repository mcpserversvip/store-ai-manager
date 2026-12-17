#!/usr/bin/env python3
"""D0 补充探针：①GET /v1/models 模型清单核实 ②VoxCPM2 TTS 实测（POST /v1/audio/speech，SSE 分片）。

社区文档（pineacam-docs 02-模型API）确认：VoxCPM2 走 /v1/audio/speech，
返回 SSE 分片（speech.audio.delta … speech.audio.done），声音描述写文本前括号如 (温柔)你好。
本脚本 best-effort 解析；失败时打印原始分片供修格式（显式失败优于静默降级）。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# 复用 minicpm 的 .env 自动加载
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.clients import minicpm  # noqa: E402

BASE = minicpm.BASE_URL.rstrip("/")


def get_models():
    req = urllib.request.Request(f"{BASE}/models",
                                 headers={"Authorization": f"Bearer {minicpm._api_key()}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode())
    ids = [m.get("id") for m in body.get("data", [])]
    print(f"① /v1/models 共 {len(ids)} 个模型:")
    for i in sorted(ids):
        print(f"   - {i}")
    # 核对我们 MODELS 字典里的 ID 是否都在清单里
    missing = [v for v in minicpm.MODELS.values() if v not in ids]
    print(f"   MODELS 字典核对: {'全部在清单 ✅' if not missing else '缺失 ❌ ' + str(missing)}")
    return ids


def probe_tts(text="(温柔)你好，我是门店AI店长，考勤正常。", out_path="/tmp/probe_tts.wav"):
    """VoxCPM2 TTS：POST /v1/audio/speech，SSE 分片收集音频。"""
    t0 = time.time()
    payload = {
        "model": "VoxCPM2",
        "input": text,          # OpenAI TTS 兼容字段；若 400 试 "text"/"messages"
        "stream": True,
    }
    req = urllib.request.Request(
        f"{BASE}/audio/speech",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {minicpm._api_key()}",
                 "Content-Type": "application/json",
                 "Accept": "text/event-stream"},
        method="POST",
    )
    audio = b""
    events = []
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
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
                events.append(ev.get("type", "?"))
                # SSE 分片：audio delta 通常 base64
                delta = ev.get("delta") or {}
                b64 = delta.get("audio") or ev.get("audio")
                if b64:
                    import base64
                    audio += base64.b64decode(b64)
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")[:400]
        print(f"② TTS HTTP {e.code}: {err}")
        return None

    dt = time.time() - t0
    if audio:
        Path(out_path).write_bytes(audio)
        print(f"② TTS ✅ VoxCPM2 {dt:.1f}s → {out_path} ({len(audio)} bytes)")
        print(f"   事件序列: {events[:8]}{'...' if len(events) > 8 else ''}")
    else:
        print(f"② TTS ⚠️ 连接成功({dt:.1f}s)但未收集到音频；事件类型: {events[:10]}")
        print("   → 分片字段名与假设不符，按上面事件名修 parse（打印原始前3条：）")
    return audio or None


if __name__ == "__main__":
    get_models()
    print()
    probe_tts()