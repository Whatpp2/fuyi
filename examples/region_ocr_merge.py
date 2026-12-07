"""区域截屏 + OCR + 「同一行碎片合并成段落」核心实现

为什么需要合并：OCR 检测模型对「一行长文本」经常切出好几个框（标点、空格、换行、
字体粗细变化都会断开），还原成完整句子才能交给翻译。做法是按 y 轴聚类 + 行内按 x 排序，
再把同一行的碎片拼起来（中文不加空格，英文按字距判断是否补空格）。

本文件不依赖 PySide6，可直接跑：python region_ocr_merge.py
（会自己生成一张「带裂缝」的英文截图来演示合并效果）
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass

import numpy as np

# ----------------------------------------------------------------------------
# 1) 区域截屏：只要一个矩形，用 mss（跨屏、快）；也可以换成 QScreen.grabWindow
# ----------------------------------------------------------------------------
def grab_region(rect: tuple[int, int, int, int]) -> np.ndarray:
    """抓屏幕一块区域，返回 BGR 的 np.ndarray。rect = (left, top, w, h)，物理像素。"""
    import mss

    left, top, w, h = rect
    with mss.mss() as sct:
        shot = sct.grab({"left": left, "top": top, "width": w, "height": h})
    # mss 给的是 BGRA，丢掉 alpha 就是 OpenCV/RapidOCR 要的 BGR
    return np.asarray(shot)[:, :, :3].copy()


# ----------------------------------------------------------------------------
# 2) OCR：RapidOCR（onnxruntime，离线、免 key）。也可以换 PaddleOCR 或
#    Windows.Media.Ocr（winrt），接口保持「返回 (box, text, score)」即可。
# ----------------------------------------------------------------------------
@dataclass
class OcrWord:
    text: str
    score: float
    box: list[tuple[float, float]]  # 四个角点

    @property
    def cy(self) -> float:
        return sum(p[1] for p in self.box) / 4

    @property
    def cx(self) -> float:
        return sum(p[0] for p in self.box) / 4

    @property
    def height(self) -> float:
        ys = [p[1] for p in self.box]
        return max(ys) - min(ys)

    @property
    def x0(self) -> float:
        return min(p[0] for p in self.box)

    @property
    def x1(self) -> float:
        return max(p[0] for p in self.box)


_OCR = None


def ocr_words(img_bgr: np.ndarray, min_score: float = 0.3) -> list[OcrWord]:
    """做一次 OCR，返回所有文本框（不做行合并）。"""
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR = RapidOCR()
    result, _ = _OCR(img_bgr)
    out: list[OcrWord] = []
    for box, text, score in result or []:
        if float(score) < min_score or not text.strip():
            continue
        out.append(OcrWord(text.strip(), float(score), [tuple(p) for p in box]))
    return out


# ----------------------------------------------------------------------------
# 3) 行合并：按 y 聚类，同一行按 x 排序后拼接
# ----------------------------------------------------------------------------
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_NO_SPACE_BEFORE = set(".,;:!?)]}%'\"…，。！？；：）」』】")


def _needs_space(prev_text: str, next_text: str) -> bool:
    """拉丁字母/数字相接要补空格；中文、标点相接不补。"""
    a, b = prev_text[-1:], next_text[:1]
    if not a or not b:
        return False
    if _CJK.search(a) or _CJK.search(b):
        return False
    if b in _NO_SPACE_BEFORE or a in "([{":
        return False
    return a.isalnum() and b.isalnum()


def _join_fragments(frags: list[OcrWord]) -> str:
    """同一行的碎片拼成一句话：中文直接接，英文按间隔补空格。"""
    out = ""
    prev: OcrWord | None = None
    for f in frags:
        if prev is not None:
            gap = f.x0 - prev.x1
            half_char = max(4.0, prev.height * 0.45)
            if _needs_space(prev.text, f.text) or (
                gap > half_char and not (_CJK.search(prev.text[-1:]) or _CJK.search(f.text[:1]))
            ):
                out += " "
        out += f.text
        prev = f
    return out.strip()


def merge_lines(words: list[OcrWord], y_tol_ratio: float = 0.6) -> list[str]:
    """把 OCR 框按「同一行」聚成段落，返回按从上到下排序的文本行。"""
    if not words:
        return []
    heights = [w.height for w in words if w.height > 0]
    median_h = statistics.median(heights) if heights else 20.0
    tol = max(8.0, median_h * y_tol_ratio)  # 行高 60% 以内算同一行

    # 按 y 中心排序后贪心聚类（避免 O(n^2) 的暴力配对）
    lines: list[list[OcrWord]] = []
    for w in sorted(words, key=lambda x: (x.cy, x.cx)):
        for line in lines:
            if abs(line[-1].cy - w.cy) <= tol:
                line.append(w)
                break
        else:
            lines.append([w])

    # 行内按 x 排序并拼接；行间按 y 排序
    lines.sort(key=lambda ln: min(x.cy for x in ln))
    return [_join_fragments(sorted(ln, key=lambda x: x.cx)) for ln in lines]


def ocr_paragraph(img_bgr: np.ndarray) -> list[str]:
    """一步到位：截到的一帧 → 合并后的若干行文本。"""
    return merge_lines(ocr_words(img_bgr))


# ----------------------------------------------------------------------------
# 4) LLM 上下文滑窗（保证人名、专有名词、二次元语气一致）
# ----------------------------------------------------------------------------
def build_llm_messages(
    history: list[tuple[str, str]],
    new_source: str,
    target_lang: str = "zh-CN",
    glossary: dict[str, str] | None = None,
    max_turns: int = 6,
) -> list[dict]:
    """history: [(原文, 译文), ...]，只带最近 max_turns 轮；glossary 是强制译名表。"""
    system = (
        "你是游戏本地化译者，把玩家看到的外语台词翻译成{lang}。"
        "要求：1) 只输出译文，不要解释；2) 保持角色语气和称呼一致；"
        "3) 人名/专有名词严格按词表；4) 上一句的译文作为上下文参考。"
    ).format(lang="简体中文" if target_lang.startswith("zh") else target_lang)
    if glossary:
        system += "\n固定译名：" + "；".join(f"{k}={v}" for k, v in glossary.items())

    messages: list[dict] = [{"role": "system", "content": system}]
    for src, dst in history[-max_turns:]:
        messages.append({"role": "user", "content": src})
        messages.append({"role": "assistant", "content": dst})
    messages.append({"role": "user", "content": new_source})
    return messages


# ----------------------------------------------------------------------------
# 5) 自检 demo：造一张「被裂缝切开」的英文截图，看能否合并回一行
# ----------------------------------------------------------------------------
def _make_demo_banner() -> np.ndarray:
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1000, 210), (18, 18, 22))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 36)
    # 两行台词，按「单词」切成碎片（真实 OCR 常按词切框），行内留 16px 缝
    rows = [
        (["The", "old", "man", "sighed:", "I", "have", "seen", "too", "many"], 34),
        (["heroes", "rise", "and", "fall."], 120),
    ]
    for words, y in rows:
        x = 40.0
        for word in words:
            draw.text((x, y), word, font=font, fill=(240, 240, 240))
            x += draw.textlength(word, font=font) + 30
    return np.asarray(img)[:, :, ::-1].copy()  # RGB→BGR


def _crop_content(img_bgr: np.ndarray, margin: int = 12) -> np.ndarray:
    """裁到有内容的区域：大片纯色留白会让检测模型漏检（生产代码 ocr.py 里同样处理）。"""
    bg = np.median(img_bgr.reshape(-1, 3), axis=0)
    diff = np.abs(img_bgr.astype(np.int16) - bg).max(axis=2)
    ys, xs = np.where(diff > 30)
    if len(xs) == 0:
        return img_bgr
    h, w = img_bgr.shape[:2]
    x0, x1 = max(0, xs.min() - margin), min(w, xs.max() + margin)
    y0, y1 = max(0, ys.min() - margin), min(h, ys.max() + margin)
    return img_bgr[y0:y1, x0:x1]


def _pad(img_bgr: np.ndarray, pad: int = 24) -> np.ndarray:
    """检测模型需要四周留白，否则贴边文字容易被整行漏检（用背景色填充，别用 edge 拖影）。"""
    bg = np.median(img_bgr.reshape(-1, 3), axis=0).astype(np.uint8)
    h, w = img_bgr.shape[:2]
    out = np.empty((h + pad * 2, w + pad * 2, 3), np.uint8)
    out[:] = bg
    out[pad:pad + h, pad:pad + w] = img_bgr
    return out


def _synthetic_words(text_rows: list[list[str]], y0: float, font_px: int) -> list[OcrWord]:
    """按已知排版造 OcrWord（不经过 OCR，用来演示合并逻辑本身）。"""
    from PIL import ImageFont

    font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", font_px)
    probe = __import__("PIL.ImageDraw", fromlist=["ImageDraw"]).Draw(
        __import__("PIL.Image", fromlist=["Image"]).new("RGB", (8, 8))
    )
    words: list[OcrWord] = []
    y = y0
    for row in text_rows:
        x = 40.0
        for word in row:
            w = float(probe.textlength(word, font=font))
            words.append(OcrWord(word, 0.95,
                                 [(x, y), (x + w, y), (x + w, y + font_px), (x, y + font_px)]))
            x += w + 30
        y += font_px + 22
    return words


def main() -> None:
    rows = [["The", "old", "man", "sighed:", "I", "have", "seen", "too", "many"],
            ["heroes", "rise", "and", "fall."]]

    print("=== 1) 算法自检：已知坐标的合成框（无 OCR 噪声）===")
    for ln in merge_lines(_synthetic_words(rows, 30.0, 36)):
        print("  " + ln)

    print("\n=== 2) 真实链路：渲染成图 → 裁剪 → OCR → 合并 ===")
    banner = _pad(_crop_content(_make_demo_banner()))
    words = ocr_words(banner)
    print(f"OCR 框数：{len(words)}")
    for w in sorted(words, key=lambda x: (x.cy, x.cx)):
        print(f"  [{w.cy:6.1f}] {w.text!r}  ({w.score:.2f})")
    lines = merge_lines(words)
    print("合并后：")
    for ln in lines:
        print("  " + ln)

    msgs = build_llm_messages(
        [("I will protect you.", "我会保护你。")],
        lines[0] if lines else "",
        glossary={"Aria": "艾莉娅"},
    )
    print("\n=== 3) LLM 请求（带上下文滑窗）===")
    for m in msgs:
        print(f"  {m['role']}: {m['content'][:80]}")


if __name__ == "__main__":
    main()
