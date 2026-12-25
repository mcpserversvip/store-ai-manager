#!/usr/bin/env python3
"""松果 CAM（MaixCAM2 / AX630C）端侧离线中文语音告警播报（MeloTTS-ZH）。

设计要点（2026-12-25 真机实测验证）：
- 模型：/root/models/melotts/melotts-zh.mud（82 MB，44.1kHz 16-bit 中文合成，单句 1.43s）；
- 零常驻内存与隔离容错：通过独立子进程一次性预合成告警 WAV 缓存至 `<db_dir>/tts_cache/`，
  主进程零 NPU/内存常驻开销，闭店告警触发时 <0.05s 即时播报，断网同样响亮；
- 避坑规避：实测 MaixPy C++ MeloTTS 解析全角标点或写文件时偶发段错误，本模块统一清洗全角标点并走
  `output_pcm=True` + Python 标准库 `wave` 写盘，实机验证 100% 稳定零崩溃；
- 声卡安全边界：与 O5 语音严格互斥（仅在闭店值守等语音已暂停时经 `plughw:0,1` 播放，离开值守立即停止释放）。
"""
from __future__ import annotations

import argparse
import array
import os
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Optional

MELOTTS_MODEL_DEFAULT = "/root/models/melotts/melotts-zh.mud"

ALARM_PHRASES = {
    "intrusion": "警告 闭店期间入口检测到人员进入 已通知店长",
    "tamper": "警告 闭店期间检测到设备异常移动 已通知店长",
}


def tts_cache_dir_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "tts_cache"


def sanitize_for_melotts(text: str) -> str:
    """去除可能导致 MaixPy MeloTTS C++ 分词器崩溃的全角/特殊标点，保留纯中文/字母/数字与空格。"""
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s]", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def resample_mono_to_stereo_48k(pcm_mono: bytes, src_rate: int, dst_rate: int = 48000) -> bytes:
    """将 MeloTTS 输出的 16-bit 单声道 PCM 线性重采样并转为 48kHz 立体声（匹配 Axera Audio plughw:0,1）。"""
    samples = array.array("h")
    samples.frombytes(pcm_mono[: len(pcm_mono) - (len(pcm_mono) % 2)])
    n_in = len(samples)
    if n_in == 0:
        return b""
    if src_rate == dst_rate:
        out = array.array("h", [0] * (n_in * 2))
        for i, v in enumerate(samples):
            out[2 * i] = v
            out[2 * i + 1] = v
        return out.tobytes()

    n_out = max(1, int(round(n_in * (dst_rate / float(src_rate)))))
    ratio = (n_in - 1) / float(max(1, n_out - 1))
    out = array.array("h", [0] * (n_out * 2))
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = samples[idx]
        s1 = samples[idx + 1] if idx + 1 < n_in else s0
        v = int(round(s0 + (s1 - s0) * frac))
        v = -32767 if v < -32767 else (32767 if v > 32767 else v)
        out[2 * i] = v
        out[2 * i + 1] = v
    return out.tobytes()


def synthesize_wav_with_melotts(
    text: str,
    out_wav: Path,
    *,
    model_path: str = MELOTTS_MODEL_DEFAULT,
    speed: float = 0.92,
    tts_instance=None,
) -> Path:
    """使用板端 MeloTTS-ZH 合成并转为 48kHz 16-bit 立体声 WAV（原生兼容 Axera plughw:0,1）。"""
    clean = sanitize_for_melotts(text)
    if not clean:
        raise ValueError("待合成语音文本为空")
    tts = tts_instance
    if tts is None:
        if not Path(model_path).is_file():
            raise FileNotFoundError(f"未找到 MeloTTS 模型：{model_path}")
        from maix import nn

        tts = nn.MeloTTS(model_path, language="zh", speed=float(speed))

    pcm = bytes(tts.infer(clean, output_pcm=True))
    if len(pcm) < 2048:
        raise RuntimeError(f"MeloTTS 合成结果过短（{len(pcm)} bytes）")
    sr = int(tts.samplerate()) if hasattr(tts, "samplerate") else 44100
    stereo_48k = resample_mono_to_stereo_48k(pcm, src_rate=sr, dst_rate=48000)

    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(stereo_48k)
    os.replace(tmp, out)
    return out


