"""硬件探测：决定 RVC / Whisper 用 GPU 还是 CPU，以及线程数。

主流设备覆盖：
  - NVIDIA（CUDA）：RVC 用 fp16 半精度，Whisper 用 ctranslate2 CUDA（需要 cuDNN/cuBLAS）；
  - AMD / Intel 核显：torch 没有 CUDA 时统一回退 CPU（RVC 的 DirectML 路径未启用，容易崩）；
  - 纯 CPU：按核数限制线程，避免把机器占满。
设置里的 device = auto / cpu / cuda 可手动覆盖。
"""
from __future__ import annotations

import os
import threading

_lock = threading.Lock()
_cache: dict | None = None


def _nvidia_smi() -> tuple[str, float]:
    """torch 是 CPU 版时也能从驱动层看到显卡，用来提示用户装 CUDA 版。"""
    try:
        import subprocess

        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            first = out.stdout.strip().splitlines()[0]
            name, _, mem = first.partition(",")
            mb = "".join(ch for ch in mem if ch.isdigit())
            return name.strip(), round(int(mb) / 1024, 1) if mb else 0.0
    except Exception:
        pass
    return "", 0.0


def _torch_probe() -> tuple[bool, str, float]:
    try:
        import torch

        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            vram = torch.cuda.get_device_properties(0).total_memory / 1024**3
            return True, name, round(vram, 1)
    except Exception:
        pass
    return False, "", 0.0


def _ct2_probe() -> int:
    """ctranslate2 的 CUDA 设备数（faster-whisper 的 GPU 后端）。"""
    try:
        import ctranslate2

        return int(ctranslate2.get_cuda_device_count())
    except Exception:
        return 0

def info() -> dict:
    """探测一次并缓存（结果不变，探测会加载 torch，比较慢）。"""
    global _cache
    if _cache is not None:
        return dict(_cache)
    with _lock:
        if _cache is not None:
            return dict(_cache)
        cuda, name, vram = _torch_probe()
        smi_name, smi_vram = ("", 0.0) if cuda else _nvidia_smi()
        data = {
            "cpu_count": os.cpu_count() or 4,
            "cuda": cuda,
            "gpu_name": name,
            "vram_gb": vram,
            "smi_name": smi_name,
            "smi_vram_gb": smi_vram,
            "ct2_cuda": _ct2_probe(),
            "torch_version": _torch_version(),
        }
        _cache = data
        return dict(data)


def _torch_version() -> str:
    try:
        import torch

        return torch.__version__
    except Exception:
        return ""


def _short_gpu(name: str) -> str:
    n = name.strip()
    if n.upper().startswith("NVIDIA "):
        n = n[7:]
    return n


def summary() -> str:
    """给设置界面显示的一行硬件描述。"""
    d = info()
    parts = []
    if d["cuda"]:
        parts.append(f"NVIDIA {_short_gpu(d['gpu_name'])}（{d['vram_gb']} GB，CUDA 可用）")
    elif d["smi_name"]:
        gpu = _short_gpu(d["smi_name"])
        parts.append(
            f"检测到 NVIDIA {gpu}（{d['smi_vram_gb']} GB），"
            "但 torch 是 CPU 版：双击 工具\\启用显卡加速.bat 可启用 GPU"
        )
    else:
        parts.append("未检测到 NVIDIA 显卡，使用 CPU")
    parts.append(f"CPU {d['cpu_count']} 线程")
    if d["cuda"] and d["ct2_cuda"] <= 0:
        parts.append("（Whisper 缺 cuBLAS/cuDNN，语音识别仍用 CPU）")
    return " · ".join(parts)


def setup_cuda_dlls() -> None:
    """ctranslate2 的 CUDA 后端要 cuDNN/cuBLAS 的 DLL：把 pip 装的 nvidia 包目录加入搜索路径。"""
    import os
    import sys
    from pathlib import Path

    try:
        __import__("nvidia")  # 只为确认包存在
    except Exception:
        return
    try:
        root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
        dirs = [p for p in root.glob("*/bin") if p.is_dir()]
        # torch 自带 cudnn/cublas，也一起加进来
        try:
            import torch

            tlib = Path(torch.__file__).parent / "lib"
            if tlib.is_dir():
                dirs.append(tlib)
        except Exception:
            pass
        for d in dirs:
            try:
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
            except Exception:
                pass
    except Exception:
        pass


def resolve(pref: str = "auto") -> str:
    """返回 torch 设备串：cuda:0 / cpu。pref 可强制 cpu。"""
    pref = (pref or "auto").lower()
    if pref == "cpu":
        return "cpu"
    if pref.startswith("cuda"):
        return "cuda:0" if info()["cuda"] else "cpu"
    return "cuda:0" if info()["cuda"] else "cpu"


def allow_half(pref: str = "auto") -> bool:
    """半精度只在 CUDA 上开；显存小于 4 GB 的卡 RVC 容易 OOM，也退回 fp32。"""
    d = info()
    if resolve(pref) != "cuda:0":
        return False
    return d["vram_gb"] >= 4.0


def whisper_device(pref: str = "auto") -> tuple[str, str]:
    """faster-whisper 的 (device, compute_type)。CUDA 不可用时回退 int8 CPU。"""
    setup_cuda_dlls()
    d = info()
    pref = (pref or "auto").lower()
    if pref == "cpu":
        return "cpu", "int8"
    if resolve(pref) == "cuda:0" and d["ct2_cuda"] > 0:
        return "cuda", "float16"
    return "cpu", "int8"


def cpu_threads() -> int:
    """CPU 推理线程数：留一点余量给界面。"""
    n = os.cpu_count() or 4
    return max(2, min(16, n - 1))


def apply_thread_env() -> None:
    """torch 在 CPU 上默认会开满所有核，和界面线程抢；限制一下。"""
    n = str(cpu_threads())
    os.environ.setdefault("OMP_NUM_THREADS", n)
    os.environ.setdefault("MKL_NUM_THREADS", n)
    try:
        import torch

        if not torch.cuda.is_available():
            torch.set_num_threads(int(n))
    except Exception:
        pass
