"""直通变声（实时 RVC 变声）：麦克风 → 分块 RVC → 指定输出设备（虚拟声卡）。

借鉴 w-okada / RVC 实时变声器的做法：不等一句话说完，而是按固定小块持续转换，
用「滑动窗口 + 交叉淡化」保持连贯；推理与播放分两个线程，播放队列有上限，
推理跟不上就丢旧块，保证延迟不无限增长。

与「对讲变声（翻译）」的区别：这里不做 Whisper / 翻译 / TTS，只改音色，
链路短、延迟低（GPU 约 1–1.6 秒，CPU 更慢），适合游戏/语音里实时说话。
"""
from __future__ import annotations

import logging
import queue
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("fuyi.direct")

MIC_SR = 16000  # ContentVec 需要 16 kHz
FADE = 0.05     # 块之间交叉淡化，避免爆音


def find_virtual_mic() -> str:
    """找 VB-CABLE 的输入端点（对端会把它的 Output 当麦克风）。"""
    try:
        import soundcard as sc

        for spk in sc.all_speakers():
            name = spk.name or ""
            if "CABLE" in name.upper() and "INPUT" in name.upper():
                return name
    except Exception:
        pass
    return ""


def _load_engine():
    from .rvc_engine import RvcEngine

    return RvcEngine


def _resolve_input_device(name: str):
    """按名字找输入设备，返回 sounddevice 的整数索引。

    同一支麦克风在 MME / DirectSound / WASAPI 下会有同名条目，
    直接传名字会报 "Multiple input devices found"，所以这里自己挑：
    优先 WASAPI（延迟低、独占少），其次第一个匹配项。
    """
    if not name:
        return None
    try:
        import sounddevice as sd

        wanted = str(name).strip().lower()
        cands = []
        for idx, info in enumerate(sd.query_devices()):
            if int(info.get("max_input_channels", 0)) <= 0:
                continue
            dev_name = str(info.get("name", ""))
            if wanted == dev_name.strip().lower() or wanted in dev_name.lower():
                api = sd.query_hostapis(info["hostapi"])["name"]
                cands.append((0 if "WASAPI" in api else 1, idx, dev_name, api))
        if not cands:
            return None
        cands.sort()
        log.info("麦克风解析：%s → [%s] %s（%s）", name, cands[0][1], cands[0][2], cands[0][3])
        return cands[0][1]
    except Exception as e:  # noqa: BLE001
        log.warning("解析麦克风失败（改用系统默认）：%s", e)
        return None


