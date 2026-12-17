#!/usr/bin/env python3
"""D0 探针：板子到手前就能在本机跑——逐模型验证 MAP 平台连通性与响应质量。

用法：
  export MAP_API_KEY=***        # 或 source .env
  python3 scripts/probe_api.py [测试图片路径]

输出每个模型的 PASS/FAIL + 延迟 + 响应摘要。全绿=板子到手只需接硬件。
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 自动加载 .env（不依赖 shell export；key 永不进命令行）
_env = Path(__file__).resolve().parent.parent / ".env"
if _env.exists():
    for _line in _env.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

from src.clients import minicpm  # noqa: E402

# 默认测试图：仓库内造一张纯色图即可验证链路（真实质量测试用实测素材）
def _make_test_image(path: str) -> str:
    try:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (640, 480), "white")
        d = ImageDraw.Draw(img)
        d.rectangle([100, 100, 500, 380], fill=(200, 60, 40))
        d.text((150, 220), "STORE AI TEST 123", fill="black")
        img.save(path)
        return path
    except ImportError:
        return ""


def probe(name: str, model: str, fn, *args, **kw):
    t0 = time.time()
    try:
        out = fn(*args, **kw)
        dt = time.time() - t0
        summary = str(out)[:120].replace("\n", " ")
        print(f"  ✅ {name:22s} [{model}] {dt:.1f}s  {summary}")
        return True
    except Exception as e:
        dt = time.time() - t0
        print(f"  ❌ {name:22s} [{model}] {dt:.1f}s  {type(e).__name__}: {str(e)[:150]}")
        return False


def main():
    img = sys.argv[1] if len(sys.argv) > 1 else _make_test_image("/tmp/probe_test.jpg")
    if not img or not Path(img).exists():
        print("无测试图片：pip install pillow 后重跑，或传入图片路径")
        sys.exit(1)

    print(f"探针目标：{minicpm.BASE_URL}（测试图：{img}）\n")
    results = {}
    # 1. 视觉（考勤/盘点/巡检主力，限时免费）
    results["vision"] = probe("视觉理解 V-4.7-1B", minicpm.MODELS["vision"],
                              minicpm.ask_vision, "用一句话描述这张图", [img], max_tokens=200)
    # 2. 视觉升档（精度不够时切，同免费）
    results["vision_pro"] = probe("视觉理解 V-4.7-35B", minicpm.MODELS["vision_pro"],
                                  minicpm.ask_vision, "用一句话描述这张图", [img], max_tokens=200)
    # 3. OCR（单据电子化主力）
    results["ocr"] = probe("OCR 识别", minicpm.MODELS["ocr"], minicpm.ocr, img)
    # 4. Jev 质检（请求体格式 D0 重点核实项）
    results["jev"] = probe("Jev 质检评分", minicpm.MODELS["jev"], minicpm.jev_score, img, "STORE AI TEST 123")
    # 5. 文本+结构化（台账抽取/规划）
    results["text"] = probe("文本 MiniCPM5", minicpm.MODELS["text"],
                            lambda: minicpm.chat(minicpm.MODELS["text"],
                            [{"role": "user", "content": "输出JSON {\"ok\": true}"}], max_tokens=100).content)

    print(f"\n结果：{sum(results.values())}/{len(results)} 通过")
    if results.get("jev") is False:
        print("⚠️ Jev 请求体格式与实现不符——以平台控制台文档为准修正 jev_score()（D0 核实项）")
    if not all(results.values()):
        sys.exit(2)


if __name__ == "__main__":
    main()