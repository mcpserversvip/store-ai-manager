"""飞书 webhook 推送与可选高清图上传（D13：单向推送，五类卡片颜色区分，单群）。

- 自定义机器人 webhook 推交互卡片（FEISHU_WEBHOOK / 可选 FEISHU_SECRET v2 HMAC-SHA256 签名）；
- 告警高清抓拍嵌入卡片：当配置飞书自建应用凭证（FEISHU_APP_ID + FEISHU_APP_SECRET，开通 im:resource/im:image）时，
  先换取 tenant_access_token 并调用 /open-apis/im/v1/images 上传 JPEG 拿到 img_key，
  再把 {"tag":"img","img_key":...} 直接嵌进自定义机器人红色告警卡片中发出。
"""
from __future__ import annotations  # py3.9 兼容

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request
import uuid
from pathlib import Path

_COLOR = {
    "attendance": "blue",
    "daily_report": "indigo",
    "alert": "red",
    "restock": "orange",
    "review": "yellow",
}

_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
_IMAGE_UPLOAD_URL = "https://open.feishu.cn/open-apis/im/v1/images"
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


def make_sign(timestamp: str, secret: str) -> str:
    """飞书自定义机器人 v2 签名校验算法：HMAC-SHA256(key=f"{timestamp}\\n{secret}", msg=b"") -> Base64。"""
    key = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(key, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def get_tenant_access_token(
    app_id: str | None = None,
    app_secret: str | None = None,
    *,
    timeout: int = 12,
    use_cache: bool = True,
) -> str:
    """用飞书自建应用 App ID + App Secret 换取 tenant_access_token（内存缓存并提前 120s 刷新）。"""
    aid = (app_id if app_id is not None else os.environ.get("FEISHU_APP_ID", "")).strip()
    asec = (app_secret if app_secret is not None else os.environ.get("FEISHU_APP_SECRET", "")).strip()
    if not aid or not asec:
        raise RuntimeError("未配置飞书自建应用 App ID / App Secret，无法上传告警图片")

    cache_key = (aid, asec)
    now = time.monotonic()
    if use_cache:
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(cache_key)
            if cached and cached[1] > now:
                return cached[0]

    req = urllib.request.Request(
        _TOKEN_URL,
        data=json.dumps({"app_id": aid, "app_secret": asec}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not isinstance(body, dict) or body.get("code", -1) != 0:
        raise RuntimeError(f"获取飞书 tenant_access_token 失败：{body}")
    token = str(body.get("tenant_access_token") or "").strip()
    if not token:
        raise RuntimeError(f"飞书未返回 tenant_access_token：{body}")
    expire = int(body.get("expire") or 7200)
    if use_cache:
        with _TOKEN_LOCK:
            _TOKEN_CACHE[cache_key] = (token, now + max(60, expire - 120))
    return token


def upload_image(
    image_path: str | Path,
    *,
    app_id: str | None = None,
    app_secret: str | None = None,
    timeout: int = 20,
) -> str:
    """上传本地高清 JPEG/PNG 至飞书 /open-apis/im/v1/images，返回可用于卡片的 image_key。"""
    p = Path(image_path)
    if not p.is_file():
        raise FileNotFoundError(f"待上传图片不存在：{p}")
    raw = p.read_bytes()
    if not (16 <= len(raw) <= 10 * 1024 * 1024):
        raise ValueError(f"图片大小不符合飞书限制（16B ~ 10MB）：{len(raw)}B")

    token = get_tenant_access_token(app_id, app_secret, timeout=min(timeout, 12))
    boundary = f"----PineaKeeperFeishu{uuid.uuid4().hex}"
    ext = p.suffix.lower()
    ctype = "image/png" if ext == ".png" else "image/jpeg"
    fname = p.name if p.name.isascii() else f"alert{ext or '.jpg'}"

    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image_type"\r\n\r\n'
        f"message\r\n".encode("utf-8"),
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{fname}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"),
        raw,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body_bytes = b"".join(parts)

    req = urllib.request.Request(
        _IMAGE_UPLOAD_URL,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if not isinstance(res, dict) or res.get("code", -1) != 0:
        raise RuntimeError(f"飞书图片上传失败：{res}")
    img_key = str((res.get("data") or {}).get("image_key") or "").strip()
    if not img_key:
        raise RuntimeError(f"飞书未返回 image_key：{res}")
    return img_key


def send_card(
    kind: str,
    title: str,
    fields: dict,
    announce_text: str | None = None,
    *,
    webhook_url: str | None = None,
    secret: str | None = None,
    image_key: str | None = None,
    image_alt: str = "松果 CAM 高清现场抓拍",
) -> dict:
    """推一张交互卡片。fields: {标签: 值}；传 image_key 时直接嵌入高清图片组件。"""
    url = (webhook_url if webhook_url is not None else os.environ.get("FEISHU_WEBHOOK", "")).strip()
    if not url:
        raise RuntimeError("FEISHU_WEBHOOK 未设置：飞书群→设置→群机器人→添加自定义机器人，把 webhook 填进网页设置或 .env")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise RuntimeError("FEISHU_WEBHOOK 必须为 http:// 或 https:// 地址")

    template = _COLOR.get(kind, "grey")
    lines = [f"**{k}**：{v}" for k, v in fields.items()]
    if announce_text:
        lines.append(f"🔊 播报：{announce_text}")
    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if image_key and str(image_key).strip():
        elements.append(
            {
                "tag": "img",
                "img_key": str(image_key).strip(),
                "alt": {"tag": "plain_text", "content": str(image_alt or "高清现场抓拍")},
                "mode": "fit_horizontal",
            }
        )
    payload: dict = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": elements,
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