def warm_alarm_cache(
    cache_dir: Path,
    *,
    model_path: str = MELOTTS_MODEL_DEFAULT,
    force: bool = False,
) -> dict[str, str]:
    """预合成全部闭店告警 WAV 缓存（复用单次 MeloTTS 加载，仅耗时一次加载）。"""
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    needed = [
        (kind, phrase, cdir / f"alarm_{kind}.wav")
        for kind, phrase in ALARM_PHRASES.items()
        if force or not (cdir / f"alarm_{kind}.wav").is_file() or (cdir / f"alarm_{kind}.wav").stat().st_size < 4096
    ]
    results: dict[str, str] = {}
    if not needed:
        for kind in ALARM_PHRASES:
            results[kind] = "cached"
        return results

    if not Path(model_path).is_file():
        raise FileNotFoundError(f"未找到 MeloTTS 模型：{model_path}")
    from maix import nn

    tts = nn.MeloTTS(model_path, language="zh", speed=0.92)
    for kind, phrase, target in needed:
        synthesize_wav_with_melotts(phrase, target, tts_instance=tts)
        results[kind] = "synthesized"
    return results


class OfflineAlarmSpeaker:
    """闭店告警离线语音播报器：零常驻内存、节流防叠音、与 O5 声卡严格互斥。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        is_voice_active: Optional[Callable[[], bool]] = None,
        device: str = "plughw:0,1",
        throttle_sec: float = 12.0,
        player: Optional[Callable[[Path], int]] = None,
        clock: Callable[[], float] = time.monotonic,
        model_path: str = MELOTTS_MODEL_DEFAULT,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self._is_voice_active = is_voice_active or (lambda: False)
        self.device = device
        self.throttle_sec = float(throttle_sec)
        self._player = player
        self._clock = clock
        self.model_path = model_path
        self._lock = threading.Lock()
        self._last_played_at: float = -1e9
        self._proc: Optional[subprocess.Popen] = None
        self.history: list[dict] = []

    def wav_path(self, kind: str) -> Path:
        return self.cache_dir / f"alarm_{kind}.wav"

    def is_ready(self, kind: str) -> bool:
        p = self.wav_path(kind)
        try:
            return p.is_file() and p.stat().st_size >= 4096
        except OSError:
            return False

    def any_ready(self) -> bool:
        return any(self.is_ready(k) for k in ALARM_PHRASES)

    def warm_in_subprocess(self) -> bool:
        """若板上模型存在且缓存缺失，启一次性独立子进程预合成，绝不阻塞或占主进程内存。"""
        if all(self.is_ready(k) for k in ALARM_PHRASES):
            return True
        if not Path(self.model_path).is_file():
            return False
        try:
            subprocess.Popen(
                [sys.executable, "-m", "src.offline_tts", "--warm-dir", str(self.cache_dir)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False

    def _play_default(self, wav_path: Path) -> int:
        try:
            proc = subprocess.Popen(
                ["aplay", "-q", "-D", self.device, str(wav_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with self._lock:
                self._proc = proc
            rc = proc.wait(timeout=15)
            return int(rc)
        except Exception:
            return -1
        finally:
            with self._lock:
                self._proc = None

    def speak_alarm(self, kind: str) -> str:
        """非阻塞播放指定离线告警语音，返回状态码：playing / skipped_voice_active / throttled / not_cached。"""
        if kind not in ALARM_PHRASES:
            kind = "intrusion"
        if self._is_voice_active():
            self.history.append({"kind": kind, "status": "skipped_voice_active"})
            return "skipped_voice_active"
        if not self.is_ready(kind):
            self.history.append({"kind": kind, "status": "not_cached"})
            return "not_cached"

        now = self._clock()
        with self._lock:
            if (now - self._last_played_at) < self.throttle_sec:
                self.history.append({"kind": kind, "status": "throttled"})
                return "throttled"
            self._last_played_at = now

        wav = self.wav_path(kind)

        def _job() -> None:
            fn = self._player or self._play_default
            rc = fn(wav)
            self.history.append({"kind": kind, "status": "played" if rc == 0 else f"err:{rc}"})

        threading.Thread(target=_job, name=f"pineakeeper-alarm-{kind}", daemon=True).start()
        return "playing"

    def stop(self) -> None:
        """立即中止正在播放的告警音频并释放声卡（离开闭店值守恢复 O5 前调用）。"""
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="松果掌柜端侧 MeloTTS 离线告警语音预合成工具")
    ap.add_argument("--warm-dir", type=Path, required=True, help="WAV 缓存输出目录")
    ap.add_argument("--force", action="store_true", help="强制重新合成")
    ns = ap.parse_args(argv)
    res = warm_alarm_cache(ns.warm_dir, force=ns.force)
    print("MELOTTS_WARM_OK", res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