class RealtimeChanger:
    """麦克风直通变声。start() 后持续工作，stop() 立即停。"""

    def __init__(self, cfg: dict, on_status=None, on_error=None):
        self.cfg = dict(cfg)
        self.on_status = on_status or (lambda s: None)
        self.on_error = on_error or (lambda s: None)
        self._running = False
        self._buf = np.zeros(0, dtype=np.float32)
        self._buf_lock = threading.Lock()
        self._out_q: queue.Queue = queue.Queue(maxsize=2)
        self._stream = None
        self._threads: list[threading.Thread] = []
        self._tmp: Path | None = None
        self._engine = None
        self._model: tuple[Path, Path | None] | None = None
        self._dropped = 0
        self._chunks = 0
        self._params = self._build_params(self.cfg)

    @staticmethod
    def _build_params(cfg: dict) -> dict:
        return {
            "f0_up_key": int(cfg.get("dc_f0_key", cfg.get("rvc_f0_key", 0))),
            "f0_method": cfg.get("dc_f0_method", cfg.get("rvc_f0_method", "harvest")),
            "index_rate": float(cfg.get("dc_index_rate", cfg.get("rvc_index_rate", 0.75))),
            "protect": float(cfg.get("dc_protect", cfg.get("rvc_protect", 0.33))),
            "rms_mix_rate": float(cfg.get("dc_rms_mix", cfg.get("rvc_rms_mix", 1.0))),
        }

    def reload(self, cfg: dict) -> dict:
        """设置里改完参数后热更新：正在变声时立即用新值。

        返回 {"voice_changed": bool, "method_changed": bool} 供调用方决定要不要重启。
        """
        old = self._params
        old_voice = str(self.cfg.get("talk_voice_id") or "")
        self.cfg = dict(cfg)
        self._params = self._build_params(self.cfg)
        return {
            "voice_changed": old_voice != str(self.cfg.get("talk_voice_id") or ""),
            "method_changed": old.get("f0_method") != self._params.get("f0_method"),
        }

    # ---------- 起停 ----------
    def start(self) -> None:
        if self._running:
            return
        self._model = self._resolve_model()
        if self._model is None:
            raise RuntimeError("还没有可用的 RVC 音色：先在 设置 → RVC 变声 里导入或选择")
        self._open_engine()
        self._running = True
        self._dropped = 0
        self._chunks = 0
        self._start_capture()
        self._threads = [
            threading.Thread(target=self._infer_loop, name="fuyi-direct-infer", daemon=True),
            threading.Thread(target=self._play_loop, name="fuyi-direct-play", daemon=True),
        ]
        for t in self._threads:
            t.start()
        self.on_status("直通变声已开：说话即变声（延迟约 1–2 秒）")

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None
        self._sys_thread = None
        with self._buf_lock:
            self._buf = np.zeros(0, dtype=np.float32)
        try:
            while True:
                self._out_q.get_nowait()
        except queue.Empty:
            pass
        for t in self._threads:
            t.join(timeout=2.5)
        self._threads = []
        self.on_status("直通变声已关")

    def stats(self) -> str:
        return f"块 {self._chunks}，丢 {self._dropped}"

    # ---------- 内部 ----------
    def _resolve_model(self) -> tuple[Path, Path | None] | None:
        from . import voice

        models = voice.rvc_models_dir()

        def pick(stem: str):
            d = models / stem
            cands = sorted(d.glob("*.pth")) if d.is_dir() else []
            if not cands:
                return None
            pth = cands[0]
            idx = next(iter(sorted(pth.parent.glob("*.index"))), None)
            return pth, idx

        vid = (self.cfg.get("talk_voice_id") or "").strip()
        stem = vid[4:] if vid.startswith("rvc:") else vid
        if stem:
            found = pick(stem)
            if found:
                return found
        for v in voice.list_rvc_voices():
            found = pick(v.vid[4:])
            if found:
                return found
        return None

    def _open_engine(self) -> None:
        from .rvc_engine import shared_engine

        self._engine = shared_engine(self.cfg.get("device", "auto"))
        pth, idx = self._model
        self.on_status("正在加载 RVC 模型…")
        self._engine.load(pth, idx)

    def _append(self, mono: np.ndarray) -> None:
        if not self._running:
            return
        with self._buf_lock:
            self._buf = np.concatenate([self._buf, mono.astype(np.float32)])
            if self._buf.size > MIC_SR * 6:  # 上限 6 秒，防止卡住后内存涨
                self._buf = self._buf[-MIC_SR * 3:]

    def _start_capture(self) -> None:
        """声音来源：麦克风 / 系统声音（回环）/ 两者叠加。"""
        import sounddevice as sd

        source = (self.cfg.get("direct_source") or "mic").lower()
        self._sys_thread = None
        if source in ("mic", "both"):
            dev = _resolve_input_device(self.cfg.get("talk_mic_device") or "")
            # 很多声卡不接受 16 kHz（PortAudio: Invalid sample rate），用设备默认采样率开流，
            # 回调里重采样到 16 kHz 再交给 ContentVec。
            try:
                info = sd.query_devices(dev) if dev is not None else sd.query_devices(kind="input")
                in_sr = int(round(float(info.get("default_samplerate") or 48000)))
            except Exception:  # noqa: BLE001
                in_sr = 48000

            def cb(indata, frames, time_info, status):  # noqa: ANN001
                data = np.asarray(indata, dtype=np.float32).reshape(-1)
                if data.size and in_sr != MIC_SR:
                    n = max(1, int(round(data.size * MIC_SR / in_sr)))
                    data = np.interp(
                        np.linspace(0.0, data.size - 1, n), np.arange(data.size), data
                    ).astype(np.float32)
                self._append(data)

            self._stream = sd.InputStream(
                samplerate=in_sr,
                channels=1,
                callback=cb,
                blocksize=max(160, int(in_sr * 0.05)),
                device=dev,
                dtype="float32",
            )
            self._stream.start()
            log.info("麦克风流已开：%s Hz（内部重采样到 %s Hz）", in_sr, MIC_SR)
        if source in ("system", "both"):
            self._sys_thread = threading.Thread(target=self._sys_loop, name="fuyi-direct-sys", daemon=True)
            self._sys_thread.start()

    def _sys_loop(self) -> None:
        """系统声音回环：把电脑正在放的声音也变声（游戏/视频里的语音）。"""
        try:
            import soundcard as sc

            speaker = sc.default_speaker()
            with speaker.recorder(samplerate=MIC_SR, channels=1, blocksize=800) as rec:
                while self._running:
                    data = rec.record(numframes=800)
                    if data is None or not len(data):
                        continue
                    self._append(np.asarray(data, dtype=np.float32).reshape(-1))
        except Exception as e:
            log.warning("系统声音回环打不开：%s", e)

    def _infer_loop(self) -> None:
        import soundfile as sf

        win_s = float(self.cfg.get("dc_window_ms", 900)) / 1000.0
        hop_s = float(self.cfg.get("dc_hop_ms", 450)) / 1000.0
        params = dict(self._params)
        fd = tempfile.NamedTemporaryFile(prefix="fuyi_direct_", suffix=".wav", delete=False)
        path = Path(fd.name)
        fd.close()
        self._tmp = path
        win_n = int(MIC_SR * win_s)
        hop_n = int(MIC_SR * hop_s)
        prev_tail = np.zeros(0, dtype=np.float32)
        try:
            while self._running:
                params = dict(self._params)
                win_s = float(self.cfg.get("dc_window_ms", 900)) / 1000.0
                hop_s = float(self.cfg.get("dc_hop_ms", 450)) / 1000.0
                win_n = max(160, int(MIC_SR * win_s))
                hop_n = max(80, int(MIC_SR * hop_s))
                with self._buf_lock:
                    buf = self._buf
                if buf.size < win_n:
                    time.sleep(0.05)
                    continue
                window = buf[-win_n:].copy()
                gate = float(self.cfg.get("dc_gate_rms", 0.006))
                if gate > 0 and float(np.sqrt(np.mean(window ** 2))) < gate:
                    prev_tail = np.zeros(0, dtype=np.float32)  # 静音块不送 RVC，省算力也避免底噪被放大
                    continue
                with self._buf_lock:
                    # 只前移 hop_n，剩下的留给下一块（滑动窗口）
                    self._buf = self._buf[-(win_n - hop_n):] if self._buf.size > win_n else self._buf[-hop_n:]
                t0 = time.time()
                try:
                    sf.write(str(path), window, MIC_SR)
                    audio, sr = self._engine.convert(path, self._model[1] if self._model else None, params)
                except Exception as e:  # 单块失败不中断整条链路
                    log.warning("直通变声单块失败：%s", e)
                    prev_tail = np.zeros(0, dtype=np.float32)
                    continue
                infer = time.time() - t0
                tail = audio[-int(sr * hop_s):] if audio.size > int(sr * hop_s) else audio
                if prev_tail.size and int(sr * FADE) > 0:
                    n = min(int(sr * FADE), prev_tail.size, tail.size)
                    ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
                    tail = tail.copy()
                    tail[:n] = prev_tail[-n:] * (1 - ramp) + tail[:n] * ramp
                prev_tail = tail.copy()
                self._chunks += 1
                try:
                    self._out_q.put_nowait((tail, sr))
                except queue.Full:
                    try:
                        self._out_q.get_nowait()  # 丢掉最旧的一块，保延迟
                    except queue.Empty:
                        pass
                    self._dropped += 1
                    try:
                        self._out_q.put_nowait((tail, sr))
                    except queue.Full:
                        pass
                if self._chunks % 20 == 0:
                    log.info("直通变声：%s，单块推理 %.2fs", self.stats(), infer)
        finally:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass

    def _play_loop(self) -> None:
        import soundcard as sc

        name = (self.cfg.get("talk_output_device") or "").strip()
        spk = None
        try:
            spk = sc.get_speaker(name) if name else sc.default_speaker()
        except Exception as e:
            log.warning("直通变声找不到输出设备 %r：%s", name, e)
            try:
                spk = sc.default_speaker()
            except Exception:
                spk = None
        if spk is None:
            self.on_error("直通变声：找不到输出设备")
            self._running = False
            return
        while self._running:
            try:
                arr, sr = self._out_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                spk.play(arr.astype(np.float32), samplerate=int(sr))
            except Exception as e:
                log.warning("直通变声播放失败：%s", e)
                time.sleep(0.05)
