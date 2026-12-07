"""穿透式无边框透明覆盖层 · 核心实现（纯 Win32 + Pillow 渲染）

这一段是本方案的「壳」：一个全屏、无边框、无任务栏图标、不抢焦点、鼠标 100% 穿透的
分层窗口（WS_EX_LAYERED + WS_EX_TRANSPARENT + WS_EX_NOACTIVATE + WS_EX_TOOLWINDOW），
用 UpdateLayeredWindow 逐像素贴图（AC_SRC_ALPHA），因此：
  * 视觉上只有文字，没有窗口底色、没有标题栏、没有边框；
  * 任何点击 / 拖拽 / 滚轮都直接穿透到下面的游戏；
  * 不抢焦点，打字、走动、放技能都不受影响。

文字用 Pillow 渲染成 RGBA 位图（自带 1–2px 黑色描边、自定义颜色/字号/透明度），
再按「原文区域 + 上/下/左/右 + X/Y 偏移」算好坐标贴上去；带打字机淡入效果。

运行：python layered_overlay_demo.py [持续秒数]
退出：到时间自动退出；也可以直接 Ctrl+C。
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ----------------------------------------------------------------------------
# Win32 常量
# ----------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

WS_EX_LAYERED = 0x00080000          # 分层窗口（配合 UpdateLayeredWindow 实现逐像素透明度）
WS_EX_TRANSPARENT = 0x00000020      # 鼠标穿透：命中测试直接跳过本窗口
WS_EX_NOACTIVATE = 0x08000000       # 点击不激活、不抢焦点
WS_EX_TOOLWINDOW = 0x00000080       # 不出现在任务栏 / Alt+Tab
WS_EX_TOPMOST = 0x00000008          # 置顶
WS_POPUP = 0x80000000               # 无边框弹出窗口
SW_SHOWNOACTIVATE = 4               # 显示但不激活
ULW_ALPHA = 0x00000002              # UpdateLayeredWindow：使用 alpha 混合
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
WM_NCHITTEST = 0x0084
WM_TIMER = 0x0113
WM_DESTROY = 0x0002
HTTRANSPARENT = -1                  # 命中测试 → 交给下层窗口
GWLP_WNDPROC = -4
TIMER_ID = 1

ANCHOR_TOP, ANCHOR_BOTTOM, ANCHOR_LEFT, ANCHOR_RIGHT, ANCHOR_COVER = (
    "top", "bottom", "left", "right", "cover",
)


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
)

# 64 位下 WPARAM 是 UINT_PTR、LPARAM 是 LONG_PTR；用 c_size_t/c_ssize_t 才不会溢出
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [
    wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
]
user32.CreateWindowExW.restype = wintypes.HWND


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


# ----------------------------------------------------------------------------
# 渲染：把「译文」画成一张全屏 RGBA 图（只画文字，其余全透明）
# ----------------------------------------------------------------------------
def hex_to_rgba(value: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    """"#RRGGBB" / "#RGB" → (r, g, b, a)；alpha 0–1。"""
    v = (value or "#FFFFFF").strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    try:
        r, g, b = (int(v[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        r, g, b = 255, 255, 255
    return r, g, b, max(0, min(255, int(round(alpha * 255))))


def layout_block(anchor: RECT, text: str, cfg: dict) -> tuple[Image.Image, tuple[int, int]]:
    """按「原文区域 + 相对位置 + X/Y 偏移」算出一块译文的 RGBA 小图与左上角坐标。

    返回 (rgba_img, (x, y))；x/y 是屏幕坐标。
    """
    size = int(cfg.get("font_size", 30))
    font = ImageFont.truetype(cfg.get("font_path", r"C:\Windows\Fonts\msyh.ttc"), size)
    fill = hex_to_rgba(cfg.get("color", "#FFFFFF"), cfg.get("opacity", 1.0))
    stroke = int(cfg.get("stroke_width", 2))
    stroke_fill = hex_to_rgba(cfg.get("stroke_color", "#000000"), cfg.get("opacity", 1.0))

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    box = probe.multiline_textbbox((0, 0), text, font=font, spacing=max(2, size // 6),
                                   stroke_width=stroke)
    tw = box[2] - box[0] + stroke * 2
    th = box[3] - box[1] + stroke * 2

    img = Image.new("RGBA", (tw + 4, th + 4), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # 先描边（Pillow 的 stroke_width 会沿字形外扩，1–2px 足够压住任何高光/暗部背景）
    draw.multiline_text((2 - box[0], 2 - box[1]), text, font=font, fill=fill,
                        spacing=max(2, size // 6), stroke_width=stroke,
                        stroke_fill=stroke_fill)

    dx = int(cfg.get("offset_x", 0))
    dy = int(cfg.get("offset_y", 0))
    anchor_mode = cfg.get("anchor", ANCHOR_BOTTOM)
    aw, ah = anchor.right - anchor.left, anchor.bottom - anchor.top

    if anchor_mode == ANCHOR_BOTTOM:
        x = anchor.left + (aw - tw) // 2
        y = anchor.bottom + 6
    elif anchor_mode == ANCHOR_TOP:
        x = anchor.left + (aw - tw) // 2
        y = anchor.top - th - 6
    elif anchor_mode == ANCHOR_LEFT:
        x = anchor.left - tw - 10
        y = anchor.top + (ah - th) // 2
    elif anchor_mode == ANCHOR_RIGHT:
        x = anchor.right + 10
        y = anchor.top + (ah - th) // 2
    else:  # 覆盖原文：垂直居中压在区域中间（文字比原文大时也很少溢色，因为背景是纯透明+描边）
        x = anchor.left + (aw - tw) // 2
        y = anchor.top + (ah - th) // 2

    return img, (x + dx, y + dy)


def compose(screen_w: int, screen_h: int, blocks: list[tuple[Image.Image, tuple[int, int]]]
            ) -> np.ndarray:
    """把若干块译文合成一张全屏 RGBA 数组（背景 alpha=0）。"""
    canvas = Image.new("RGBA", (screen_w, screen_h), (0, 0, 0, 0))
    for img, (x, y) in blocks:
        canvas.alpha_composite(img, (max(0, x), max(0, y)))
    return np.asarray(canvas, dtype=np.uint8)


def premultiply(rgba: np.ndarray) -> np.ndarray:
    """UpdateLayeredWindow 要求「预乘 alpha」（AC_SRC_ALPHA），这里一次性算好。"""
    out = rgba.copy()
    a = out[..., 3:4].astype(np.uint16)
    out[..., :3] = (out[..., :3].astype(np.uint16) * a // 255).astype(np.uint8)
    return out


# ----------------------------------------------------------------------------
# 窗口
# ----------------------------------------------------------------------------
class LayeredOverlay:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.hwnd = None
        self._wndproc_ref = None
        self.screen_w = user32.GetSystemMetrics(0)
        self.screen_h = user32.GetSystemMetrics(1)
        self._frame = 0

    # ---------- 创建窗口 ----------
    def create(self):
        hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
        self._wc = WNDCLASSW()
        self._wc.lpfnWndProc = self._wndproc_ref = WNDPROC(self._on_message)
        self._wc.hInstance = hinst
        self._wc.lpszClassName = "FuyiLayeredOverlay"
        if not user32.RegisterClassW(ctypes.byref(self._wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # 1410 = 类已注册
                raise ctypes.WinError(err)

        ex = (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
              | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
        self.hwnd = user32.CreateWindowExW(
            ex, "FuyiLayeredOverlay", "fuyi-overlay", WS_POPUP,
            0, 0, self.screen_w, self.screen_h,
            None, None, hinst, None,
        )
        if not self.hwnd:
            raise ctypes.WinError()
        # 全屏铺满（含副屏时用 virtual screen 尺寸，这里只演示主屏）
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)

        # 32bpp DIB：作为 UpdateLayeredWindow 的像素源
        self._bmi = BITMAPINFO()
        self._bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        self._bmi.bmiHeader.biWidth = self.screen_w
        self._bmi.bmiHeader.biHeight = -self.screen_h  # 负数=自上而下，方便转 numpy
        self._bmi.bmiHeader.biPlanes = 1
        self._bmi.bmiHeader.biBitCount = 32
        self._bmi.bmiHeader.biCompression = 0  # BI_RGB
        self._screen_dc = user32.GetDC(None)
        self._mem_dc = gdi32.CreateCompatibleDC(self._screen_dc)
        bits = ctypes.c_void_p()
        self._dib = gdi32.CreateDIBSection(
            self._mem_dc, ctypes.byref(self._bmi), 0, ctypes.byref(bits), None, 0
        )
        self._bits = bits
        gdi32.SelectObject(self._mem_dc, self._dib)

    # ---------- 消息循环：命中的每一处都返回 HTTRANSPARENT，实现穿透 ----------
    def _on_message(self, hwnd, msg, wparam, lparam):
        if msg == WM_NCHITTEST:
            return HTTRANSPARENT
        if msg == WM_TIMER and wparam == TIMER_ID:
            self.on_tick()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------- 贴图 ----------
    def push(self, blocks: list[tuple[Image.Image, tuple[int, int]]]):
        rgba = premultiply(compose(self.screen_w, self.screen_h, blocks))
        buf = rgba.tobytes()
        ctypes.memmove(self._bits, buf, len(buf))

        src = POINT(0, 0)
        size = SIZE(self.screen_w, self.screen_h)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            self.hwnd, self._screen_dc, ctypes.byref(src), ctypes.byref(size),
            self._mem_dc, ctypes.byref(src), 0, ctypes.byref(blend), ULW_ALPHA,
        )

    def destroy(self):
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None
        if getattr(self, "_dib", None):
            gdi32.DeleteObject(self._dib)
        if getattr(self, "_mem_dc", None):
            gdi32.DeleteDC(self._mem_dc)
        if getattr(self, "_screen_dc", None):
            user32.ReleaseDC(None, self._screen_dc)

    # ---------- 供子类/调用方覆写的帧回调 ----------
    def on_tick(self):
        pass


class DemoOverlay(LayeredOverlay):
    """演示：模拟一条游戏英文台词 + 下方中文译文（打字机逐字出现）。"""

    def __init__(self, cfg: dict, anchor: RECT, source: str, translation: str, seconds: float):
        super().__init__(cfg)
        self.anchor = anchor
        self.source = source
        self.translation = translation
        self.deadline = time.time() + seconds
        self._typing_start = time.time()

    def on_tick(self):
        if time.time() > self.deadline:
            user32.PostQuitMessage(0)
            return
        # 打字机：每秒 30 字，最多显示完整译文
        elapsed = time.time() - self._typing_start
        shown = min(len(self.translation), int(elapsed * 30) + 1)
        img, pos = layout_block(self.anchor, self.translation[:shown], self.cfg)
        self.push([(img, pos)])

    def run(self):
        self.create()
        user32.SetTimer(self.hwnd, TIMER_ID, 33, None)  # ~30fps
        self.on_tick()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self.destroy()


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=8.0)
    args = parser.parse_args()

    user32.SetProcessDPIAware()  # 用物理像素，避免 125% 缩放下坐标错位
    cfg = {
        "font_path": r"C:\Windows\Fonts\msyh.ttc",
        "font_size": 34,
        "color": "#FFFFFF",
        "opacity": 1.0,
        "stroke_width": 2,
        "stroke_color": "#000000",
        "offset_x": 0,
        "offset_y": 0,
        "anchor": ANCHOR_BOTTOM,
    }
    # 假装这块是游戏里的英文字幕区域（实际由用户框选得到）
    anchor = RECT(360, 300, 1560, 380)
    text = "The old man sighed: I have seen too many heroes rise and fall."
    DemoOverlay(cfg, anchor, text, "老人叹了口气：我见过太多的英雄崛起和陨落。",
                args.seconds).run()


if __name__ == "__main__":
    main()
