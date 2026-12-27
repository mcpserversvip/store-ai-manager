#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）端侧 NPU 离线语音唤醒与自定义唤醒词模块（路线 C）。

核心架构（2026-12-26 松果 CAM 真机实测基线）：
1. 离线零 Token 待命：
   - 复用板载 6.9MB NPU 声学模型 `/root/models/am_3332_192_int8.mud`（AX630C NPU 推理 ~50ms、Linux 内存增量 0 MB）；
   - 以独立轻量子进程运行 `maix.nn.Speech(DEVICE_MIC)`，命中唤醒词后子进程立即退出，Linux 内核毫秒级彻底释放
     单子设备麦克风 `card 0, device 0` 与 NPU 驱动句柄，随后无缝交接给 `o5-harness-rs` 零声卡冲突；
2. 零等待体感掩盖 O5 建连延迟：
   - 命中唤醒词后并行执行：① 后台拉起 `o5-harness-rs`（WSS 握手 1.5~2s 期间喇叭空闲）；
     ② 前台零延迟播放本地预合成的短促应答音「在呢，请说！」（优先官方 VoxCPM2 合成缓存，断网兜底 MeloTTS/双音提示音）；
3. 用户自定义唤醒词：
   - 配置私有落盘 `<db_dir>/wake_word.json`（权限 0o600，绝不进仓）；
   - 支持直接输入任意中文词（自动利用板载 6.6MB `melotts-lexicon.txt` 零依赖转带调拼音，并内置常用字兜底表），
     也支持手动微调空格拼音与灵敏度门限，网页端保存即热生效。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Optional

from src import offline_tts

KWS_MODEL_DEFAULT = "/root/models/am_3332_192_int8.mud"
SHERPA_KWS_DIR_DEFAULT = "/root/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
MELOTTS_LEXICON_DEFAULT = "/root/models/melotts/melotts-lexicon.txt"
O5_REF_VOICE_DEFAULT = "/maixapp/modelbest/current/apps/map_omni_cam2/assets/ref_minicpm_signature_fix.wav"
DEFAULT_REPLY_TEXT = "在呢，请说。"
DEFAULT_IDLE_SLEEP_SEC = 60

DEFAULT_KEYWORDS = [
    {"phrase": "你好松果", "pinyin": "ni3 hao3 song1 guo3", "gate": 0.25},
    {"phrase": "松果掌柜", "pinyin": "song1 guo3 zhang3 gui4", "gate": 0.25},
]

DEFAULT_CONFIG = {
    "enabled": True,
    "idle_sleep_sec": DEFAULT_IDLE_SLEEP_SEC,
    "reply_text": DEFAULT_REPLY_TEXT,
    "keywords": DEFAULT_KEYWORDS,
}

# 常用唤醒词与批发档口汉字内置兜底拼音表（开发机离线或无板载词典时依然可用）
_BUILTIN_PINYIN: dict[str, str] = {
    "你": "ni3", "好": "hao3", "松": "song1", "果": "guo3", "掌": "zhang3", "柜": "gui4",
    "小": "xiao3", "大": "da4", "栗": "li4", "子": "zi1", "板": "ban3", "老": "lao3",
    "店": "dian4", "长": "zhang3", "助": "zhu4", "手": "shou3", "管": "guan3", "家": "jia1",
    "早": "zao3", "市": "shi4", "档": "dang4", "口": "kou3", "语": "yu3", "音": "yin1",
    "醒": "xing3", "来": "lai2", "嘿": "hei1", "哈": "ha1", "喽": "lou1", "宝": "bao3",
    "贝": "bei4", "豆": "dou4", "旺": "wang4", "财": "cai2", "福": "fu2", "开": "kai1",
    "心": "xin1", "快": "kuai4", "帮": "bang1", "忙": "mang2", "查": "cha2", "账": "zhang4",
    "记": "ji4", "单": "dan1", "库": "ku4", "存": "cun2", "货": "huo4", "卖": "mai4",
    "买": "mai3", "打": "da3", "卡": "ka3", "值": "zhi2", "守": "shou3", "休": "xiu1",
    "息": "xi1", "退": "tui4", "下": "xia4", "在": "zai4", "呢": "ne1", "请": "qing3",
    "说": "shuo1", "迁": "qian1", "西": "xi1", "云": "yun2", "南": "nan2", "勾": "gou1",
    "七": "qi1", "八": "ba1", "树": "shu4", "冰": "bing1", "阿": "a1", "生": "sheng1",
    "哥": "ge1", "姐": "jie3", "同": "tong2", "学": "xue2", "智": "zhi4", "能": "neng2",
    "伙": "huo3", "伴": "ban4", "精": "jing1", "灵": "ling2", "猫": "mao1", "熊": "xiong2",
    "金": "jin1", "元": "yuan2", "满": "man3", "意": "yi4", "发": "fa1", "达": "da2",
    "顺": "shun4", "利": "li4", "平": "ping2", "安": "an1", "吉": "ji2", "祥": "xiang2",
    "如": "ru2", "爱": "ai4", "天": "tian1", "气": "qi4", "今": "jin1", "明": "ming2",
    "昨": "zuo2", "红": "hong2", "绿": "lv4", "蓝": "lan2", "黄": "huang2", "白": "bai2",
    "黑": "hei1", "紫": "zi3", "橙": "cheng2", "袋": "dai4", "斤": "jin1", "箱": "xiang1",
}

_SYLLABLE_RE = re.compile(r"^[a-z]{1,6}[1-5]$")
_CHINESE_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_LEXICON_CACHE: dict[str, dict[str, str]] = {}
_LEXICON_LOCK = threading.Lock()


def _normalize_melotts_syllable(init_part: str, final_part: str, tone: str) -> Optional[str]:
    """将 melotts-lexicon.txt 单字音素转为 am_3332_192_int8 标准带调拼音。"""
    ini = init_part.strip()
    fin = final_part.strip()
    tn = tone.strip()
    if tn not in ("1", "2", "3", "4", "5"):
        return None
    # am_3332 1250 音节词表以 1..4 声调为主（开启 auto_similar=True 时 1 调兼容轻声）
    if tn == "5":
        tn = "1"
    if ini in ("AA", "EE", "OO"):
        ini = ""
    if fin in ("i0", "ir"):
        fin = "i"
    if ini in ("y", "j", "q", "x") and fin.startswith("v"):
        fin = "u" + fin[1:]
    # 少量特殊拼写归一化（yu/wu/yi）
    syl = f"{ini}{fin}".lower()
    if not re.fullmatch(r"[a-z]{1,6}", syl):
        return None
    return f"{syl}{tn}"


