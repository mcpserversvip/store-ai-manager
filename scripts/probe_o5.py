#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""o5 实时 WSS 权限探针（D0 生死线验证件）

✅ 2026-12-20 实测 PASS：个人 key 直连 o5 成功，模型回「你好，我听到你」
   ——o5 无需等绑板/无需内测表即已开通；/v1/models 列表不显示不代表 WSS 无权限。

🔴 关键协议发现（踩坑实录）：
   Unit 必须按【实时节奏】发送——1 秒 1 个 Unit（16000 采样点 float32）。
   连发（0.15s 间隔灌 4 秒音频）→ 模型只回 kind=listen、永不响应；
   实时节奏 + 末 Unit force_listen=true + 尾部补静音 → 正常收到 text 响应。
   文档原文「用户没说话也要按真实时间发送静音」是硬约束，不是建议。

协议依据：platform.modelbest.cn/console/docs/api/realtime-o5（11-28 版）
链路：wss://api.modelbest.cn/v1/realtime?model=minicpm-o5-realtime&mode=audio
      → session.init（普通双工默认配置即可，use_tts=false 省积分）
      → 实时节奏发 Unit → 收 response.output.delta（kind=text/listen/audio）

判定与退出码（显式失败原则）：
  PASS    exit 0  会话建立且收到模型 text 输出（o5 可用）
  DENIED  exit 2  连接/初始化被拒（权限类错误）
  TIMEOUT exit 3  会话建立但无 text 输出（链路通、模型未回——查节奏/网关/配额）
  ERROR   exit 1  网络/脚本异常

用法：/usr/bin/python3 scripts/probe_o5.py [--wait 20]
注意：o5 定价未公示（o4.5 为入3/出9），每次探针烧少量积分，演示日会话控制在几分钟内。
"""
import argparse
import array
import asyncio
import base64
import json
import os
import struct
import sys
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
try:
    from src.clients.minicpm import _api_key
except Exception as e:
    print(f"ERROR 无法加载 API key（.env？）：{e}")
    sys.exit(1)

try:
    import websockets
except ImportError:
    print("ERROR 需要 websockets 库：pip3 install websockets")
    sys.exit(1)

WSS_URL = "wss://api.modelbest.cn/v1/realtime?model=minicpm-o5-realtime&mode=audio"
AUDIO_PATH = os.path.join(os.path.dirname(__file__), "..", "tests", "audio", "o5_probe_16k.wav")
SILENCE_UNIT = base64.b64encode(struct.pack("<16000f", *([0.0] * 16000))).decode()


def all_units_b64(path: str) -> list:
    """16kHz mono s16le wav → 每秒一个 float32 PCM Unit（无文件头）base64 列表"""
    with wave.open(path) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1, "音频必须 16kHz 单声道"
        frames = w.readframes(w.getnframes())
    samples = array.array("h")
    samples.frombytes(frames[: len(frames) // 2 * 2])
    floats = [s / 32768.0 for s in samples]
    units = []
    for i in range(0, len(floats), 16000):
        seg = floats[i:i + 16000]
        seg = seg + [0.0] * (16000 - len(seg))  # 不足一秒补静音
        units.append(base64.b64encode(struct.pack(f"<{len(seg)}f", *seg)).decode())
    return units


async def probe(wait_seconds: float):
    key = _api_key()
    result, detail = "ERROR", ""
    try:
        async with websockets.connect(
            WSS_URL, additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=15, max_size=None,
        ) as ws:
            print("[1/4] WSS 连接建立 ✅")
            await ws.send(json.dumps({
                "type": "session.init",
                "payload": {
                    "system_prompt": "你是一个语音助手。听到用户说话后，用简短一句话回应。",
                    "use_tts": False,
                },
            }))
            print("[2/4] session.init 已发送（默认配置）")
            loop = asyncio.get_event_loop()
            # 等 session.created
            deadline = loop.time() + 10
            while loop.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=2)
                except asyncio.TimeoutError:
                    continue
                ev = json.loads(raw)
                t = ev.get("type", "")
                if t == "session.created":
                    print("[3/4] session.created ✅ 按实时节奏发音频（1s/Unit）")
                    units = all_units_b64(AUDIO_PATH)
                    for i, u in enumerate(units):
                        inp = {"audio": u}
                        if i == len(units) - 1:
                            inp["force_listen"] = True  # 明示说完，触发响应
                        await ws.send(json.dumps({"type": "input.append", "input": inp}))
                        await asyncio.sleep(1.0)  # 🔴 实时节奏，不可压缩
                    print(f"    {len(units)} Units 发完（末 Unit force_listen）")
                    for _ in range(3):  # 尾部静音，给 turn 决策留时间
                        await ws.send(json.dumps({"type": "input.append", "input": {"audio": SILENCE_UNIT}}))
                        await asyncio.sleep(1.0)
                    # 收响应
                    texts = []
                    deadline = loop.time() + wait_seconds
                    while loop.time() < deadline and not texts:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2)
                        except asyncio.TimeoutError:
                            continue
                        ev = json.loads(raw)
                        if ev.get("type") == "response.output.delta" and ev.get("kind") == "text":
                            texts.append(ev.get("delta") or ev.get("text") or "")
                    if texts:
                        result = "PASS"
                        detail = "模型文字输出：" + "".join(texts)[:200]
                    else:
                        result = "TIMEOUT"
                        detail = "会话建立、音频已发，等待窗口内无 text（查发送节奏/网关/配额/压测时段）"
                    break
                elif "error" in t.lower() or ev.get("error"):
                    result = "DENIED"
                    detail = json.dumps(ev, ensure_ascii=False)[:300]
                    break
            if result == "ERROR":
                result, detail = "DENIED", "session.created 前超时/静默断开（多半权限或握手被拒）"
    except Exception as e:
        msg = str(e)
        code = getattr(e, "status_code", None) or getattr(e, "status", None)
        result = "DENIED" if code in (401, 403, 404) else "ERROR"
        detail = f"{type(e).__name__}: {msg[:300]} (status={code})"

    print(f"\n=== 判定：{result} ===")
    if detail:
        print(f"详情：{detail}")
    print("提示：找官方排查时附 X-Request-Id（握手响应头，形如 req_xxx）；Key/手机号勿外发")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=float, default=20, help="音频发完后等响应秒数")
    args = ap.parse_args()
    verdict = asyncio.run(probe(args.wait))
    sys.exit({"PASS": 0, "DENIED": 2, "TIMEOUT": 3}.get(verdict, 1))