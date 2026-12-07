"""语音输入：麦克风 / 系统声音（回环）录音 + 本地 Whisper 转写。"""
from __future__ import annotations

import logging
import os
import threading
import time

import numpy as np

SAMPLE_RATE = 16000
_models: dict[str, object] = {}
_lock = threading.Lock()
log = logging.getLogger("fuyi.speech")


def _model_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    p = os.path.join(base, "Fuyi", "models")
    os.makedirs(p, exist_ok=True)
    return p


_MODEL_BYTES = {"tiny": 39e6, "base": 74e6, "small": 484e6, "medium": 1.5e9}


def model_ready(size: str = "base") -> bool:
    """模型是否已经完整下载（用于在首次使用时给出下载提示）。"""
    d = os.path.join(_model_dir(), f"models--Systran--faster-whisper-{size}")
    if not os.path.isdir(d):
        return False
    need = _MODEL_BYTES.get(size, 74e6)
    try:
        total = 0
        for root, _dirs, files in os.walk(d):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total >= need * 0.95
    except Exception:
        return False


def _get_model(size: str = "base", device_pref: str = "auto"):
    key = f"{size}|{device_pref}"
    with _lock:
        if key not in _models:
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            from faster_whisper import WhisperModel

            from . import hardware

            dev, ctype = hardware.whisper_device(device_pref)
            log.info("加载 Whisper 模型 %s（%s/%s）…", size, dev, ctype)
            try:
                model = WhisperModel(
                    size,
                    device=dev,
                    compute_type=ctype,
                    download_root=_model_dir(),
                    cpu_threads=hardware.cpu_threads() if dev == "cpu" else 0,
                )
            except Exception as e:
                # 显卡缺 cuBLAS/cuDNN 时 ctranslate2 会直接报错：退回 CPU int8
                log.warning("Whisper GPU 初始化失败（%s），改用 CPU：%s", dev, e)
                model = WhisperModel(
                    size,
                    device="cpu",
                    compute_type="int8",
                    download_root=_model_dir(),
                    cpu_threads=hardware.cpu_threads(),
                )
            _models[key] = model
        return _models[key]