def load_lexicon_map(lexicon_path: str | Path = MELOTTS_LEXICON_DEFAULT) -> dict[str, str]:
    """懒加载板载 melotts-lexicon.txt 中的全部中文单字拼音映射（仅读一次并缓存在内存）。"""
    key = str(lexicon_path)
    with _LEXICON_LOCK:
        if key in _LEXICON_CACHE:
            return _LEXICON_CACHE[key]
        mapping: dict[str, str] = {}
        p = Path(key)
        if p.is_file():
            try:
                with p.open("r", encoding="utf-8", errors="ignore") as fp:
                    for line in fp:
                        # 中文单字行格式：<汉字> <声母> <韵母> <声调> <声调>
                        if len(line) < 6 or not ("\u4e00" <= line[0] <= "\u9fff") or line[1] != " ":
                            continue
                        ch = line[0]
                        if ch in mapping:
                            continue
                        parts = line.split()
                        if len(parts) >= 5:
                            syl = _normalize_melotts_syllable(parts[1], parts[2], parts[3])
                            if syl:
                                mapping[ch] = syl
            except OSError:
                pass
        _LEXICON_CACHE[key] = mapping
        return mapping


def normalize_pinyin_string(raw: str) -> str:
    """校验并规范化空格分隔的带调拼音字符串（2~8 个音节，如 `ni3 hao3 song1 guo3`）。"""
    tokens = [t.strip().lower() for t in re.split(r"[\s,，]+", str(raw or "").strip()) if t.strip()]
    if not 2 <= len(tokens) <= 8:
        raise ValueError("唤醒词须为 2 到 8 个字/音节（如「你好松果」）")
    out: list[str] = []
    for tok in tokens:
        if not _SYLLABLE_RE.match(tok):
            raise ValueError(f"拼音音节格式无效：{tok}（应如 ni3、song1）")
        if tok.endswith("5"):
            tok = tok[:-1] + "1"
        out.append(tok)
    return " ".join(out)


def chinese_to_pinyin(
    phrase: str,
    *,
    lexicon_path: str | Path = MELOTTS_LEXICON_DEFAULT,
) -> str:
    """将中文唤醒词（或已是标准拼音的字符串）转换为 am_3332 KWS 所需的空格带调拼音。"""
    s = re.sub(r"[\s，。！？、,.!?]+", " ", str(phrase or "")).strip()
    if not s:
        raise ValueError("唤醒词不能为空")

    # 若用户直接输入了带调拼音，走拼音校验
    if re.fullmatch(r"[A-Za-z1-5\s]+", s):
        return normalize_pinyin_string(s)

    compact = re.sub(r"\s+", "", s)
    if not _CHINESE_RE.match(compact):
        raise ValueError("唤醒词请填写纯中文（如「小栗子」）或空格带调拼音（如 xiao3 li4 zi1）")
    if not 2 <= len(compact) <= 8:
        raise ValueError("中文唤醒词长度须在 2 到 8 个字之间")

    lex = load_lexicon_map(lexicon_path)
    out: list[str] = []
    missing: list[str] = []
    for ch in compact:
        syl = lex.get(ch) or _BUILTIN_PINYIN.get(ch)
        if not syl:
            missing.append(ch)
        else:
            out.append(syl)
    if missing:
        raise ValueError(f"未在离线词典中找到字「{''.join(missing)}」的读音，请改填空格带调拼音")
    return " ".join(out)


def config_path_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "wake_word.json"


_PINYIN_INITIALS = (
    "zh", "ch", "sh",
    "b", "p", "m", "f", "d", "t", "n", "l",
    "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w",
)

_TONE_MARKS = {
    "a": ("a", "ā", "á", "ǎ", "à"),
    "o": ("o", "ō", "ó", "ǒ", "ò"),
    "e": ("e", "ē", "é", "ě", "è"),
    "i": ("i", "ī", "í", "ǐ", "ì"),
    "u": ("u", "ū", "ú", "ǔ", "ù"),
    "ü": ("ü", "ǖ", "ǘ", "ǚ", "ǜ"),
}


def _apply_tone_mark(final: str, tone: int) -> str:
    """按汉语拼音标准标调规则给韵母加 Unicode 声调符号（匹配 sherpa-onnx WenetSpeech tokens.txt）。"""
    f = final.replace("v", "ü")
    if tone not in (1, 2, 3, 4):
        return f
    # 标调优先序：a > o > e > (iu标u / ui标i) > i / u / ü
    idx = -1
    for vowel in ("a", "o", "e"):
        pos = f.find(vowel)
        if pos >= 0:
            idx = pos
            break
    if idx < 0:
        if "iu" in f:
            idx = f.find("iu") + 1
        elif "ui" in f:
            idx = f.find("ui") + 1
        else:
            for vowel in ("i", "u", "ü"):
                pos = f.find(vowel)
                if pos >= 0:
                    idx = pos
                    break
    if idx < 0:
        return f
    ch = f[idx]
    marked = _TONE_MARKS.get(ch, (ch,) * 5)[tone]
    return f[:idx] + marked + f[idx + 1 :]


def expand_tone_sandhi_pinyins(pinyin_str: str) -> list[str]:
    """展开普通话三声连读变调变体（解决真人自然口语「你好(2-3)」「果掌(2-3)」「你好小(2-2-3/3-2-3)」与字典本调不一致导致的漏唤醒）。"""
    norm = normalize_pinyin_string(pinyin_str)
    syls = norm.split()
    variants: list[list[str]] = [list(syls)]

    # 规则 1：相邻两三声 (3,3) -> (2,3)；连续三三声 (3,3,3) -> (2,2,3) 与 (3,2,3)
    n = len(syls)
    tones = [int(s[-1]) for s in syls]
    # 全部从左到右把后面紧跟 3 声的 3 声变 2 声（如 3,3,3 -> 2,2,3；3,3 -> 2,3）
    v_all = list(syls)
    changed_all = False
    for i in range(n - 1):
        if tones[i] == 3 and tones[i + 1] == 3:
            v_all[i] = syls[i][:-1] + "2"
            changed_all = True
    if changed_all:
        variants.append(v_all)

    # 连续三三声额外补充 (3,2,3) 常见口语分组（如 你好-小栗 -> nǐ háo xiǎo lì）
    for i in range(n - 2):
        if tones[i] == 3 and tones[i + 1] == 3 and tones[i + 2] == 3:
            v_mid = list(syls)
            v_mid[i + 1] = syls[i + 1][:-1] + "2"
            variants.append(v_mid)

    # 去重保序（最多 4 个变体防止膨胀）
    out: list[str] = []
    seen: set[str] = set()
    for v in variants:
        s = " ".join(v)
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out[:4]


