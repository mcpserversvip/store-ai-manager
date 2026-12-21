#!/usr/bin/env python3
"""Test synthetic audio -> O5 FC v5 -> localhost demo ledger. No microphone."""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import re
import struct
import sys
import urllib.request
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.probe_o5 import SILENCE_UNIT, WSS_URL, all_units_b64, websockets
from src.clients.minicpm import _api_key
from src.store_tools import ROOT


def demo_answer(port, expected=1):
    # Never let the model choose the URL, body, or the set of permitted actions.
    request = urllib.request.Request(f"http://127.0.0.1:{port}/tools/pending", data=b"{}",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=3) as r:
        data = json.load(r)
    if (data.get("demo") is not True or data.get("ok") is not True
            or data.get("pending_count") != expected
            or data.get("answer") != f"演示账本，今天有{expected}笔账待确认。"):
        raise ValueError("请核对隔离演示账本中的待核行数")
    return data["answer"]


def write_pcm(file, chunks):
    with wave.open(str(file), "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        for raw in chunks:
            samples = [max(-32768, min(32767, round(n*32767))) for n, in struct.iter_unpack("<f", raw)]
            audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))


async def speak(ws, units):
    for unit in units + [SILENCE_UNIT] * 18:
        await ws.send(json.dumps({"type": "input.append", "input": {"audio": unit}}))
        await asyncio.sleep(1)


async def probe(args):
    demo_answer(args.port, args.expected)
    units = all_units_b64(str(args.question))
    draft = json.loads((ROOT / "config/o5_harness.draft.json").read_text())
    tools = [{"type": "function", "function": {k: item[k] for k in ("name", "description", "parameters")}}
             for item in draft["tools"]["custom"]["http"]]
    payload = {
        "protocol_version": "5", "input_mode": "audio", "mode": "full_duplex", "fc_duplex": True,
        "generate_audio": bool(args.out), "config": {"decoding_policy": "constrained_decoding"},
        "system": {"segments": [{"kind": "text", "text": draft["foreground"]["taskPrompt"]}], "tools": tools},
    }
    if args.reference:
        payload["tts_prompt_audio"] = {"source": "base64", "format": "wav",
                                       "data": base64.b64encode(args.reference.read_bytes()).decode()}
    async with websockets.connect(WSS_URL, additional_headers={"Authorization": "Bearer " + _api_key()},
                                  open_timeout=12, max_size=1 << 24) as ws:
        await ws.send(json.dumps({"type": "session.init", "payload": payload}, ensure_ascii=False))
        worker = None
        audio, text, returned, finish = [], "", False, None
        try:
            while True:
                event = json.loads(await asyncio.wait_for(ws.recv(), 10))
                kind = event["type"]
                if kind == "session.created" and worker is None:
                    worker = asyncio.create_task(speak(ws, units))
                elif kind == "response.tool_call.done":
                    call = event.get("call") or {}
                    if (not event.get("tool_call_id") or event.get("error") or returned or
                            call.get("name") != "query_pending_reviews" or call.get("arguments") != {}):
                        raise ValueError("调用不符合只读预期")
                    answer = demo_answer(args.port, args.expected)
                    print("query_pending_reviews →", answer)
                    await ws.send(json.dumps({"type": "input.tool_result", "tool_call_id": event["tool_call_id"],
                                              "content": answer}, ensure_ascii=False))
                    returned = True
                    text = ""
                elif kind == "response.spoken.delta":
                    text += "".join(s["text"] for s in event.get("steps", []) if s.get("kind") == "text")
                    if event.get("audio") and event.get("sample_rate") == 24000:
                        audio.append(base64.b64decode(event["audio"]))
                elif kind == "response.spoken.end" and event.get("reason") == "turn_eos":
                    pattern = r"[一1]笔" if args.expected else r"[零0]笔|没有.{0,10}(?:待|需要)确认"
                    if returned and re.search(pattern, text) and "演示" in text:
                        finish = event["unit_index"]
                elif "error" in kind or kind == "session.closed":
                    raise RuntimeError("模型会话失败")
                if finish is not None and event.get("unit_index", -1) >= finish + 2:
                    break
                if worker and worker.done():
                    break
        finally:
            if worker:
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
        if finish is None or (args.out and not audio):
            raise RuntimeError("未收到匹配演示数据的完整回答")
        if args.out:
            write_pcm(args.out, audio)
        print("O5 返回", text)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("question", type=Path, help="16kHz 单声道 PCM16 合成问题 WAV")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--expected", type=int, choices=(0, 1), default=1, help="演示账本预期待核行数")
    p.add_argument("--reference", type=Path, help="仅使用获授权的 16kHz 单声道 WAV 音色")
    p.add_argument("--out", type=Path, help="保存语音回答，否则仅验证文字")
    args = p.parse_args()
    if bool(args.out) != bool(args.reference) or (args.out and args.out.exists()):
        p.error("--reference 与 --out 必须同时指定且输出路径不可已存在")
    try:
        asyncio.run(asyncio.wait_for(probe(args), 55))
    except Exception as exc:
        p.exit(1, f"未通过 ({type(exc).__name__})，核对演示服务、网络和音频输入。\n")


if __name__ == "__main__":
    main()
