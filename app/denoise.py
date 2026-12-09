# -*- coding: utf-8 -*-
"""对讲变声的降噪：轻/强两档，纯 numpy（noisereduce），不吃 GPU。"""
from __future__ import annotations

import logging

import numpy as np

log = logging.getLogger("fuyi.denoise")

LEVELS = {"off": 0.0, "light": 0.8, "strong": 0.95}


def reduce_noise(audio: np.ndarray, sr: int = 16000, level: str = "light") -> np.ndarray:
    """按档位做谱减降噪；失败就原样返回，不阻断链路。"""
    prop = LEVELS.get(str(level or "light").lower())
    if not prop or audio is None or len(audio) < sr // 4:
        return audio
    try:
        import noisereduce as nr

        out = nr.reduce_noise(
            y=audio.astype(np.float32),
            sr=sr,
            stationary=False,
            prop_decrease=prop,
            n_fft=512,
            hop_length=128,
        )
        peak = float(np.max(np.abs(out))) if len(out) else 0.0
        if peak < 1e-4:
            return audio
        return out.astype(np.float32)
    except Exception as e:  # noqa: BLE001
        log.warning("降噪失败，用原声：%s", e)
        return audio