def pinyin_to_sherpa_tokens(pinyin_str: str, *, valid_tokens: Optional[set[str]] = None) -> str:
    """将空格带调数字拼音（如 `ni3 hao3 song1 guo3`）转为 sherpa-onnx 声母+标调韵母序列（`n ǐ h ǎo s ōng g uǒ`）。"""
    norm = normalize_pinyin_string(pinyin_str)
    out: list[str] = []
    for syl in norm.split():
        tone = int(syl[-1])
        body = syl[:-1]
        ini = ""
        for cand in _PINYIN_INITIALS:
            if body.startswith(cand) and len(body) > len(cand):
                ini = cand
                break
        fin = body[len(ini) :]
        # sherpa-onnx 词表里 j/q/x/y 后韵母写作 u 族（如 uè/ū），n/l 后写作 ü 族（如 ǚ/ǜ/üè）
        if ini in ("j", "q", "x", "y") and fin.startswith("v"):
            fin = "u" + fin[1:]
        marked_fin = _apply_tone_mark(fin, tone)
        # 若提供 tokens.txt 校验集合且偶发缺失某标调韵母，优雅回退至无调或 1 调韵母
        if valid_tokens is not None and marked_fin not in valid_tokens:
            plain_fin = fin.replace("v", "ü")
            if plain_fin in valid_tokens:
                marked_fin = plain_fin
            else:
                for alt_t in (1, 4, 2, 3):
                    alt = _apply_tone_mark(fin, alt_t)
                    if alt in valid_tokens:
                        marked_fin = alt
                        break
        if ini:
            out.append(ini)
        out.append(marked_fin)
    return " ".join(out)


def sherpa_model_files(model_dir: str | Path = SHERPA_KWS_DIR_DEFAULT) -> Optional[dict[str, str]]:
    """探测板上 sherpa-onnx 3.3M 中文 KWS int8 模型文件集；完整存在则返回路径字典。"""
    d = Path(model_dir)
    if not d.is_dir():
        return None
    tokens = d / "tokens.txt"
    if not tokens.is_file():
        return None
    enc = sorted(d.glob("encoder-*.int8.onnx")) or sorted(d.glob("encoder-*.onnx"))
    dec = sorted(d.glob("decoder-*.int8.onnx")) or sorted(d.glob("decoder-*.onnx"))
    joi = sorted(d.glob("joiner-*.int8.onnx")) or sorted(d.glob("joiner-*.onnx"))
    if not (enc and dec and joi):
        return None
    return {
        "dir": str(d),
        "tokens": str(tokens),
        "encoder": str(enc[0]),
        "decoder": str(dec[0]),
        "joiner": str(joi[0]),
    }


def _default_gate_for_phrase(phrase: str, syllables: int) -> float:
    # sherpa-onnx 3.3M 推荐门限 0.25（兼顾高召回与低误唤醒）
    if syllables >= 4:
        return 0.25
    if syllables == 3:
        return 0.28
    return 0.35


def normalize_config(
    raw: Optional[dict],
    *,
    lexicon_path: str | Path = MELOTTS_LEXICON_DEFAULT,
) -> dict:
    """校验并规范化离线唤醒配置（支持中文自动转拼音与自定义灵敏度）。"""
    src = raw if isinstance(raw, dict) else {}
    enabled = bool(src.get("enabled", DEFAULT_CONFIG["enabled"]))

    idle_raw = src.get("idle_sleep_sec", DEFAULT_IDLE_SLEEP_SEC)
    if isinstance(idle_raw, bool):
        raise ValueError("休眠秒数须为数字")
    try:
        idle_sec = int(idle_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("休眠秒数须为整数") from exc
    if idle_sec != 0 and not 15 <= idle_sec <= 600:
        raise ValueError("静默自动休眠时长须为 0（不自动休眠）或 15~600 秒")

    reply_text = str(src.get("reply_text") if src.get("reply_text") is not None else DEFAULT_REPLY_TEXT).strip()
    if not reply_text:
        reply_text = DEFAULT_REPLY_TEXT
    if len(reply_text) > 20:
        raise ValueError("唤醒应答语不超过 20 个字（建议 3~6 字，如「在呢，请说！」）")

    raw_kws = src.get("keywords")
    if raw_kws is None:
        raw_kws = DEFAULT_KEYWORDS
    if not isinstance(raw_kws, list) or not raw_kws:
        raise ValueError("至少保留 1 个唤醒词")
    if len(raw_kws) > 6:
        raise ValueError("最多配置 6 个唤醒词，过多会增加误唤醒")

    cleaned: list[dict] = []
    seen_pinyins: set[str] = set()
    for idx, item in enumerate(raw_kws, start=1):
        if isinstance(item, str):
            phrase = item.strip()
            pinyin_in = ""
            gate_in = None
        elif isinstance(item, dict):
            phrase = str(item.get("phrase") or "").strip()
            pinyin_in = str(item.get("pinyin") or "").strip()
            gate_in = item.get("gate")
        else:
            raise ValueError(f"第 {idx} 个唤醒词格式无效")

        if not phrase and not pinyin_in:
            raise ValueError(f"第 {idx} 个唤醒词不能为空")
        pinyin = normalize_pinyin_string(pinyin_in) if pinyin_in else chinese_to_pinyin(phrase, lexicon_path=lexicon_path)
        if not phrase:
            phrase = pinyin
        if pinyin in seen_pinyins:
            raise ValueError(f"存在重复拼音的唤醒词：{phrase}（{pinyin}）")
        seen_pinyins.add(pinyin)

        syl_count = len(pinyin.split())
        if gate_in is None or gate_in == "":
            gate = _default_gate_for_phrase(phrase, syl_count)
        else:
            if isinstance(gate_in, bool):
                raise ValueError(f"唤醒词「{phrase}」门限须为数字")
            try:
                gate = round(float(gate_in), 4)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"唤醒词「{phrase}」门限格式无效") from exc
            if not 0.005 <= gate <= 0.8:
                raise ValueError(f"唤醒词「{phrase}」触发门限须在 0.005 ~ 0.80 之间")

        cleaned.append({"phrase": phrase, "pinyin": pinyin, "gate": gate})

    return {
        "enabled": enabled,
        "idle_sleep_sec": idle_sec,
        "reply_text": reply_text,
        "keywords": cleaned,
    }


def load_config(
    db_path: Path,
    *,
    lexicon_path: str | Path = MELOTTS_LEXICON_DEFAULT,
) -> dict:
    p = config_path_for_db(db_path)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return normalize_config(raw, lexicon_path=lexicon_path)
        except (OSError, ValueError):
            pass
    return normalize_config(DEFAULT_CONFIG, lexicon_path=lexicon_path)