class Recorder:
    """一次录音，stop() 返回 16k 单声道 float32。

    source: mic（话筒）/ system（系统声音·扬声器回环）/ both（两路一起）
    """

    def __init__(self):
        self.recording = False
        self.source = "both"
        self.warnings: list[str] = []
        self._mic_frames: list[np.ndarray] = []
        self._sys_frames: list[np.ndarray] = []
        self._mic_stream = None
        self._sys_thread: threading.Thread | None = None
        self._mic_ok = False
        self._sys_ok = False
        self._sys_error = ""
        self._mic_t0: float | None = None
        self._sys_t0: float | None = None
        self._mlock = threading.Lock()

    @staticmethod
    def _concat(items) -> np.ndarray:
        """把 (时间戳, 数组) 列表拼成一维 float32（兼容旧的纯数组）。"""
        if not items:
            return np.zeros(0, dtype=np.float32)
        arrs = []
        for it in items:
            a = it[1] if isinstance(it, tuple) else it
            if a is None:
                continue
            a = np.asarray(a, dtype=np.float32).reshape(-1)
            if a.size:
                arrs.append(a)
        if not arrs:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(arrs, axis=0).astype(np.float32)

    def drain(self) -> np.ndarray:
        """取走当前累积的音频帧并清空缓冲（实时字幕模式用）。

        两路都有数据时按每帧的时间戳对齐：晚开始的一路前面补静音，
        取重叠区间相加；不再用「截到短的那一路」的方式（会持续丢话筒音频）。

        Returns:
            16kHz 单声道 float32 数组；无数据时返回空数组
        """
        with self._mlock:
            mic = list(self._mic_frames)
            sys = list(self._sys_frames)
            self._mic_frames.clear()
            self._sys_frames.clear()

        if not mic and not sys:
            return np.array([], dtype="float32")

        if mic and sys:
            mic = [(it if isinstance(it, tuple) else (0.0, it)) for it in mic]
            sys = [(it if isinstance(it, tuple) else (0.0, it)) for it in sys]
            t0 = min(mic[0][0], sys[0][0])
            total = 0
            for t, a in mic + sys:
                total = max(total, int(round((t - t0) * SAMPLE_RATE)) + a.size)
            m = np.zeros(total, dtype=np.float32)
            s = np.zeros(total, dtype=np.float32)
            for t, a in mic:
                i = max(0, int(round((t - t0) * SAMPLE_RATE)))
                m[i : i + a.size] += a.reshape(-1)
            for t, a in sys:
                i = max(0, int(round((t - t0) * SAMPLE_RATE)))
                s[i : i + a.size] += a.reshape(-1)
            return np.clip(m * 0.6 + s * 0.6, -1.0, 1.0).astype("float32")

        return self._concat(mic or sys)

    # ---------- 开始 ----------
    def start(self, source: str = "both"):
        if self.recording:
            return
        self.source = source
        self.warnings = []
        self._mic_frames = []
        self._sys_frames = []
        self._mic_ok = False
        self._sys_ok = False
        self._sys_error = ""
        self._mic_t0 = None
        self._sys_t0 = None
        self.recording = True

        try:
            # 先开系统声音：回环设备初始化比麦克风慢，先开能减少两路的时间差
            if source in ("system", "both"):
                self._start_sys()
                if not self._sys_ok:
                    self.warnings.append(f"系统声音打不开：{self._sys_error}")
                    if source == "system":
                        raise RuntimeError(self._sys_error or "系统声音打不开")

            if source in ("mic", "both"):
                try:
                    self._start_mic()
                    self._mic_ok = True
                except Exception as e:
                    self.warnings.append(f"麦克风打不开：{e}")
                    if source == "mic":
                        raise

            if not (self._mic_ok or self._sys_ok):
                raise RuntimeError("；".join(self.warnings) or "没有可用的录音设备")
        except Exception:
            # 关键：失败后必须复位，否则下一次按热键会走到「结束录音」分支
            self._cleanup()
            self.recording = False
            raise

    def _start_mic(self):
        import sounddevice as sd

        def cb(indata, frames, t, status):
            with self._mlock:
                if not self.recording:
                    return
                now = time.monotonic()
                if self._mic_t0 is None:
                    self._mic_t0 = now
                self._mic_frames.append((now, indata.copy()))

        self._mic_stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=cb
        )
        self._mic_stream.start()

    def _start_sys(self):
        def work():
            try:
                import soundcard as sc

                spk = sc.default_speaker()
                if spk is None:
                    raise RuntimeError("没有默认扬声器，无法录制系统声音")
                loop = sc.get_microphone(id=str(spk.name), include_loopback=True)
                if loop is None:
                    raise RuntimeError(f"扬声器「{spk.name}」不支持回环录音")
                with loop.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
                    self._sys_ok = True
                    while self.recording:
                        data = rec.record(numframes=SAMPLE_RATE // 4)
                        arr = np.asarray(data, dtype=np.float32).reshape(-1)
                        if arr.size:
                            now = time.monotonic()
                            if self._sys_t0 is None:
                                self._sys_t0 = now
                            self._sys_frames.append((now, arr))
            except Exception as e:
                self._sys_error = str(e)
                self._sys_ok = False

        self._sys_thread = threading.Thread(target=work, daemon=True)
        self._sys_thread.start()
        # 慢设备（蓝牙、虚拟声卡）最多等 3 秒
        for _ in range(60):
            if self._sys_ok or self._sys_error:
                break
            time.sleep(0.05)

    # ---------- 结束 ----------
    def _cleanup(self):
        self.recording = False
        if self._mic_stream is not None:
            try:
                self._mic_stream.stop()
                self._mic_stream.close()
            except Exception:
                pass
            finally:
                self._mic_stream = None
        if self._sys_thread is not None:
            self._sys_thread.join(timeout=4.0)
            if self._sys_thread.is_alive():
                log.warning("系统声音录制线程未在 4 秒内结束")
            self._sys_thread = None

    def stop(self) -> np.ndarray:
        if not self.recording and not self._mic_frames and not self._sys_frames:
            return np.zeros(0, dtype=np.float32)
        mic_t0 = self._mic_t0
        sys_t0 = self._sys_t0
        self._cleanup()

        with self._mlock:
            mic = self._concat(self._mic_frames)
        sys_audio = self._concat(self._sys_frames)

        if mic.size and sys_audio.size:
            # 两路启动时间不同：把晚开始的一路前面补静音，保证同一句话对齐
            if mic_t0 and sys_t0:
                off = int(round((sys_t0 - mic_t0) * SAMPLE_RATE))
                if off > 0:
                    sys_audio = np.pad(sys_audio, (off, 0))
                elif off < 0:
                    mic = np.pad(mic, (-off, 0))
            n = max(mic.size, sys_audio.size)
            a = np.zeros(n, dtype=np.float32)
            b = np.zeros(n, dtype=np.float32)
            a[: mic.size] = mic
            b[: sys_audio.size] = sys_audio
            return np.clip(a * 0.65 + b * 0.65, -1.0, 1.0).astype(np.float32)
        if mic.size:
            return mic.astype(np.float32)
        return sys_audio.astype(np.float32)


def transcribe(audio: np.ndarray, size: str = "base", device_pref: str = "auto") -> str:
    if audio is None or audio.size < SAMPLE_RATE // 4:
        return ""
    m = _get_model(size, device_pref)
    segments, _info = m.transcribe(audio, language=None, beam_size=1, vad_filter=True)
    return "".join(s.text for s in segments).strip()
