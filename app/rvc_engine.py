"""RVC 变声：把 TTS 合成出来的声音转成目标音色（本地 CPU 推理，慢，但离线、效果好）。

依赖（已随项目 vendored）：app/rvc_src（RVC 推理代码，MIT）、torch(cpu)、faiss、pyworld、
librosa、transformers + models/contentvec（ContentVec 768 维内容特征，361 MB）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
import traceback
from pathlib import Path

import numpy as np

log = logging.getLogger("fuyi.rvc")

DEFAULT_PARAMS = {
    "f0_up_key": 0,        # 变调，半音；男声→女声常用 +12
    "f0_method": "harvest",  # harvest / crepe；pm 需要 parselmouth
    "index_rate": 0.75,    # 检索比例：越高越像目标音色，但可能带杂音
    "protect": 0.33,       # 音色保护：防止气声/齿音被改坏
    "rms_mix_rate": 1.0,   # 响度混合：1=保留原响度包络
    "filter_radius": 3,    # 音高中值滤波半径，越大越平滑
    "resample_sr": 0,      # 0=保持模型采样率
}


def _lib_dir() -> Path:
    return Path(__file__).resolve().parent / "rvc_src"


def contentvec_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "models" / "contentvec"


def appdata_contentvec_dir() -> Path:
    base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    return base / "Fuyi" / "models" / "contentvec"


def find_contentvec() -> Path | None:
    """先找项目自带（开发机），再找用户目录（安装版首次自动下载到这里）。"""
    for d in (contentvec_dir(), appdata_contentvec_dir()):
        if (d / "pytorch_model.bin").exists():
            return d
    return None


def ensure_contentvec(progress=None) -> Path:
    """没有 ContentVec 就下载到 %APPDATA%\\Fuyi\\models\\contentvec（约 361 MB）。"""
    found = find_contentvec()
    if found is not None:
        return found
    dst = appdata_contentvec_dir()
    dst.mkdir(parents=True, exist_ok=True)
    if progress:
        progress("首次使用 RVC：正在下载 ContentVec（361 MB，约 2 分钟）…")
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    # pythonw 下 sys.stderr 是 None，hf 的 tqdm 进度条会直接崩；关掉进度条
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    from huggingface_hub import snapshot_download

    snapshot_download(
        "lengyue233/content-vec-best",
        local_dir=str(dst),
        allow_patterns=["config.json", "pytorch_model.bin"],
    )
    if not (dst / "pytorch_model.bin").exists():
        raise RuntimeError("ContentVec 下载失败，请检查网络后重试")
    if progress:
        progress("ContentVec 下载完成，开始变声")
    return dst


def _ascii_copy(path: Path) -> Path:
    """faiss 的 C 层只认 ANSI 路径；用户名含中文时读 .index 会报 No such file。

    复制到 %PROGRAMDATA%\\Fuyi\\ascii（只复制一次），返回可用的 ASCII 路径。
    """
    path = Path(path)
    if str(path).isascii():
        return path
    import hashlib

    base = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Fuyi" / "ascii"
    base.mkdir(parents=True, exist_ok=True)
    digest = hashlib.md5(str(path).encode("utf-8")).hexdigest()[:10]
    dst = base / f"{digest}_{path.name}"
    if not dst.exists() or dst.stat().st_size != path.stat().st_size:
        import shutil

        shutil.copyfile(path, dst)
    return dst


_LOAD_LOCK = threading.Lock()   # 同一时刻只允许一个线程加载模型（避免 import / 显存竞争）
_SHARED: "RvcEngine | None" = None
_SHARED_LOCK = threading.Lock()


def shared_engine(device: str = "auto") -> "RvcEngine":
    """进程内共用同一个 RvcEngine：朗读、直通变声、预热都复用它，避免重复加载。"""
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None or _SHARED.pref != device:
            _SHARED = RvcEngine(device)
        return _SHARED


class RvcEngine:
    """加载一个 RVC .pth（+ 可选 .index）并做音频转换。"""

    def __init__(self, device: str = "auto"):
        from . import hardware

        self.pref = device
        self.device = hardware.resolve(device)
        self.is_half = hardware.allow_half(device)
        self._lock = threading.Lock()
        self._vc = None
        self._loaded: tuple[str, str] | None = None
        self._lib_dir = _lib_dir()
        cv = find_contentvec()
        if cv is not None:
            os.environ.setdefault("FUYI_CONTENTVEC", str(cv))
        self.last_error = ""
        self.load_seconds = 0.0
        hardware.apply_thread_env()

    def available(self) -> bool:
        return (_lib_dir() / "modules" / "vc" / "modules.py").exists()

    def load(self, pth: Path, index: Path | None = None) -> None:
        cv = ensure_contentvec(progress=lambda m: log.info("%s", m))
        os.environ["FUYI_CONTENTVEC"] = str(cv)
        key = (str(pth), str(index or ""))
        if self._loaded == key and self._vc is not None:
            return
        with _LOAD_LOCK:
            if self._loaded == key and self._vc is not None:  # 等锁期间别人已经加载好了
                return
            from rvc_src.configs.config import Config
            from rvc_src.modules.vc.modules import VC

            cfg = Config(str(self._lib_dir), self.device)
            if not self.is_half:
                cfg.is_half = False  # 显存 < 4 GB 的卡用 fp32，避免半精度 OOM
            vc = VC(str(self._lib_dir), cfg)
            t0 = time.time()
            vc.get_vc(str(pth), "v2")
            self._vc = vc
            self._loaded = key
            self.last_error = ""
            self.load_seconds = round(time.time() - t0, 3)
        self._warmup()

    def _warmup(self) -> None:
        """加载后先跑一小段，把 CUDA kernel / 中间模型全部预热到位。

        不做预热的话，第一句朗读会额外多 1–2 秒（cudnn 初始化、f0 模型首次分配显存），
        听起来像「第一句总是特别慢」。
        """
        import tempfile

        import soundfile as sf

        sr = int(getattr(self._vc, "tgt_sr", 40000) or 40000)
        t = np.arange(int(sr * 0.5), dtype=np.float32) / sr
        tone = (0.1 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
        f = Path(tempfile.mkstemp(suffix=".wav")[1])
        try:
            sf.write(str(f), tone, sr)
            t0 = time.time()
            self.convert(f, None, {"f0_method": "harvest", "f0_up_key": 0})
            log.info("RVC 预热完成（%.2fs，设备 %s）", time.time() - t0, self.device)
        except Exception as e:  # 预热失败不影响正常使用
            log.warning("RVC 预热失败：%s", e)
        finally:
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass

    def convert(
        self,
        wav_path: Path,
        index: Path | None = None,
        params: dict | None = None,
    ) -> tuple[np.ndarray, int]:
        """返回 (float32 单声道 [-1,1], 采样率)。"""
        p = dict(DEFAULT_PARAMS)
        for k, v in (params or {}).items():
            if k in p:
                p[k] = v
        if self._vc is None:
            raise RuntimeError("没有加载 RVC 模型")
        index_path = _ascii_copy(index) if index else None
        with self._lock:
            res = self._vc.vc_single(
                sid=0,
                input_audio_path=str(wav_path),
                f0_up_key=int(p["f0_up_key"]),
                f0_file="",
                f0_method=str(p["f0_method"]),
                file_index=str(index_path or ""),
                file_index2="",
                index_rate=float(p["index_rate"]),
                filter_radius=int(p["filter_radius"]),
                resample_sr=int(p["resample_sr"]),
                rms_mix_rate=float(p["rms_mix_rate"]),
                protect=float(p["protect"]),
            )
        if isinstance(res, tuple):  # 出错时 vc_single 返回 (错误信息, (None, None))
            msg = str(res[0]).strip().splitlines()[-1] if res[0] else "未知错误"
            raise RuntimeError(f"RVC 转换失败：{msg}")
        audio = np.asarray(res, dtype=np.float32)
        if audio.ndim > 1:
            audio = audio.reshape(-1)
        peak = float(np.abs(audio).max()) if audio.size else 0.0
        if peak > 1.5:  # RVC 输出是 int16 量级
            audio = audio / 32768.0
        audio = np.clip(audio, -1.0, 1.0)
        return audio, int(self._vc.tgt_sr)


def scan_models(models_dir: Path) -> list[dict]:
    """扫描 <models_dir>/<名字>/*.pth（搭配同名 .index）。"""
    out: list[dict] = []
    if not models_dir.is_dir():
        return out
    for pth in sorted(models_dir.rglob("*.pth")):
        idx = next(iter(sorted(pth.parent.glob("*.index"))), None)
        out.append({"name": pth.stem, "pth": pth, "index": idx})
    return out


def format_error(e: BaseException) -> str:
    return "".join(traceback.format_exception_only(type(e), e)).strip()
