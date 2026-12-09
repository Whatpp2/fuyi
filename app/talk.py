# -*- coding: utf-8 -*-
"""对讲变声（中↔英）：说一句话 → 识别 → 翻译 → 合成 → RVC 换音色 → 输出到指定设备。

与「语音翻译」的区别：这里不做长时间录音，而是 VAD 自动断句，一句一句地
「听 → 说」，声音直接送到扬声器或虚拟声卡（VB-CABLE），游戏/微信可当麦克风用。
"""
from __future__ import annotations

import asyncio
import logging
import queue
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal

from . import denoise, engine, speech, voice

log = logging.getLogger("fuyi.talk")

SR = 16000
CHUNK_MS = 40
SILENCE_MS = 700
MIN_SPEECH_MS = 600
MAX_SPEECH_MS = 15000


def _pick_edge(lang: str) -> str:
    return "en-US-AriaNeural" if lang == "en" else "zh-CN-XiaoxiaoNeural"


def _synth_edge(text: str, short_name: str, out: Path, rate: int = 0) -> None:
    import edge_tts

    rate_s = f"{rate:+d}%" if rate else "+0%"

    async def go():
        com = edge_tts.Communicate(text, short_name, rate=rate_s)
        await com.save(str(out))

    asyncio.run(go())


def _play_to(arr: np.ndarray, sr: int, device_name: str = "") -> None:
    import soundcard as sc

    try:
        spk = sc.get_speaker(device_name) if device_name else sc.default_speaker()
        if spk is None:
            return
        spk.play(arr.astype(np.float32), samplerate=sr)
    except Exception as e:  # 输出失败不致命
        log.warning("对讲变声播放失败：%s", e)


