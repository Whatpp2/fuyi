# -*- coding: utf-8 -*-
"""生成浮译图标：assets/fuyi.ico（多尺寸）+ assets/fuyi-256.png。

设计：深色圆角方块 + 青色→靛蓝渐变 + 白色对话气泡 + 气泡里一个「译」字 + 右下角青色圆点。
16px 时「译」字会糊，所以依赖「气泡轮廓 + 圆点」保证小尺寸也认得出。
"""
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
os.makedirs(ASSETS, exist_ok=True)

BASE = 1024
SS = 4  # 超采样倍数
S = BASE * SS

C1 = (34, 211, 238)   # cyan-400
C2 = (99, 102, 241)   # indigo-500
C3 = (30, 41, 59)     # slate-800


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient(size, c1, c2, c3):
    img = Image.new("RGB", (size, size))
    d = ImageDraw.Draw(img)
    for y in range(size):
        t = y / (size - 1)
        # 上 1/3 深色，随后过渡到渐变，避免纯亮块刺眼
        if t < 0.34:
            d.line([(0, y), (size, y)], fill=lerp(c3, c1, t / 0.34 * 0.55))
        else:
            tt = (t - 0.34) / 0.66
            d.line([(0, y), (size, y)], fill=lerp(c1, c2, tt))
    return img


def rounded_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return m


def build(size=1024):
    """在 size×size 的大图上画（传入的是超采样尺寸）。"""
    radius = int(size * 0.22)
    bg = gradient(size, C1, C2, C3).convert("RGBA")
    bg.putalpha(rounded_mask(size, radius))

    # 顶部柔光
    glow = Image.new("L", (size, size), 0)
    ImageDraw.Draw(glow).ellipse(
        [-size * 0.25, -size * 0.55, size * 1.25, size * 0.45], fill=90
    )
    glow = glow.filter(ImageFilter.GaussianBlur(size * 0.08))
    light = Image.new("RGBA", (size, size), (255, 255, 255, 0))
    light.putalpha(glow)
    bg.alpha_composite(light)

    d = ImageDraw.Draw(bg)

    # 对话气泡
    pad_x, pad_y = size * 0.16, size * 0.17
    bw, bh = size - pad_x * 2, size * 0.50
    bx, by = pad_x, pad_y
    brad = int(bh * 0.30)
    d.rounded_rectangle([bx, by, bx + bw, by + bh], radius=brad, fill=(255, 255, 255, 255))
    # 气泡尾巴（左下）
    tail_x = bx + bw * 0.20
    tail_y = by + bh
    d.polygon(
        [
            (tail_x, tail_y - size * 0.02),
            (tail_x + size * 0.03, tail_y - size * 0.02),
            (tail_x - size * 0.02, tail_y + size * 0.12),
        ],
        fill=(255, 255, 255, 255),
    )

    # 「译」字：优先雅黑粗体
    glyph = "译"
    font = None
    for path in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ):
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, int(bh * 0.62))
                break
            except OSError:
                continue
    if font is None:
        font = ImageFont.load_default()
    bbox = d.textbbox((0, 0), glyph, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(
        (bx + bw / 2 - tw / 2 - bbox[0], by + bh / 2 - th / 2 - bbox[1]),
        glyph,
        font=font,
        fill=(67, 56, 202, 255),
    )

    # 右下角圆点：翻译「正在进行的点」
    r = size * 0.085
    cx, cy = size * 0.755, size * 0.735
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(34, 211, 238, 255), outline=(255, 255, 255, 235), width=int(size * 0.012))

    # 轻微投影
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle([0, size * 0.03, size, size], radius=radius, fill=(0, 0, 0, 90))
    shadow = shadow.filter(ImageFilter.GaussianBlur(size * 0.02))
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.alpha_composite(shadow)
    out.alpha_composite(bg)
    out.putalpha(Image.composite(out.split()[3], Image.new("L", (size, size), 0), rounded_mask(size, radius)))
    return out


def main():
    big = build(S)
    img256 = big.resize((256, 256), Image.LANCZOS)
    img256.save(os.path.join(ASSETS, "fuyi-256.png"))
    sizes = [16, 24, 32, 48, 64, 128, 256]
    img256.save(
        os.path.join(ASSETS, "fuyi.ico"),
        format="ICO",
        sizes=[(s, s) for s in sizes],
    )
    # 预览拼图
    sheet = Image.new("RGBA", (256 + 8 + 128 + 8 + 64 + 8 + 48 + 8 + 32 + 8 + 16, 256), (24, 24, 27, 255))
    x = 0
    for s in (256, 128, 64, 48, 32, 16):
        t = img256.resize((s, s), Image.LANCZOS)
        sheet.alpha_composite(t, (x, 256 - s))
        x += s + 8
    sheet.save(os.path.join(ASSETS, "icon-preview.png"))
    print("icon written:", os.path.join(ASSETS, "fuyi.ico"))
    print("preview:", os.path.join(ASSETS, "icon-preview.png"))


if __name__ == "__main__":
    main()
