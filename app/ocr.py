"""屏幕文字识别：RapidOCR（离线，模型随包安装）。"""
from __future__ import annotations

import numpy as np

_engine = None


def _get():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR

        _engine = RapidOCR()
    return _engine


def _prepare(img: np.ndarray) -> np.ndarray:
    """小区域先放大再识别；大区域先缩小，否则整屏 OCR 要 4~6 秒。

    实测（1920×1080）：原图 6.24 s、缩到 1200 宽约 1.8 s，识别结果基本不变。
    """
    h, w = img.shape[:2]
    if w <= 0 or h <= 0:
        return img
    if w > 1200:  # 大图降采样：字够大，缩小后依然可读，速度×3
        import cv2

        scale = 1200.0 / w
        return cv2.resize(img, (1200, max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    scale = min(3.0, max(1.0, 1500.0 / w))
    if scale <= 1.05:
        return img
    import cv2

    return cv2.resize(
        img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC
    )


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
    img = _prepare(img)
    result, _ = _get()(img)
    if not result:
        # 大留白 / 单行小字容易整张漏检：裁到内容框再试一次
        cropped = _content_crop(img)
        if cropped is not img and cropped.size:
            result, _ = _get()(_prepare(cropped))
    if not result:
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
    return "\n".join(lines)
