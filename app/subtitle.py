"""实时字幕模式：持续录音 + VAD 断句 + 逐句追加到悬浮窗"""

import logging
import time
from collections import deque
from threading import Thread, Event, Lock

import numpy as np
from PySide6.QtCore import QObject, Signal

from . import speech
from .engine import translate_info

log = logging.getLogger(__name__)


class SubtitleRecorder(QObject):
    """实时字幕录音器：持续录音 → VAD 断句 → 转写翻译 → 发信号给界面。

    界面更新必须回到主线程：转写线程只 emit，由 main 用 QueuedConnection
    连接到 SubtitleWindow.append_text。
    """

    segment_ready = Signal(str, str)  # (原文, 译文)

    def __init__(self, cfg: dict, subtitle_window=None):
        """
        Args:
            cfg: 配置字典（包含 audio_source, whisper_model, engine 等）
            subtitle_window: 兼容旧调用（保留但不再由本类直接操作）
        """
        super().__init__()
        self.cfg = cfg
        self.subtitle_window = subtitle_window

        # 录音器
        self.recorder = speech.Recorder()

        # VAD 参数
        self.vad_threshold = 0.015  # 能量阈值（相对于 max=1.0）
        self.vad_silence_frames = 15  # 连续多少个无声帧视为断句（15 × 20ms = 300ms）
        self.min_speech_frames = 25  # 最少多少个有声帧才算有效语音（25 × 20ms = 500ms）

        # 状态
        self._running = False
        self._thread = None
        self._stop_event = Event()
        self._buffer_lock = Lock()
        self._paused = False  # 暂停时不处理（录音继续，恢复即继续）

        # 历史记录（环形缓冲）
        self.history_max = cfg.get("subtitle_history_max", 10)
        self.history = deque(maxlen=self.history_max)

    def set_paused(self, paused: bool):
        """暂停/恢复处理：暂停期间丢弃已采音频，不再断句转写。"""
        self._paused = bool(paused)

    def update_cfg(self, cfg: dict):
        """设置保存后同步；只改历史容量，不动采集线程。"""
        self.cfg = cfg
        try:
            n = int(cfg.get("subtitle_history_max", 10))
        except (TypeError, ValueError):
            n = 10
        n = max(10, min(1000, n))
        with self._buffer_lock:
            if self.history.maxlen != n:
                keep = list(self.history)[-n:]
                self.history = deque(keep, maxlen=n)
            self.history_max = n

    def start(self, source: str = "both"):
        """启动实时字幕
        
        Args:
            source: 音频源 "mic"/"system"/"both"
        """
        if self._running:
            log.warning("SubtitleRecorder 已经在运行")
            return
        self._paused = False
        # 上一轮 stop() 只 join(2s)，慢网时旧线程可能还活着；这里必须确认它退出
        if self._thread is not None and self._thread.is_alive():
            log.info("等待上一轮字幕线程退出…")
            self._stop_event.set()
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                log.error("上一轮字幕线程仍未退出，本次不启动（避免双循环）")
                return False

        log.info(f"启动实时字幕模式，音频源={source}")
        self._stop_event.clear()
        # 先开录音，成功后再置运行态；失败时不能留下 _running=True 的假状态
        try:
            self.recorder.start(source)
        except Exception as e:
            self._running = False
            log.error("启动录音失败：%s", e)
            return False
        self._running = True
        self._thread = Thread(target=self._loop, name="subtitle_loop", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        """停止实时字幕"""
        if not self._running:
            return

        log.info("停止实时字幕模式")
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.recorder.stop()

    @property
    def is_running(self):
        return self._running

    def _loop(self):
        """主循环：每 100ms 取走增量音频，VAD 检测断句，触发转写翻译"""
        frame_ms = 20
        frame_samples = int(16000 * frame_ms / 1000)  # 16kHz × 20ms = 320 samples
        silence_count = 0
        speech_count = 0
        buffer = []

        while not self._stop_event.is_set():
            # 睡眠 100ms，定期取数据
            time.sleep(0.1)

            # 从 recorder 取走增量音频
            audio_chunk = self.recorder.drain()
            if self._paused:
                buffer.clear()
                silence_count = 0
                speech_count = 0
                continue
            if len(audio_chunk) == 0:
                continue

            # 分帧 VAD
            for i in range(0, len(audio_chunk), frame_samples):
                frame = audio_chunk[i : i + frame_samples]
                if len(frame) < frame_samples:
                    # 尾部不足一帧，留给下轮
                    buffer.append(frame)
                    break

                buffer.append(frame)
                if speech_count == 0 and len(buffer) > 50:  # 50×20ms ≈ 1 秒
                    del buffer[:-50]
                energy = np.sqrt(np.mean(frame**2))

                if energy > self.vad_threshold:
                    # 有声帧
                    silence_count = 0
                    speech_count += 1
                else:
                    # 无声帧
                    if speech_count > 0:
                        silence_count += 1

                # 检测断句：连续无声 → 触发转写
                if speech_count >= self.min_speech_frames and silence_count >= self.vad_silence_frames:
                    log.info(f"VAD 断句：有效语音 {speech_count} 帧，沉默 {silence_count} 帧")
                    self._process_segment(np.concatenate(buffer, axis=0))
                    buffer.clear()
                    silence_count = 0
                    speech_count = 0

    def _process_segment(self, audio: np.ndarray):
        """处理一段完整的语音：转写 → 翻译 → 回调"""
        try:
            # 1. Whisper 转写
            text = speech.transcribe(
                audio,
                self.cfg.get("whisper_model", "base"),
                self.cfg.get("device", "auto") or "auto",
            )
            if not text or not text.strip():
                log.debug("转写结果为空，跳过")
                return

            original = text.strip()
            log.info(f"[实时字幕] 原文: {original}")

            # 2. 翻译（translate_info 返回 (译文, 引擎名)，失败时译名为空）
            out, used = translate_info(original, self.cfg)
            if out:
                translated = out
            else:
                log.warning("翻译失败，使用原文")
                translated = original

            log.info(f"[实时字幕] 译文: {translated}")

            # 3. 存入历史
            self.history.append((original, translated))

            # 4. 交给主线程更新界面（不能在工作线程直接动 QWidget）
            self.segment_ready.emit(original, translated)

        except Exception as e:
            log.error(f"[实时字幕] 处理语音段时出错: {e}", exc_info=True)