def save_config(
    db_path: Path,
    new_cfg: dict,
    *,
    lexicon_path: str | Path = MELOTTS_LEXICON_DEFAULT,
) -> dict:
    cleaned = normalize_config(new_cfg, lexicon_path=lexicon_path)
    p = config_path_for_db(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return cleaned


def primary_phrase(cfg: dict) -> str:
    kws = cfg.get("keywords") or []
    if kws and isinstance(kws[0], dict) and kws[0].get("phrase"):
        return str(kws[0]["phrase"])
    return "你好松果"


def _write_chime_wav_48k(path: Path) -> Path:
    """合成清脆双音上扬提示音（48kHz 16-bit 立体声，用于断网/无 TTS 时的零延迟唤醒回执）。"""
    sr = 48000
    segments = [(880.0, 0.065, 0.34), (0.0, 0.025, 0.0), (1318.5, 0.11, 0.38)]
    frames = bytearray()
    for freq, dur, amp in segments:
        count = max(1, int(sr * dur))
        for i in range(count):
            env = math.sin(math.pi * i / count)
            sample = 0 if freq <= 0 else int(amp * 32767 * env * math.sin(2.0 * math.pi * freq * i / sr))
            sample = max(-32767, min(32767, sample))
            frames += struct.pack("<hh", sample, sample)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _trim_silence_wav_inplace(wav_path: Path, *, threshold: int = 450, pad_ms: int = 60, max_dur_sec: float = 1.65) -> None:
    """裁掉 TTS 合成 WAV 头尾多余静音并限制最大时长，确保 0.05s 瞬响且在 O5 建连完成前播完释麦/释喇叭。"""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            ch, sw, sr = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            return
        total_frames = len(raw) // (2 * ch)
        samples = struct.unpack(f"<{total_frames * ch}h", raw)
        first = 0
        for i in range(0, len(samples), ch):
            if abs(samples[i]) > threshold:
                first = i // ch
                break
        last = total_frames - 1
        for i in range(len(samples) - ch, -1, -ch):
            if abs(samples[i]) > threshold:
                last = i // ch
                break
        if last <= first:
            return
        pad_frames = int(sr * pad_ms / 1000)
        start = max(0, first - pad_frames)
        end = min(total_frames, last + pad_frames)
        max_frames = int(sr * max_dur_sec)
        if end - start > max_frames:
            end = start + max_frames
        trimmed = raw[start * 2 * ch : end * 2 * ch]
        if pad_ms >= 200:
            # 尾部补足纯静音防 AX630C ALSA 关流瞬间截断最后一个尾字
            tail_pad = int(sr * 0.22) * 2 * ch
            trimmed = trimmed + (b"\x00" * tail_pad)
        tmp = wav_path.with_name(f".{wav_path.name}.{os.getpid()}.trim.tmp")
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(sw)
            wf.setframerate(sr)
            wf.writeframes(trimmed)
        os.chmod(tmp, 0o600)
        os.replace(tmp, wav_path)
    except Exception:
        pass


def wake_ack_wav_path(db_path: Path) -> Path:
    return offline_tts.tts_cache_dir_for_db(db_path) / "wake_ack.wav"


def ensure_wake_ack_wav(
    db_path: Path,
    reply_text: str = DEFAULT_REPLY_TEXT,
    *,
    force: bool = False,
    reference_wav: Optional[str | Path] = O5_REF_VOICE_DEFAULT,
    tts_fn: Optional[Callable] = None,
) -> Path:
    """预合成或复用唤醒应答短音频（48kHz 立体声）：
    优先用官方 VoxCPM2 克隆 O5 同款默认音色（ref_minicpm_signature_fix.wav）保持声线完全统一 -> 端侧 MeloTTS -> 清脆双音。
    """
    text = str(reply_text or DEFAULT_REPLY_TEXT).strip() or DEFAULT_REPLY_TEXT
    ref_path = Path(reference_wav) if reference_wav else None
    has_o5_ref = bool(ref_path is not None and ref_path.is_file() and ref_path.stat().st_size > 1024)
    cache_sig = f"o5ref|{text}" if has_o5_ref else f"vox|{text}"
    wav_path = wake_ack_wav_path(db_path)
    meta_path = wav_path.with_suffix(".txt")
    if not force and wav_path.is_file() and wav_path.stat().st_size > 4096:
        try:
            if meta_path.is_file() and meta_path.read_text(encoding="utf-8").strip() == cache_sig:
                return wav_path
        except OSError:
            pass

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    # 1. 优先官方 VoxCPM2 克隆 O5 同款声线（声线与后续 O5 实时对话 100% 统一）
    try:
        fn = tts_fn
        if fn is None:
            from src.clients import minicpm

            fn = minicpm.tts
        raw_wav = wav_path.with_name(".wake_ack_vox_raw.wav")
        if has_o5_ref:
            fn(text, str(raw_wav), timeout=15, reference_wav=str(ref_path))
        else:
            fn(f"(清脆亲切女声){text}", str(raw_wav), timeout=15)
        try:
            if raw_wav.is_file() and raw_wav.stat().st_size > 2048:
                offline_tts.convert_wav_to_stereo_48k(raw_wav, wav_path)
                _trim_silence_wav_inplace(wav_path)
                meta_path.write_text(cache_sig, encoding="utf-8")
                return wav_path
        finally:
            try:
                raw_wav.unlink()
            except OSError:
                pass
    except Exception:
        pass

    # 2. 次选端侧 NPU MeloTTS-ZH
    try:
        if Path(offline_tts.MELOTTS_MODEL_DEFAULT).is_file():
            offline_tts.synthesize_wav_with_melotts(text, wav_path, speed=1.05)
            _trim_silence_wav_inplace(wav_path)
            meta_path.write_text(f"melo|{text}", encoding="utf-8")
            return wav_path
    except Exception:
        pass

    # 3. 最终兜底：纯标准库合成清脆双音“叮咚”
    _write_chime_wav_48k(wav_path)
    try:
        meta_path.write_text(f"chime|{text}", encoding="utf-8")
    except OSError:
        pass
    return wav_path


def o5_voice_clip_path(db_path: Path, clip_key: str) -> Path:
    safe_key = re.sub(r"[^A-Za-z0-9_-]+", "_", str(clip_key or "clip")).strip("_") or "clip"
    return offline_tts.tts_cache_dir_for_db(db_path) / f"clip_{safe_key}.wav"


def ensure_o5_voice_clip(
    db_path: Path,
    clip_key: str,
    text: str,
    *,
    force: bool = False,
    max_dur_sec: float = 10.0,
    reference_wav: Optional[str | Path] = O5_REF_VOICE_DEFAULT,
    tts_fn: Optional[Callable] = None,
) -> Path:
    """用官方 VoxCPM2 克隆 O5 同款声线合成并缓存 48kHz 立体声提示音频（断网自动回落端侧 MeloTTS -> 提示音）。"""
    clean_text = str(text or "").strip()
    if not clean_text:
        return wake_ack_wav_path(db_path)
    ref_path = Path(reference_wav) if reference_wav else None
    has_o5_ref = bool(ref_path is not None and ref_path.is_file() and ref_path.stat().st_size > 1024)
    # 带 v2 标记，自动重建此前 5.5s 限长/60ms 尾垫可能吞尾字的旧缓存，并保留 260ms 尾静音防 ALSA 冲刷吞尾
    cache_sig = f"o5ref_v2|{clean_text}" if has_o5_ref else f"vox_v2|{clean_text}"
    wav_path = o5_voice_clip_path(db_path, clip_key)
    meta_path = wav_path.with_suffix(".txt")
    if not force and wav_path.is_file() and wav_path.stat().st_size > 4096:
        try:
            if meta_path.is_file() and meta_path.read_text(encoding="utf-8").strip() == cache_sig:
                return wav_path
        except OSError:
            pass

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fn = tts_fn
        if fn is None:
            from src.clients import minicpm

            fn = minicpm.tts
        raw_wav = wav_path.with_name(f".{wav_path.stem}_vox_raw.wav")
        if has_o5_ref:
            fn(clean_text, str(raw_wav), timeout=15, reference_wav=str(ref_path))
        else:
            fn(f"(清脆亲切女声){clean_text}", str(raw_wav), timeout=15)
        try:
            if raw_wav.is_file() and raw_wav.stat().st_size > 2048:
                offline_tts.convert_wav_to_stereo_48k(raw_wav, wav_path)
                _trim_silence_wav_inplace(wav_path, threshold=200, pad_ms=260, max_dur_sec=max_dur_sec)
                meta_path.write_text(cache_sig, encoding="utf-8")
                return wav_path
        finally:
            try:
                raw_wav.unlink()
            except OSError:
                pass
    except Exception:
        pass

    try:
        if Path(offline_tts.MELOTTS_MODEL_DEFAULT).is_file():
            offline_tts.synthesize_wav_with_melotts(clean_text, wav_path, speed=1.05)
            _trim_silence_wav_inplace(wav_path, threshold=200, pad_ms=260, max_dur_sec=max_dur_sec)
            meta_path.write_text(f"melo_v2|{clean_text}", encoding="utf-8")
            return wav_path
    except Exception:
        pass

    _write_chime_wav_48k(wav_path)
    try:
        meta_path.write_text(f"chime|{clean_text}", encoding="utf-8")
    except OSError:
        pass
    return wav_path


def play_o5_voice_clip_sync(
    db_path: Path,
    clip_key: str,
    text: str,
    *,
    device: str = "plughw:0,1",
    max_dur_sec: float = 10.0,
    runner=None,
) -> bool:
    """同步播放指定 O5 同款声线短提示音（调用前需确保喇叭空闲），返回是否播放成功。"""
    wav = ensure_o5_voice_clip(db_path, clip_key, text, max_dur_sec=max_dur_sec)
    if not wav.is_file():
        return False
    run = runner or subprocess.run
    try:
        res = run(
            ["aplay", "-q", "-D", device, str(wav)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(12, int(max_dur_sec) + 4),
            check=False,
        )
        return getattr(res, "returncode", 0) == 0
    except Exception:
        return False


def play_wake_ack_async(
    db_path: Path,
    reply_text: str = DEFAULT_REPLY_TEXT,
    *,
    device: str = "plughw:0,1",
    runner=None,
) -> Optional[threading.Thread]:
    """在后台线程零延迟播放本地唤醒应答音（正好覆盖 O5 WSS 建连前的喇叭空闲期）。"""
    wav_path = wake_ack_wav_path(db_path)
    if not wav_path.is_file():
        try:
            _write_chime_wav_48k(wav_path)
        except Exception:
            return None

    run = runner or subprocess.run

    def _play() -> None:
        try:
            run(
                ["aplay", "-q", "-D", device, str(wav_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
        except Exception:
            pass

    t = threading.Thread(target=_play, name="pineakeeper-wake-ack", daemon=True)
    t.start()
    return t


class WakeWordController:
    """管理端侧 NPU 离线唤醒轻量子进程（与 O5 严格互斥，命中即退释麦）。"""

    def __init__(
        self,
        *,
        model_path: str = KWS_MODEL_DEFAULT,
        on_wake: Optional[Callable[[str, float], None]] = None,
        on_state_change: Optional[Callable[[str], None]] = None,
        gain_setter: Optional[Callable[[int], bool]] = None,
        worker_cmd_builder: Optional[Callable[[dict], list[str]]] = None,
    ):
        self.model_path = str(model_path)
        self.on_wake = on_wake
        self.on_state_change = on_state_change
        self._gain_setter = gain_setter
        self._worker_cmd_builder = worker_cmd_builder
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._stop_ev = threading.Event()
        self._paused_ev = threading.Event()
        self._paused_ev.set()
        self._reader_thread: Optional[threading.Thread] = None
        self._cfg_sig: str = ""
        self.state: str = "off"  # off | loading | listening | paused | error

    @property
    def available(self) -> bool:
        return (
            sherpa_model_files() is not None
            or Path(self.model_path).is_file()
            or self._worker_cmd_builder is not None
        )

    def is_active(self) -> bool:
        """是否正在占用麦克风监听（paused 仅内存保活模型，不占麦）。"""
        with self._lock:
            return (
                self._proc is not None
                and self._proc.poll() is None
                and self.state in ("loading", "listening")
            )

    def _set_state(self, st: str) -> None:
        self.state = st
        if self.on_state_change:
            try:
                self.on_state_change(st)
            except Exception:
                pass

    def _default_cmd(self, cfg: dict) -> list[str]:
        payload = json.dumps(
            {
                "model_path": self.model_path,
                "keywords": cfg.get("keywords") or DEFAULT_KEYWORDS,
            },
            ensure_ascii=False,
        )
        root_dir = str(Path(__file__).resolve().parents[1])
        return [
            sys.executable,
            "-u",
            "-m",
            "src.wake_word",
            "--worker",
            "--payload",
            payload,
        ]

    def start(self, cfg: dict) -> str:
        sig = json.dumps(cfg.get("keywords") or DEFAULT_KEYWORDS, ensure_ascii=False, sort_keys=True)
        with self._lock:
            if not self.available:
                self._set_state("off")
                return "off"
            # 热恢复：常驻进程已加载好模型且词表未变，发 RESUME 在 50ms 内瞬切监听（无需再等 10s 重载！）
            if self._proc is not None and self._proc.poll() is None and self._cfg_sig == sig:
                if self.state in ("listening", "loading"):
                    return self.state
                if self.state == "paused" and self._proc.stdin is not None:
                    if self._gain_setter is not None:
                        try:
                            self._gain_setter(54)
                        except Exception:
                            pass
                    try:
                        self._paused_ev.clear()
                        self._set_state("loading")
                        self._proc.stdin.write("RESUME\n")
                        self._proc.stdin.flush()
                        return "loading"
                    except (OSError, ValueError):
                        pass

        # 词表变更或尚无常驻进程：先停旧进程再冷启动一次
        self.stop()
        with self._lock:
            if self._gain_setter is not None:
                try:
                    self._gain_setter(54)
                except Exception:
                    pass
            cmd = self._worker_cmd_builder(cfg) if self._worker_cmd_builder else self._default_cmd(cfg)
            env = os.environ.copy()
            env["OMP_NUM_THREADS"] = "1"
            env["OPENBLAS_NUM_THREADS"] = "1"
            root_dir = str(Path(__file__).resolve().parents[1])
            prev_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{root_dir}:{prev_pp}" if prev_pp else root_dir
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    cwd=root_dir,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except Exception:
                self._proc = None
                self._set_state("error")
                return "error"
            self._cfg_sig = sig
            self._stop_ev.clear()
            self._paused_ev.clear()
            self._set_state("loading")
            proc = self._proc
            self._reader_thread = threading.Thread(
                target=self._watch_worker,
                args=(proc,),
                name="pineakeeper-wake-watch",
                daemon=True,
            )
            self._reader_thread.start()
            return "loading"

    def pause(self) -> str:
        """热暂停：仅释放麦克风，保留已加载的 sherpa-onnx 模型在内存（下次恢复仅需 50ms）。"""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self._set_state("off")
                return "off"
            if self.state == "paused":
                return "paused"
            if proc.stdin is None:
                return self.stop()
            try:
                self._paused_ev.clear()
                proc.stdin.write("PAUSE\n")
                proc.stdin.flush()
            except OSError:
                return self.stop()
        # 等待 worker 确认已关闭 arecord 释放麦克风（最多 0.8s，超时兜底杀进程）
        if not self._paused_ev.wait(timeout=0.8):
            return self.stop()
        with self._lock:
            if self._proc is proc:
                self._set_state("paused")
        return "paused"

    def _watch_worker(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if self._stop_ev.is_set():
                    break
                line = raw.strip()
                if not line.startswith("{"):
                    continue
                try:
                    evt = json.loads(line)
                except ValueError:
                    continue
                ev_type = evt.get("event")
                if ev_type == "loading":
                    self._set_state("loading")
                elif ev_type in ("ready", "resumed"):
                    self._paused_ev.clear()
                    self._set_state("listening")
                elif ev_type == "paused":
                    self._paused_ev.set()
                    if self.state != "off":
                        self._set_state("paused")
                elif ev_type == "wake":
                    phrase = str(evt.get("phrase") or "唤醒词")
                    score = float(evt.get("score") or 0.0)
                    # sherpa-onnx 热常驻模式下，命中唤醒时已自行关麦并进入 paused；老 am_3332 子进程则自行退出
                    keep_alive = bool(evt.get("keep_alive"))
                    if keep_alive:
                        self._paused_ev.set()
                        self._set_state("paused")
                    else:
                        self._set_state("off")
                    if self.on_wake and not self._stop_ev.is_set():
                        try:
                            self.on_wake(phrase, score)
                        except Exception:
                            pass
                    if not keep_alive:
                        break
                elif ev_type == "error":
                    self._set_state("error")
                    break
        except Exception:
            pass
        finally:
            self._paused_ev.set()
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                    self._cfg_sig = ""
            if not self._stop_ev.is_set() and self.state != "error":
                self._set_state("off")

    def stop(self) -> str:
        with self._lock:
            self._stop_ev.set()
            proc = self._proc
            self._proc = None
            self._cfg_sig = ""
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
            except OSError:
                pass
        self._paused_ev.set()
        self._set_state("off")
        return "off"

    def reload(self, cfg: dict) -> str:
        self.stop()
        if cfg.get("enabled"):
            return self.start(cfg)
        return "off"


def _sherpa_threshold_from_gate(gate: float) -> float:
    """将配置门限安全映射到 sherpa-onnx 触发阈值（兼容旧 am_3332 的 0.025~0.08 遗留数值，防误唤醒）。"""
    g = float(gate)
    if g < 0.12:
        # 兼容从旧 am_3332 升级过来的小门限，自动平滑映射到高灵敏度 0.22
        return 0.22
    return max(0.15, min(0.75, g))


def set_mic_digital_gain(gain: int, *, card: int = 0, runner=None) -> bool:
    """设置板载 ALSA 麦克风左右数字增益（0~120，默认 15；离线唤醒期适度提升至 45，退出/切 O5 自动还原 15）。"""
    val = max(0, min(120, int(gain)))
    run = runner or subprocess.run
    ok = True
    for ch in ("RX LEFT DIG GAIN", "RX RIGHT DIG GAIN"):
        try:
            res = run(
                ["amixer", "-c", str(int(card)), "cset", f"name={ch}", str(val)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if getattr(res, "returncode", 0) != 0:
                ok = False
        except Exception:
            ok = False
    return ok


def _read_exact(stream, n: int) -> bytes:
    """从无缓冲管道循环读满精确 n 字节；仅当真正 EOF（返回 b''）时提前结束。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


class AdaptiveVoiceGate:
    """自适应环境底噪门限（防高底噪锁死、安静期零解码降 CPU、开口即触发零截头）。"""

    def __init__(
        self,
        *,
        init_floor: float = 0.012,
        min_thresh: float = 0.008,
        mult: float = 1.65,
        margin: float = 0.0045,
        warmup_chunks: int = 5,
    ) -> None:
        self.floor = float(init_floor)
        self.min_thresh = float(min_thresh)
        self.mult = float(mult)
        self.margin = float(margin)
        self._warmup_left = int(warmup_chunks)
        self._warmup_vals: list[float] = []

    @property
    def threshold(self) -> float:
        return max(self.min_thresh, self.floor * self.mult + self.margin)

    def update(self, rms: float) -> tuple[bool, float]:
        r = max(1e-6, float(rms))
        if self._warmup_left > 0:
            self._warmup_vals.append(r)
            self._warmup_left -= 1
            self.floor = max(0.002, min(0.06, min(self._warmup_vals)))
            th = self.threshold
            return (r > th), th
        th = self.threshold
        is_voice = r > th
        # 低底噪快降、稳态背景声慢升，绝不因初始底噪过低而永久锁死在“全程有声”
        if r <= self.floor:
            self.floor = self.floor * 0.85 + r * 0.15
        elif r < max(0.06, self.floor * 2.5):
            self.floor = self.floor * 0.96 + min(r, 0.06) * 0.04
        return is_voice, th


def _append_rotating_log(log_path: Path, msg: str, *, max_bytes: int = 131072, keep_bytes: int = 32768) -> None:
    """写入带大小上限轮转的唤醒日志，避免长时间值守写爆内存盘 /tmp。"""
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            tail = log_path.read_bytes()[-keep_bytes:]
            nl = tail.find(b"\n")
            if nl >= 0:
                tail = tail[nl + 1 :]
            log_path.write_bytes(tail)
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _read_wake_frame(rec, app, stop_ev, listen_ev, log, *, clock=time.monotonic):
    """Only the parent controls this worker's lifetime. Silence still returns PCM."""
    deadline = clock() + 2.0
    while listen_ev.is_set() and not stop_ev.is_set():
        raw = rec.record(100)
        if stop_ev.is_set() or not listen_ev.is_set():
            return None
        if raw and len(raw) >= 64:
            return raw
        if clock() >= deadline:
            raise TimeoutError("no microphone frames for 2s")
        if app.need_exit():
            log("empty PCM with Maix exit flag; clearing worker flag")
            app.set_exit_flag(False)
        stop_ev.wait(0.02)
    return None


def _run_sherpa_worker(kws: list[dict], files: dict[str, str], *, mic_device: str = "plughw:0,0") -> int:
    """首选引擎：sherpa-onnx 3.3M 中文 Zipformer KWS + maix.audio.Recorder(16kHz mono) 纯正音频流 + 50ms 热常驻。

    2026-12-26 硬件实测关键发现：
    - 直接调用 ALSA `arecord -D plughw:0,0` 在 Axera AX630C I2S 驱动上存在 1kHz->500Hz/7.5kHz 频谱镜像畸变；
    - 改用 `maix.audio.Recorder(sample_rate=16000, channel=1)` 经 Axera AX_AI 采集，1kHz 正弦波 FFT 误差 0.0Hz，
      释放 `del rec` 即刻归零驱动引用，无缝交棒给 `o5-harness-rs`。
    """
    import collections
    import gc
    import tempfile

    import numpy as np
    import sherpa_onnx
    from maix import app as maix_app, audio as maix_audio
    from maix.peripheral import key

    # The main application owns the shutter button. MaixPy's default OK listener
    # can leave Recorder.record() returning empty buffers after a key press.
    key.rm_default_listener()

    log_path = Path("/tmp/wake_worker.log")

    def _wlog(msg: str) -> None:
        _append_rotating_log(log_path, msg)

    valid_tokens = {
        ln.split()[0]
        for ln in Path(files["tokens"]).read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    kw_lines: list[str] = []
    phrase_by_tag: dict[str, dict] = {}
    for idx, k in enumerate(kws):
        phrase = str(k.get("phrase") or f"kw{idx}").strip()
        pinyin = str(k.get("pinyin") or "").strip()
        if not pinyin:
            continue
        th = _sherpa_threshold_from_gate(float(k.get("gate", 0.20)))
        eff_th = min(th, 0.22)
        tag = f"KW{idx}"
        phrase_by_tag[tag] = {"phrase": phrase, "pinyin": pinyin, "gate": eff_th}
        for py_var in expand_tone_sandhi_pinyins(pinyin):
            tok_seq = pinyin_to_sherpa_tokens(py_var, valid_tokens=valid_tokens)
            kw_lines.append(f"{tok_seq} :2.0 #{eff_th:.2f} @{tag}")

    if not kw_lines:
        print(json.dumps({"event": "error", "error": "empty_keywords"}, ensure_ascii=False), flush=True)
        return 2

    stop_ev = threading.Event()
    listen_ev = threading.Event()
    listen_ev.set()
    rec_released_ev = threading.Event()
    rec_released_ev.set()

    def _on_term(_sig, _frame):
        stop_ev.set()
        listen_ev.clear()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    # 独立命令线程监听主进程发来的 PAUSE / RESUME / QUIT，实现 50ms 热启停（模型常驻不重载）
    def _stdin_loop() -> None:
        try:
            for raw in sys.stdin:
                cmd = raw.strip().upper()
                if cmd == "PAUSE":
                    listen_ev.clear()
                    # 等待主采音循环释放 maix.audio.Recorder（最多 0.6s）后再回执 paused
                    rec_released_ev.wait(timeout=0.6)
                    _wlog("CMD PAUSE -> maix.audio.Recorder released")
                    print(json.dumps({"event": "paused"}, ensure_ascii=False), flush=True)
                elif cmd == "RESUME":
                    _wlog("CMD RESUME -> awaiting PCM")
                    listen_ev.set()
                elif cmd == "QUIT":
                    stop_ev.set()
                    listen_ev.clear()
                    break
        except Exception:
            pass
        finally:
            stop_ev.set()
            listen_ev.clear()

    threading.Thread(target=_stdin_loop, name="wake-stdin", daemon=True).start()

    fd, kw_name = tempfile.mkstemp(prefix="sherpa_kw_", suffix=".txt")
    os.close(fd)
    kw_tmp = Path(kw_name)
    try:
        kw_tmp.write_text("\n".join(kw_lines) + "\n", encoding="utf-8")
        t_ld = time.monotonic()
        spotter = sherpa_onnx.KeywordSpotter(
            tokens=files["tokens"],
            encoder=files["encoder"],
            decoder=files["decoder"],
            joiner=files["joiner"],
            num_threads=1,
            sample_rate=16000,
            feature_dim=80,
            keywords_file=str(kw_tmp),
            keywords_score=2.0,
            keywords_threshold=0.20,
            provider="cpu",
        )
        stream = spotter.create_stream()
        use_ndarray_feed = [True]
        _wlog(f"loaded sherpa-onnx in {time.monotonic()-t_ld:.2f}s lines={len(kw_lines)} (maix.audio hot-resident, 1-thread)")
        initial = True

        while not stop_ev.is_set():
            if not listen_ev.is_set():
                time.sleep(0.05)
                continue

            rec = None
            rec_released_ev.clear()
            try:
                # 还原默认数字增益 15，完全交给 Axera AX_AI + maix.audio.Recorder(volume=85) 输出纯净 16kHz 单声道
                set_mic_digital_gain(15)
                rec = maix_audio.Recorder(sample_rate=16000, channel=1, block=True)
                rec.volume(85)
                spotter.reset_stream(stream)
                first_frame = True

                pre_roll: collections.deque[np.ndarray] = collections.deque(maxlen=6)
                active_tail = 0
                was_active = False
                vad = AdaptiveVoiceGate()
                last_stat_at = time.monotonic()
                max_rms_win = 0.0
                max_pk_win = 0.0
                dec_chunks = 0

                def _feed_and_check(wave_f32: np.ndarray) -> Optional[str]:
                    if use_ndarray_feed[0]:
                        try:
                            stream.accept_waveform(16000, wave_f32)
                        except TypeError:
                            use_ndarray_feed[0] = False
                            stream.accept_waveform(16000, wave_f32.tolist())
                    else:
                        stream.accept_waveform(16000, wave_f32.tolist())
                    while spotter.is_ready(stream):
                        spotter.decode_stream(stream)
                        r = spotter.get_result(stream).strip()
                        if r:
                            return r
                    return None

                while not stop_ev.is_set() and listen_ev.is_set():
                    raw = _read_wake_frame(rec, maix_app, stop_ev, listen_ev, _wlog)
                    if raw is None:
                        break
                    if first_frame:
                        _wlog(f"listening PCM bytes={len(raw)}")
                        print(json.dumps({"event": "ready" if initial else "resumed",
                                          "engine": "sherpa-onnx", "count": len(kw_lines)}), flush=True)
                        initial = first_frame = False
                    usable = len(raw) - (len(raw) % 2)
                    samples = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)
                    rms = float(np.sqrt(np.mean(samples * samples))) + 1e-6
                    pk = float(np.max(np.abs(samples)))
                    if rms > max_rms_win:
                        max_rms_win = rms
                    if pk > max_pk_win:
                        max_pk_win = pk

                    is_voice, _th = vad.update(rms)

                    hit_tag: Optional[str] = None
                    if is_voice:
                        if active_tail == 0 and pre_roll:
                            for prev in pre_roll:
                                hit_tag = _feed_and_check(prev)
                                if hit_tag:
                                    break
                            pre_roll.clear()
                        active_tail = 14  # 尾静音 1.4s 保证完整吐出词尾
                        was_active = True
                        if not hit_tag:
                            hit_tag = _feed_and_check(samples)
                            dec_chunks += 1
                    else:
                        if active_tail > 0:
                            active_tail -= 1
                            hit_tag = _feed_and_check(samples)
                            dec_chunks += 1
                            if active_tail == 0 and was_active:
                                spotter.reset_stream(stream)
                                was_active = False
                        else:
                            pre_roll.append(samples)

                    now_t = time.monotonic()
                    if now_t - last_stat_at >= 60.0:
                        _wlog(
                            f"stat max_rms={max_rms_win:.4f} max_pk={max_pk_win:.3f} "
                            f"floor={vad.floor:.4f} th={vad.threshold:.4f} dec_chunks={dec_chunks}"
                        )
                        max_rms_win = 0.0
                        max_pk_win = 0.0
                        dec_chunks = 0
                        last_stat_at = now_t

                    if hit_tag:
                        hit = phrase_by_tag.get(hit_tag) or {"phrase": hit_tag, "pinyin": "", "gate": 0.20}
                        _wlog(f"WAKE HIT: {hit['phrase']} (tag={hit_tag}, max_rms={max_rms_win:.4f})")
                        listen_ev.clear()
                        # 先彻底释放 maix.audio.Recorder 麦克风驱动再通知主进程拉起 O5！
                        del rec
                        rec = None
                        gc.collect()
                        rec_released_ev.set()
                        print(
                            json.dumps(
                                {
                                    "event": "wake",
                                    "engine": "sherpa-onnx",
                                    "keep_alive": True,
                                    "phrase": hit["phrase"],
                                    "pinyin": hit["pinyin"],
                                    "score": 1.0,
                                },
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
                        break
            except Exception as exc:
                _wlog(f"recorder loop err: {exc}")
                print(json.dumps({"event": "loading"}), flush=True)
                stop_ev.wait(0.3)
            finally:
                if rec is not None:
                    del rec
                    rec = None
                    gc.collect()
                rec_released_ev.set()
    finally:
        try:
            kw_tmp.unlink()
        except OSError:
            pass
    return 0


def _run_worker(payload_json: str) -> int:
    """板端独立轻量子进程：优先 sherpa-onnx 3.3M 中文 KWS，无则优雅回退板载 NPU am_3332，命中立刻退出释麦。"""
    cfg = json.loads(payload_json)
    model_path = str(cfg.get("model_path") or KWS_MODEL_DEFAULT)
    kws = list(cfg.get("keywords") or DEFAULT_KEYWORDS)
    if not kws:
        print(json.dumps({"event": "error", "error": "missing_keywords"}, ensure_ascii=False), flush=True)
        return 2

    # 1. 首选 sherpa-onnx 3.3M WenetSpeech 中文唤醒引擎（抗噪/召回远强于 am_3332）
    s_files = sherpa_model_files(cfg.get("sherpa_dir") or SHERPA_KWS_DIR_DEFAULT)
    if s_files is not None:
        try:
            import sherpa_onnx  # noqa: F401

            return _run_sherpa_worker(kws, s_files)
        except Exception:
            pass

    # 2. 离线兜底：板载 NPU am_3332_192_int8.mud
    if not Path(model_path).is_file():
        print(json.dumps({"event": "error", "error": "missing_model"}, ensure_ascii=False), flush=True)
        return 2

    stop_flag = [False]

    def _on_term(_sig, _frame):
        stop_flag[0] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    from maix import err, nn

    sp = nn.Speech(model_path)
    init_ok = False
    last_err = ""
    for dev_name in ("", "plughw:0,0", "hw:0,0"):
        try:
            rc = sp.init(nn.SpeechDevice.DEVICE_MIC, dev_name) if dev_name else sp.init(nn.SpeechDevice.DEVICE_MIC)
            if rc == err.Err.ERR_NONE:
                init_ok = True
                break
            last_err = str(rc)
        except Exception as exc:
            last_err = str(exc)

    if not init_ok:
        print(json.dumps({"event": "error", "error": f"mic_init_failed:{last_err}"}, ensure_ascii=False), flush=True)
        return 3

    kw_tbl = [str(k["pinyin"]) for k in kws]
    kw_gate = [float(k.get("gate", 0.05)) for k in kws]
    matched: list[tuple[int, float]] = []

    def _cb(data, length):
        if matched:
            return
        best_i = -1
        best_s = 0.0
        for i in range(min(length, len(kw_gate))):
            sc = float(data[i])
            if sc >= kw_gate[i] and sc > best_s:
                best_s = sc
                best_i = i
        if best_i >= 0:
            matched.append((best_i, best_s))

    rc_k = sp.kws(kw_tbl, kw_gate, _cb, True)
    if rc_k != err.Err.ERR_NONE:
        print(json.dumps({"event": "error", "error": f"kws_init_failed:{rc_k}"}, ensure_ascii=False), flush=True)
        return 4

    # 跳过开头 1 帧避免麦克风上电瞬态爆音误触发
    try:
        sp.skip_frames(1)
    except Exception:
        pass

    print(json.dumps({"event": "ready", "count": len(kws)}, ensure_ascii=False), flush=True)

    while not stop_flag[0] and not matched:
        frames = sp.run(1)
        if frames < 1:
            time.sleep(0.05)

    if matched:
        idx, score = matched[0]
        hit = kws[idx]
        print(
            json.dumps(
                {
                    "event": "wake",
                    "phrase": hit.get("phrase", ""),
                    "pinyin": hit.get("pinyin", ""),
                    "score": round(score, 4),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        # 立即退出进程，由内核毫秒级彻底收回麦克风与 NPU 驱动，避免析构阻塞
        os._exit(0)

    try:
        sp.dec_deinit(nn.SpeechDecoder.DECODER_ALL)
    except Exception:
        pass
    del sp
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="松果掌柜端侧 NPU 离线语音唤醒子进程")
    ap.add_argument("--worker", action="store_true", help="作为离线唤醒子进程运行")
    ap.add_argument("--payload", type=str, default="", help="JSON 配置负载")
    ap.add_argument("--prewarm-ack", type=Path, default=None, help="为指定数据库预合成唤醒应答音")
    args = ap.parse_args(argv)
    if args.prewarm_ack is not None:
        cfg = load_config(args.prewarm_ack)
        out = ensure_wake_ack_wav(args.prewarm_ack, cfg["reply_text"], force=True)
        print(f"WAKE_ACK_OK {out} {out.stat().st_size}")
        return 0
    if args.worker:
        return _run_worker(args.payload)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
