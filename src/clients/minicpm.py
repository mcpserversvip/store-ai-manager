"""MAP 平台统一客户端（api.modelbest.cn，OpenAI 兼容）——能力单出口。

模型选型与接口要点见《模型接口分析.md》：
- 视觉：MiniCPM-V-4.7-1B / 35B-A3B（限时免费）
- 文本+工具：MiniCPM5-15B-A2.5B
- OCR：MiniCPM-OCR-1.0（限时免费）；质检：MiniCPM-OCR-Jev（限时免费）
- TTS：VoxCPM2（endpoint 待 D0 核实，见 probe_api.py）
"""
import base64
import json
import os
from pathlib import Path

from openai import OpenAI

BASE_URL = "https://api.modelbest.cn/v1"

MODELS = {
    "vision": "MiniCPM-V-4.7-1B",
    "vision_pro": "MiniCPM-V-4.7-35B-A3B",
    "text": "MiniCPM5-15B-A2.5B",
    "ocr": "MiniCPM-OCR-1.0",
    "jev": "MiniCPM-OCR-Jev",
    # 未接入（待拍板/待核实）：
    # "realtime": "MiniCPM-o-4.5-Realtime"  # R4 选型待定，烧积分
    # "tts": "VoxCPM2"                       # endpoint 以平台控制台文档为准
}

_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}

_client = None


def client() -> OpenAI:
    """单例客户端。key 只从环境变量读，永不进仓库（.gitignore 已挡 .env）。"""
    global _client
    if _client is None:
        key = os.environ.get("MAP_API_KEY", "").strip()
        if not key:
            raise RuntimeError("MAP_API_KEY 未设置：cp .env.example .env 并填入 platform.modelbest.cn 创建的 key")
        _client = OpenAI(base_url=BASE_URL, api_key=key, timeout=120)
    return _client


def image_data_url(path) -> str:
    """图片 → base64 data URL（接口分析：图片走 image_url 内联）。"""
    p = Path(path)
    mime = _MIME.get(p.suffix.lower(), "image/jpeg")
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


def chat(model: str, messages: list, **kw):
    resp = client().chat.completions.create(model=model, messages=messages, **kw)
    return resp.choices[0].message


def ask_vision(prompt: str, image_paths: list, model: str = None, max_tokens: int = 800) -> str:
    """图像理解：prompt + 若干图片（花名册参考图与现场帧可同送，D1 单调用比对）。"""
    model = model or MODELS["vision"]
    content = [{"type": "text", "text": prompt}]
    for ip in image_paths:
        content.append({"type": "image_url", "image_url": {"url": image_data_url(ip)}})
    msg = chat(model, [{"role": "user", "content": content}], max_tokens=max_tokens)
    if not msg.content:
        # 接口分析要点：空 content = 预算被思考吃光或截断，显式报错不静默
        raise RuntimeError(f"视觉调用返回空 content（finish_reason={msg.refusal or 'unknown'}），加大 max_tokens 或降图片体积")
    return msg.content


def ocr(image_path, prompt: str = "Text Recognition:", model: str = None) -> str:
    """MiniCPM-OCR 识别。手写本用 Text Recognition:，印刷单据表格用 Table Recognition:。"""
    return ask_vision(prompt, [image_path], model or MODELS["ocr"], max_tokens=2000)


def jev_score(image_path, candidate_text: str, region: str = "text") -> float:
    """Jev 质检：0~1 质量分。请求体格式以平台文档为准（D0 probe 核实），此处为最佳努力实现。"""
    payload_text = json.dumps(
        {"image": image_data_url(image_path), "candidate_text": candidate_text, "region": region},
        ensure_ascii=False,
    )
    out = ask_vision(f"对以下 OCR 识别结果打质量分（0~1），只输出 JSON {{\"score\": 数字}}。识别内容：{payload_text}",
                     [image_path], model=MODELS["jev"], max_tokens=100)
    try:
        return float(json.loads(out[out.index("{"):out.rindex("}") + 1])["score"])
    except Exception:
        return 0.0  # 解析失败按 0 分处理→触发重识别，显式失败优于静默降级


def extract_json(out: str):
    """从模型输出中抠 JSON（容忍前后废话）。"""
    s, e = out.find("{"), out.rfind("}")
    if s == -1 or e <= s:
        s, e = out.find("["), out.rfind("]")
    if s == -1 or e <= s:
        raise ValueError(f"模型输出无 JSON：{out[:200]}")
    return json.loads(out[s:e + 1])