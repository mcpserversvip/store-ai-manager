#!/usr/bin/env python3
"""松果掌柜（PineaKeeper）双层告警语音引擎：云端 VoxCPM2 店长声纹克隆优先 + 端侧 MeloTTS-ZH 离线兜底。

架构与实测基线（2026-12-25 松果 CAM 真机实测）：
1. 优先通道（VoxCPM2 音色克隆与合成 · POST /v1/audio/speech）：
   - 店长在【闭店值守】页点击【录店长声】，录制 5 秒本人原声（私有存 `<db_dir>/tts_cache/boss_voice_ref.wav`，权限 0600，绝不进代码仓）；
   - 调用官方 `VoxCPM2` 克隆店长声纹合成专属威慑告警语音（真机实测 1.25 秒出 48kHz WAV），自动转为 48kHz 立体声缓存；
   - 未录店长原声时优先使用 `VoxCPM2` 默认威严男声合成；
2. 离线兜底通道（端侧 NPU MeloTTS-ZH · /root/models/melotts/melotts-zh.mud）：
   - 当断网、MAP 不可达或 VoxCPM2 调用失败时，无缝自动播放端侧预合成的 48kHz 立体声中文告警语音，保证断网同样声光齐响；
3. 硬件边界：
   - 统一输出 `48kHz 16-bit 立体声 WAV` 原生适配 Axera Audio (`plughw:0,1`)；
   - 与 O5 语音严格互斥（仅在闭店值守等语音暂停时播放/录音，离开值守立即停播释放声卡）。
"""
from __future__ import annotations

import argparse
import array
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

SHANGHAI = timezone(timedelta(hours=8))
MELOTTS_MODEL_DEFAULT = "/root/models/melotts/melotts-zh.mud"

# 端侧 MeloTTS 文本（清洗全角标点规避 C++ 分词器段错误）
ALARM_PHRASES = {
    "intrusion": "警告 闭店期间入口检测到人员进入 已通知店长",
    "tamper": "警告 闭店期间检测到设备异常移动 已通知店长",
}

# 云端 VoxCPM2 克隆文本（有店长原声时直接克隆声纹，无原声时带威严声线提示）
VOX_CLONED_PHRASES = {
    "intrusion": "警告！现在已经闭店打烊，入口检测到有人闯入，我已收到通知，请立刻离开！",
    "tamper": "警告！不要碰我的设备！闭店期间检测到异常移动，现场画面已发给店长！",
}

VOX_DEFAULT_PHRASES = {
    "intrusion": "(严肃威严男声)警告！现在已经闭店打烊，入口检测到有人进入，已通知店长！",
    "tamper": "(严肃威严男声)警告！闭店期间检测到设备异常移动，已通知店长！",
}


def tts_cache_dir_for_db(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "tts_cache"


def sanitize_for_melotts(text: str) -> str:
    """去除可能导致 MaixPy MeloTTS C++ 分词器崩溃的全角/特殊标点，保留纯中文/字母/数字与空格。"""
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s]", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def resample_mono_to_stereo_48k(pcm_mono: bytes, src_rate: int, dst_rate: int = 48000) -> bytes:
    """将 16-bit 单声道 PCM 线性重采样并转为 48kHz 立体声（匹配 Axera Audio plughw:0,1）。"""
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


