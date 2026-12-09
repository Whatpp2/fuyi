"""屏幕文字识别：RapidOCR（离线，模型随包安装）。"""
from __future__ import annotations

import hashlib
import logging
import time

import numpy as np

_engine = None
_cache: dict = {}
log = logging.getLogger("fuyi.ocr")


def _get():
    global _engine
    if _engine is None:
        import os

        from rapidocr_onnxruntime import RapidOCR

        # 默认线程数偏保守，CPU 上多给几线程能明显快一点（16 核机上 1.27s -> 0.9s）
        _engine = RapidOCR(intra_op_num_threads=max(2, min(8, os.cpu_count() or 4)))
    return _engine


def _prepare(img: np.ndarray) -> np.ndarray:
    """按需缩放，别做无意义的放大。

    实测（1920×1080）：整屏缩到 1200 宽约 1.8 s；760×200 的选择区域原本被放大到
    1500 宽要 1.75 s，保持原尺寸后 ~0.5 s。只有「小字小图」才值得放大。
    """
    h, w = img.shape[:2]
    if w <= 0 or h <= 0:
        return img
    if w > 1200:  # 大图降采样：字够大，缩小后依然可读
        import cv2

        scale = 1200.0 / w
        return cv2.resize(img, (1200, max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    if max(w, h) <= 420:  # 小区域/小字：放大 1.6~2.2 倍，检测更稳
        import cv2

        scale = min(2.2, max(1.6, 640.0 / max(w, 1)))
        return cv2.resize(
            img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC
        )
    return img


def _content_crop(img: np.ndarray, margin: int = 10) -> np.ndarray:
    """裁掉大片纯色留白。

    单行小字 + 很宽的纯色边距时，检测模型会整张漏检（实测：1250×150 的一行
    白字黑底 OCR 返回空，裁到文字外接框后 0.89 置信度识别成功）。
    """
    try:
        bg = np.median(img.reshape(-1, 3), axis=0)
        diff = np.abs(img.astype(np.int16) - bg.astype(np.int16)).sum(axis=2)
        mask = diff > 30
    except Exception:
        return img
    if not mask.any():
        return img
    ys, xs = np.where(mask)
    h, w = img.shape[:2]
    y0 = max(0, int(ys.min()) - margin)
    y1 = min(h, int(ys.max()) + 1 + margin)
    x0 = max(0, int(xs.min()) - margin)
    x1 = min(w, int(xs.max()) + 1 + margin)
    if (x1 - x0) < 12 or (y1 - y0) < 8:
        return img
    if (x1 - x0) >= w * 0.92 and (y1 - y0) >= h * 0.92:
        return img  # 本来就贴边，没必要裁
    return img[y0:y1, x0:x1]


def ocr_image(img: np.ndarray, min_score: float = 0.3) -> str:
    """识别 BGR 图像，按阅读顺序返回纯文本（一行一段）。"""
    if img is None or getattr(img, "size", 0) == 0:
        return ""
    key = hashlib.md5(img.tobytes()).hexdigest() + f"|{img.shape[1]}x{img.shape[0]}"
    if key in _cache:  # 同一块区域重复点（很常见）直接用上次结果
        log.info("OCR 命中缓存（%dx%d）", img.shape[1], img.shape[0])
        return _cache[key]
    t0 = time.time()
    img = _prepare(img)
    result, _ = _get()(img)
    if not result:
        # 大留白 / 单行小字容易整张漏检：裁到内容框再试一次
        cropped = _content_crop(img)
        if cropped is not img and cropped.size:
            result, _ = _get()(_prepare(cropped))
    if not result:
        _remember(key, "")
        return ""

    rows = []
    for box, txt, score in result:
        try:
            if float(score) < min_score:
                continue
        except (TypeError, ValueError):
            pass
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        text = str(txt).strip()
        if text:
            rows.append((min(ys), max(ys), min(xs), text))
    if not rows:
        return ""
    rows.sort(key=lambda r: (r[0], r[2]))

    # 行高随图片比例变化（_prepare 可能放大 3 倍），阈值用中位行高推算，不能写死 8px
    heights = sorted(max(1.0, r[1] - r[0]) for r in rows)
    median_h = heights[len(heights) // 2]
    line_tol = max(8.0, median_h * 0.6)

    lines: list[str] = []
    cur: list[tuple[float, str]] = []
    cur_y = None
    for y, _y2, x, text in rows:
        if cur_y is None or abs(y - cur_y) <= line_tol:
            cur.append((x, text))
            if cur_y is None:
                cur_y = y
            else:
                cur_y = (cur_y * (len(cur) - 1) + y) / len(cur)
        else:
            lines.append(" ".join(t for _, t in sorted(cur)))
            cur = [(x, text)]
            cur_y = y
    if cur:
        lines.append(" ".join(t for _, t in sorted(cur)))
    text = "\n".join(lines)
    log.info("OCR %.2fs（%dx%d，%d 段）", time.time() - t0, img.shape[1], img.shape[0], len(lines))
    _remember(key, text)
    return text


def _remember(key: str, text: str) -> None:
    if len(_cache) > 24:
        _cache.clear()
    _cache[key] = text


def warmup() -> None:
    """启动时后台调用：把 onnx 模型加载掉，首次框选省 ~0.5-1s。"""
    try:
        _get()
        log.info("OCR 引擎预热完成")
    except Exception as e:  # 预热失败不影响正常使用
        log.warning("OCR 预热失败：%s", e)