class TalkTranslator(QObject):
    status = Signal(str)
    result = Signal(str, str)  # 原文, 译文
    failed = Signal(str)

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = dict(cfg or {})
        self._stream = None
        self._q: "queue.Queue[np.ndarray]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._running = False
        self._buf = np.zeros(0, dtype=np.float32)
        self._lock = threading.Lock()
        self._speech_start: int | None = None
        self._last_voice = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._tick)
        self._rvc_eng = None

    # ---------- 生命周期 ----------
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        import sounddevice as sd

        self._buf = np.zeros(0, dtype=np.float32)
        self._speech_start = None
        self._last_voice = time.time()

        def cb(indata, frames, t, status):
            with self._lock:
                self._buf = np.concatenate([self._buf, indata[:, 0].copy()])
                if len(self._buf) > SR * (MAX_SPEECH_MS / 1000 + 3):
                    self._buf = self._buf[-(SR * MAX_SPEECH_MS // 1000):]

        self._stream = sd.InputStream(
            channels=1, samplerate=SR, dtype="float32", blocksize=int(SR * CHUNK_MS / 1000), callback=cb
        )
        self._stream.start()
        self._running = True
        self._worker = threading.Thread(target=self._work, daemon=True)
        self._worker.start()
        self._timer.start()
        self.status.emit("对讲变声已开：说一句中文，等 2–4 秒听英文")

    def stop(self) -> None:
        self._running = False
        self._timer.stop()
        # 丢掉还没处理的句子，避免关掉之后又冒出一句
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._q.put(np.zeros(0, dtype=np.float32))
        self.status.emit("对讲变声已关")

    # ---------- VAD ----------
    def _tick(self) -> None:
        thr = float(self.cfg.get("talk_vad_rms", 0.012))
        with self._lock:
            buf = self._buf
        if len(buf) < SR * CHUNK_MS // 1000:
            return
        chunk = buf[-(SR * CHUNK_MS // 1000):]
        rms = float(np.sqrt(np.mean(chunk**2)))
        now = time.time()
        if rms > thr:
            self._last_voice = now
            if self._speech_start is None:
                self._speech_start = max(0, len(buf) - SR * CHUNK_MS // 1000)
        elif self._speech_start is not None:
            silence_ms = (now - self._last_voice) * 1000
            if silence_ms >= float(self.cfg.get("talk_silence_ms", SILENCE_MS)):
                seg = buf[self._speech_start : len(buf) - int(SR * silence_ms / 1000)]
                self._speech_start = None
                if len(seg) >= SR * float(self.cfg.get("talk_min_ms", MIN_SPEECH_MS)) / 1000:
                    self._q.put(seg)
                    with self._lock:
                        self._buf = self._buf[-SR:]  # 只留尾巴，避免重复
        if self._speech_start is None and len(buf) > SR * 5:
            with self._lock:
                self._buf = buf[-SR:]

    # ---------- 处理 ----------
    def _work(self) -> None:
        while True:
            seg = self._q.get()
            if seg is None or len(seg) == 0:
                if not self._running:
                    return
                continue
            if not self._running:
                return
            try:
                self._process(seg)
            except Exception as e:
                log.exception("对讲变声处理失败")
                self.failed.emit(f"对讲变声失败：{e}")

    def _process(self, audio: np.ndarray) -> None:
        t0 = time.time()
        if self.cfg.get("talk_denoise", "light") != "off":
            audio = denoise.reduce_noise(audio, 16000, self.cfg.get("talk_denoise", "light"))
        self.status.emit("识别中…")
        text = speech.transcribe(
            audio.astype(np.float32),
            size=self.cfg.get("talk_whisper") or self.cfg.get("whisper_model", "base"),
            device_pref=self.cfg.get("device", "auto"),
        ).strip()
        t_asr = time.time() - t0
        if not text:
            return
        src = "zh" if voice.has_cjk(text) else "en"
        if not self.cfg.get("talk_translate", True):
            out, used, dst = text, "不翻译", src
            t_mt = 0.0
        else:
            want = str(self.cfg.get("talk_target_lang", "auto") or "auto")
            if want in ("zh-CN", "zh"):
                dst = "zh"
            elif want == "en":
                dst = "en"
            else:
                dst = "en" if src == "zh" else "zh"
            self.status.emit(f"翻译中…（{text[:24]}）")
            t_mt0 = time.time()
            out, used = engine.translate_to(text, self.cfg, "en" if dst == "en" else "zh-CN")
            t_mt = time.time() - t_mt0
        self.result.emit(text, out)

        vid = (self.cfg.get("talk_voice_id") or self.cfg.get("voice_id") or "").strip()
        tmp = Path(tempfile.mkdtemp(prefix="fuyi_talk_"))
        self._tmp = tmp
        base = tmp / "base.wav"
        t_tts = time.time()
        made = False
        # 先用本地 Piper（离线、几十毫秒），没有音色再退回云端 edge
        try:
            stem = voice.PIPER_DEFAULT.get("en" if dst == "en" else "zh", "")
            if stem:
                made = voice.piper_synth(out, stem, base)
        except Exception as e:
            log.warning("Piper 合成失败，改用云端：%s", e)
        if not made:
            base = tmp / "base.mp3"
            _synth_edge(out, _pick_edge(dst), base, rate=int(self.cfg.get("speak_rate", 0) or 0))
        t_tts = time.time() - t_tts

        final = tmp / "final.wav"
        import soundfile as sf

        if vid.startswith("rvc:"):
            from .rvc_engine import RvcEngine

            name = vid[4:]
            models = voice.rvc_models_dir()
            pth = next(iter(models.rglob(f"{name}.pth")), None)
            if pth is not None:
                index = next(iter(models.rglob(f"*{name}*.index")), None)
                try:
                    # 引擎只加载一次：每句重载模型会多等 7–11 秒
                    if self._rvc_eng is None:
                        self._rvc_eng = RvcEngine(self.cfg.get("device", "auto"))
                        self._rvc_eng.load(pth, index)
                    arr, sr = self._rvc_eng.convert(base, index, {})
                    sf.write(str(final), arr, sr)
                except Exception as e:
                    log.warning("对讲变声 RVC 失败，退回普通音色：%s", e)
                    final = base
            else:
                final = base
        else:
            final = base

        data, sr = sf.read(str(final), dtype="float32")
        self.status.emit(f"播放中…（{time.time() - t0:.1f}s，{used}）")
        try:
            _play_to(data, sr, self.cfg.get("talk_output_device", "") or "")
        finally:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        log.info(
            "对讲变声：%s → %s，识别 %.2fs / 翻译 %.2fs / 合成 %.2fs，总 %.2fs",
            text[:20],
            out[:20],
            t_asr,
            t_mt,
            t_tts,
            time.time() - t0,
        )