def convert_wav_to_stereo_48k(src_wav: Path, dst_wav: Path) -> Path:
    """将任意 16-bit 单声道/立体声 WAV 统一转换为 48kHz 16-bit 立体声 WAV（原子写盘 + 0600 权限）。"""
    src = Path(src_wav)
    with wave.open(str(src), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw != 2 or not raw:
        raise ValueError(f"不支持的 WAV 格式：ch={ch}, sw={sw}, sr={sr}, bytes={len(raw)}")

    if ch == 1:
        stereo_pcm = resample_mono_to_stereo_48k(raw, src_rate=sr, dst_rate=48000)
    elif ch == 2 and sr == 48000:
        stereo_pcm = raw
    else:
        # 多声道先混成单声道再重采样到 48kHz 立体声
        s = array.array("h")
        s.frombytes(raw[: len(raw) - (len(raw) % (2 * ch))])
        mono = array.array("h", [s[i] for i in range(0, len(s), ch)])
        stereo_pcm = resample_mono_to_stereo_48k(mono.tobytes(), src_rate=sr, dst_rate=48000)

    out = Path(dst_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(stereo_pcm)
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    return out


def synthesize_wav_with_melotts(
    text: str,
    out_wav: Path,
    *,
    model_path: str = MELOTTS_MODEL_DEFAULT,
    speed: float = 0.92,
    tts_instance=None,
) -> Path:
    """使用板端 MeloTTS-ZH 合成并转为 48kHz 16-bit 立体声 WAV（离线兜底）。"""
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


def synthesize_voxcpm2_alarm(
    kind: str,
    cache_dir: Path,
    *,
    reference_wav: Optional[Path] = None,
    tts_fn: Optional[Callable] = None,
    timeout: int = 30,
) -> Path:
    """调用官方 VoxCPM2 合成（支持店长声纹克隆）并转为 48kHz 立体声告警 WAV。"""
    if kind not in VOX_CLONED_PHRASES:
        kind = "intrusion"
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    has_ref = reference_wav is not None and Path(reference_wav).is_file() and Path(reference_wav).stat().st_size > 1024
    text = VOX_CLONED_PHRASES[kind] if has_ref else VOX_DEFAULT_PHRASES[kind]

    if tts_fn is None:
        from src.clients import minicpm

        def _default_tts(txt: str, out_p: str, ref_p: Optional[Path]) -> str:
            return minicpm.tts(txt, out_p, timeout=timeout, reference_wav=ref_p)

        tts_fn = _default_tts

    with tempfile.NamedTemporaryFile(prefix=".vox_raw_", suffix=".wav", dir=cdir, delete=False) as tf:
        raw_path = Path(tf.name)
    try:
        tts_fn(text, str(raw_path), Path(reference_wav) if has_ref else None)
        target = cdir / f"vox_alarm_{kind}.wav"
        convert_wav_to_stereo_48k(raw_path, target)
        return target
    finally:
        try:
            if raw_path.exists():
                raw_path.unlink()
        except OSError:
            pass


def _write_voice_meta(cache_dir: Path, *, engine: str, has_boss_ref: bool) -> dict:
    meta = {
        "engine": engine,
        "has_boss_ref": bool(has_boss_ref),
        "updated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
    }
    p = Path(cache_dir) / "voice_meta.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return meta


def clone_all_alarms_with_voxcpm2(
    cache_dir: Path,
    *,
    reference_wav: Optional[Path] = None,
    tts_fn: Optional[Callable] = None,
    timeout: int = 35,
) -> dict:
    """用官方 VoxCPM2 合成全部闭店告警语音（有店长原声即克隆店长声纹，否则用威严声线）。"""
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    ref = Path(reference_wav) if reference_wav else (cdir / "boss_voice_ref.wav")
    has_ref = ref.is_file() and ref.stat().st_size > 1024
    files = {}
    for kind in ("intrusion", "tamper"):
        out = synthesize_voxcpm2_alarm(
            kind, cdir, reference_wav=(ref if has_ref else None), tts_fn=tts_fn, timeout=timeout
        )
        files[kind] = str(out)
    engine = "voxcpm2_cloned" if has_ref else "voxcpm2_default"
    meta = _write_voice_meta(cdir, engine=engine, has_boss_ref=has_ref)
    return {"ok": True, "engine": engine, "has_boss_ref": has_ref, "files": files, "meta": meta}


def record_boss_voice_sample(
    out_wav: Path,
    *,
    duration_sec: int = 5,
    capture_device: str = "plughw:0,0",
) -> Path:
    """通过松果 CAM 麦克风录制店长原声 WAV（优先 maix.audio.Recorder 16kHz 单声道零失真，0600 私有存储）。"""
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    dur = max(2, min(10, int(duration_sec)))
    try:
        # 优先使用 MaixPy 原生 Axera AX_AI 录音（避免 ALSA arecord 在 AX630C 上的频谱镜像失真）
        recorded_pcm = bytearray()
        try:
            import gc
            from maix import audio as maix_audio

            rec = maix_audio.Recorder(sample_rate=16000, channel=1, block=True)
            try:
                rec.volume(85)
                for _ in range(dur * 10):
                    chunk = rec.record(100)
                    if chunk:
                        recorded_pcm.extend(chunk)
            finally:
                del rec
                gc.collect()
        except Exception:
            recorded_pcm.clear()

        if len(recorded_pcm) >= 8000:
            usable = len(recorded_pcm) - (len(recorded_pcm) % 2)
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(bytes(recorded_pcm[:usable]))
            os.chmod(tmp, 0o600)
            os.replace(tmp, out)
            return out

        res = subprocess.run(
            [
                "arecord", "-q", "-D", capture_device,
                "-f", "S16_LE", "-r", "16000", "-c", "1",
                "-d", str(dur),
                str(tmp),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=dur + 8,
            check=False,
        )
        if res.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 4096:
            err = (res.stderr or b"").decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"麦克风录音失败（请确认语音已暂停）：{err[:60] or res.returncode}")
        os.chmod(tmp, 0o600)
        os.replace(tmp, out)
        return out
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def warm_alarm_cache(
    cache_dir: Path,
    *,
    model_path: str = MELOTTS_MODEL_DEFAULT,
    force: bool = False,
    with_vox: bool = False,
) -> dict[str, str]:
    """预合成闭店告警 WAV 缓存（端侧 MeloTTS 离线兜底；可选同步预热云端 VoxCPM2）。"""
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
    else:
        if not Path(model_path).is_file():
            raise FileNotFoundError(f"未找到 MeloTTS 模型：{model_path}")
        from maix import nn

        tts = nn.MeloTTS(model_path, language="zh", speed=0.92)
        for kind, phrase, target in needed:
            synthesize_wav_with_melotts(phrase, target, tts_instance=tts)
            results[kind] = "synthesized"

    if with_vox:
        try:
            vres = clone_all_alarms_with_voxcpm2(cdir)
            results["voxcpm2"] = vres["engine"]
        except Exception as exc:
            results["voxcpm2"] = f"fallback_melo:{exc}"
    return results


class OfflineAlarmSpeaker:
    """闭店告警双层语音播报器：优先官方 VoxCPM2（支持店长声纹克隆），异常/断网自动回退端侧 MeloTTS-ZH。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        is_voice_active: Optional[Callable[[], bool]] = None,
        device: str = "plughw:0,1",
        capture_device: str = "plughw:0,0",
        throttle_sec: float = 12.0,
        player: Optional[Callable[[Path], int]] = None,
        tts_fn: Optional[Callable] = None,
        recorder: Optional[Callable[[Path, int], Path]] = None,
        clock: Callable[[], float] = time.monotonic,
        model_path: str = MELOTTS_MODEL_DEFAULT,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self._is_voice_active = is_voice_active or (lambda: False)
        self.device = device
        self.capture_device = capture_device
        self.throttle_sec = float(throttle_sec)
        self._player = player
        self._tts_fn = tts_fn
        self._recorder = recorder
        self._clock = clock
        self.model_path = model_path
        self._lock = threading.Lock()
        self._last_played_at: float = -1e9
        self._proc: Optional[subprocess.Popen] = None
        self.history: list[dict] = []

    def boss_ref_path(self) -> Path:
        return self.cache_dir / "boss_voice_ref.wav"

    def vox_wav_path(self, kind: str) -> Path:
        return self.cache_dir / f"vox_alarm_{kind}.wav"

    def wav_path(self, kind: str) -> Path:
        """端侧 MeloTTS 离线兜底 WAV 路径。"""
        return self.cache_dir / f"alarm_{kind}.wav"

    def _file_ready(self, p: Path) -> bool:
        try:
            return p.is_file() and p.stat().st_size >= 4096
        except OSError:
            return False

    def is_vox_ready(self, kind: str) -> bool:
        return self._file_ready(self.vox_wav_path(kind))

    def is_ready(self, kind: str) -> bool:
        return self._file_ready(self.vox_wav_path(kind)) or self._file_ready(self.wav_path(kind))

    def any_ready(self) -> bool:
        return any(self.is_ready(k) for k in ALARM_PHRASES)

    def has_boss_clone(self) -> bool:
        meta_p = self.cache_dir / "voice_meta.json"
        if meta_p.is_file():
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                if m.get("engine") == "voxcpm2_cloned" and self.is_vox_ready("tamper"):
                    return True
            except (OSError, ValueError):
                pass
        return self._file_ready(self.boss_ref_path()) and self.is_vox_ready("tamper")

    def voice_status(self) -> dict:
        has_ref = self._file_ready(self.boss_ref_path())
        vox_ok = any(self.is_vox_ready(k) for k in ALARM_PHRASES)
        melo_ok = any(self._file_ready(self.wav_path(k)) for k in ALARM_PHRASES)
        if self.has_boss_clone():
            engine = "voxcpm2_cloned"
            label = "VoxCPM2 店长原声克隆"
        elif vox_ok:
            engine = "voxcpm2_default"
            label = "VoxCPM2 威严声线"
        elif melo_ok:
            engine = "melotts_offline"
            label = "端侧 MeloTTS 离线兜底"
        else:
            engine = "none"
            label = "告警语音未就绪"
        return {
            "engine": engine,
            "label": label,
            "has_boss_ref": has_ref,
            "vox_ready": vox_ok,
            "melo_ready": melo_ok,
        }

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
            rc = proc.wait(timeout=20)
            return int(rc)
        except Exception:
            return -1
        finally:
            with self._lock:
                self._proc = None

    def speak_alarm(self, kind: str, *, allow_live_vox: bool = True, bypass_throttle: bool = False) -> str:
        """非阻塞播报闭店告警：优先官方 VoxCPM2（含店长声纹克隆），失败/断网自动回退端侧 MeloTTS-ZH。"""
        if kind not in ALARM_PHRASES:
            kind = "intrusion"
        if self._is_voice_active():
            self.history.append({"kind": kind, "status": "skipped_voice_active"})
            return "skipped_voice_active"

        vox_wav = self.vox_wav_path(kind)
        melo_wav = self.wav_path(kind)
        has_vox = self._file_ready(vox_wav)
        has_melo = self._file_ready(melo_wav)

        if not has_vox and not has_melo and not allow_live_vox:
            self.history.append({"kind": kind, "status": "not_cached"})
            return "not_cached"

        now = self._clock()
        with self._lock:
            if not bypass_throttle and (now - self._last_played_at) < self.throttle_sec:
                self.history.append({"kind": kind, "status": "throttled"})
                return "throttled"
            self._last_played_at = now

        def _job() -> None:
            chosen: Optional[Path] = None
            tier = "none"
            if has_vox:
                chosen = vox_wav
                tier = "voxcpm2_cloned" if self.has_boss_clone() else "voxcpm2_default"
            elif allow_live_vox:
                try:
                    ref = self.boss_ref_path() if self._file_ready(self.boss_ref_path()) else None
                    chosen = synthesize_voxcpm2_alarm(
                        kind, self.cache_dir, reference_wav=ref, tts_fn=self._tts_fn, timeout=8
                    )
                    tier = "voxcpm2_cloned" if ref is not None else "voxcpm2_default"
                    _write_voice_meta(self.cache_dir, engine=tier, has_boss_ref=ref is not None)
                except Exception:
                    chosen = None
            if chosen is None and has_melo:
                chosen = melo_wav
                tier = "melotts_offline"
            if chosen is None:
                self.history.append({"kind": kind, "tier": "none", "status": "unavailable"})
                return
            fn = self._player or self._play_default
            rc = fn(chosen)
            self.history.append({"kind": kind, "tier": tier, "file": chosen.name, "status": "played" if rc == 0 else f"err:{rc}"})

        threading.Thread(target=_job, name=f"pineakeeper-alarm-{kind}", daemon=True).start()
        return "playing"

    def record_and_clone_boss_voice(self, duration_sec: int = 5) -> dict:
        """录制店长 5 秒原声并立刻调用 VoxCPM2 克隆合成全部闭店告警语音；断网保留样本并提示 MeloTTS 兜底。"""
        if self._is_voice_active():
            return {"ok": False, "error": "O5 语音占用麦克风，请先切入闭店值守或暂停语音"}
        self.stop()
        ref_path = self.boss_ref_path()
        try:
            if self._recorder is not None:
                self._recorder(ref_path, duration_sec)
            else:
                record_boss_voice_sample(ref_path, duration_sec=duration_sec, capture_device=self.capture_device)
        except Exception as exc:
            return {"ok": False, "saved_ref": False, "error": str(exc)}

        try:
            res = clone_all_alarms_with_voxcpm2(self.cache_dir, reference_wav=ref_path, tts_fn=self._tts_fn)
            return {
                "ok": True,
                "saved_ref": True,
                "engine": res["engine"],
                "message": "VoxCPM2 店长原声克隆成功！正在试听效果...",
                "status": self.voice_status(),
            }
        except Exception as exc:
            return {
                "ok": False,
                "saved_ref": True,
                "fallback": "melotts_offline",
                "error": f"原声已存，VoxCPM2 暂不可用（断网已由端侧 MeloTTS 兜底）：{str(exc)[:36]}",
                "status": self.voice_status(),
            }

    def clear_boss_voice(self) -> dict:
        """清除本机私有店长声纹样本与克隆音频（回退至默认声线或端侧 MeloTTS）。"""
        for p in (self.boss_ref_path(), self.vox_wav_path("intrusion"), self.vox_wav_path("tamper"), self.cache_dir / "voice_meta.json"):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        return {"ok": True, "status": self.voice_status()}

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
    ap = argparse.ArgumentParser(description="松果掌柜双层告警语音（VoxCPM2 优先 + 端侧 MeloTTS 兜底）预热工具")
    ap.add_argument("--warm-dir", type=Path, required=True, help="WAV 缓存输出目录")
    ap.add_argument("--force", action="store_true", help="强制重新合成")
    ap.add_argument("--with-vox", action="store_true", help="同时预热官方 VoxCPM2 告警音频")
    ns = ap.parse_args(argv)
    res = warm_alarm_cache(ns.warm_dir, force=ns.force, with_vox=ns.with_vox)
    print("ALARM_TTS_WARM_OK", res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
