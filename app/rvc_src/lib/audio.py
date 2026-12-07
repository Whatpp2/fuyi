"""音频读写（去掉 PyAV 依赖：用 soundfile + scipy 重采样）。"""

import os

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly


def wav2(i, o, format):  # 兼容旧接口：只支持 wav
    audio, sr = sf.read(i, always_2d=False)
    sf.write(o, audio, sr, format=format)


def audio2(i, o, format, sr):  # 兼容旧接口
    audio, sr0 = sf.read(i, always_2d=False)
    sf.write(o, audio, sr)


def _resample(audio: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target:
        return audio
    from math import gcd

    g = gcd(sr, target)
    up, down = target // g, sr // g
    return resample_poly(audio, up, down).astype(np.float32)


def load_audio(file, sr):
    file = os.path.expanduser(str(file).strip().strip('"').strip())
    if not os.path.exists(file):
        raise RuntimeError("音频文件不存在：" + file)
    audio, sr0 = sf.read(file, always_2d=False, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    return _resample(audio, sr0, sr)
