"""飞书 webhook 推送（D13：v1 纯推送，五类卡片颜色区分，单群）。

自定义机器人 webhook 只能推卡片、收不到按钮回调——交互按钮在路线图，
补录校对走「群里回复文字」通道。webhook URL 走环境变量 FEISHU_WEBHOOK。
"""
from __future__ import annotations  # py3.9 兼容

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.request

_COLOR = {
    "attendance": "blue",
    "daily_report": "indigo",
    "alert": "red",
    "restock": "orange",
    "review": "yellow",
}


def make_sign(timestamp: str, secret: str) -> str:
    """飞书自定义机器人 v2 签名校验算法：HMAC-SHA256(key=f"{timestamp}\\n{secret}", msg=b"") -> Base64。"""
    key = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(key, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def send_card(
    kind: str,
    title: str,
    fields: dict,
    announce_text: str | None = None,
    *,
    webhook_url: str | None = None,
    secret: str | None = None,
) -> dict:
    """推一张交互卡片。fields: {标签: 值}。announce_text 非空时附 VoxCPM2 播报文案（供板端合成）。"""
    url = (webhook_url if webhook_url is not None else os.environ.get("FEISHU_WEBHOOK", "")).strip()
    if not url:
        raise RuntimeError("FEISHU_WEBHOOK 未设置：飞书群→设置→群机器人→添加自定义机器人，把 webhook 填进网页设置或 .env")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise RuntimeError("FEISHU_WEBHOOK 必须为 http:// 或 https:// 地址")

    template = _COLOR.get(kind, "grey")
    lines = [f"**{k}**：{v}" for k, v in fields.items()]
    if announce_text:
        lines.append(f"🔊 播报：{announce_text}")
    payload: dict = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            ],
        },
    }
    sec = (secret if secret is not None else os.environ.get("FEISHU_SECRET", "")).strip()
    if sec:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = make_sign(ts, sec)

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    # 飞书返回 code!=0 即失败——显式抛出，不静默。两键并存且冲突同样按失败处理。
    if isinstance(body, dict):
        code, status = body.get("code"), body.get("StatusCode")
        if code is not None and status is not None and code != status:
            raise RuntimeError(f"飞书回执状态码冲突：{body}")
    if body.get("code", body.get("StatusCode", 0)) != 0:
        raise RuntimeError(f"飞书推送失败：{body}")
    return body