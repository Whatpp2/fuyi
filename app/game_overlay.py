"""游戏模式贴字层：全屏透明、点击穿透、不抢焦点，直接在游戏画面上画译文。

注意：
- 这一层永不接受鼠标/键盘，所以不会影响游戏操作；
- 通过 SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) 让自己对截屏不可见，
  避免「截图 → 贴上译文 → 又把自己截进去」的死循环。
"""
from __future__ import annotations

import ctypes
import logging

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QPainter,
    QPainterPath,
)
from PySide6.QtWidgets import QWidget

log = logging.getLogger("fuyi.game_overlay")

WDA_EXCLUDEFROMCAPTURE = 0x11

ANCHORS = {
    "below": "原文字下方",
    "above": "原文字上方",
    "left": "原文字左侧",
    "right": "原文字右侧",
    "cover": "覆盖原文",
}


class GameLayer(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._blocks: list[dict] = []
        self._hint = ""
        self._excluded = False
        # 覆盖整个虚拟桌面（多屏 / 全屏游戏在副屏也能贴）
        geo = QRect()
        for scr in QGuiApplication.screens():
            geo = geo.united(scr.geometry())
        if geo.width() > 0:
            self.setGeometry(geo)

    # ---------- 抓屏排除 ----------
    def _exclude_from_capture(self):
        if self._excluded:
            return
        import os

        if os.environ.get("FUYI_LAYER_CAPTURABLE"):
            # 自检用：让自己能被截屏，方便截图验证渲染效果（正常使用不要开）
            log.info("贴字层截屏排除：已跳过（FUYI_LAYER_CAPTURABLE）")
            self._excluded = True
            return
        try:
            hwnd = int(self.winId())
            ok = ctypes.windll.user32.SetWindowDisplayAffinity(
                ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE
            )
            self._excluded = bool(ok)
            log.info("贴字层截屏排除：%s", "已开启" if ok else "系统不支持")
        except Exception:
            log.warning("SetWindowDisplayAffinity 失败", exc_info=True)

    def keep_top(self):
        """全屏游戏会周期性抢顶层：抓帧前把自己的 Z 序顶回最上面。"""
        if not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            # HWND_TOPMOST = -1；SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_SHOWWINDOW
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd), ctypes.c_void_p(-1),
                0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040,
            )
        except Exception:
            log.debug("keep_top 失败", exc_info=True)

    def show_hint(self, text: str):
        """在屏幕上方显示一行提示（抓不到画面、区域失效等），让用户知道模式是活的。"""
        text = (text or "").strip()
        if text == self._hint:
            return
        self._hint = text
        self.update()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._exclude_from_capture()

    # ---------- 内容 ----------
    def set_block(self, anchor_rect: QRect, lines: list[str], cfg: dict):
        self._blocks = [
            {"rect": QRect(anchor_rect), "lines": [ln for ln in lines if ln], "cfg": dict(cfg)}
        ]
        self.update()

    def clear(self):
        if self._blocks:
            self._blocks = []
            self.update()

    def has_content(self) -> bool:
        return bool(self._blocks)

    # ---------- 绘制 ----------
    def paintEvent(self, ev):  # noqa: N802 (Qt 命名)
        if not self._blocks and not self._hint:
            return
        p = QPainter(self)
        # 窗口 geometry 是虚拟桌面并集，blocks/hint 里存的是绝对桌面坐标；
        # 副屏在主屏左侧/上方时并集原点为负，必须先平移到局部坐标。
        p.translate(-self.geometry().topLeft())
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        for b in self._blocks:
            self._paint_block(p, b["rect"], b["lines"], b["cfg"])
        if self._hint:
            self._paint_hint(p, self._hint)
        p.end()

    def _paint_hint(self, p: QPainter, text: str):
        """屏幕上方居中的一行提示条（琥珀色），不影响游戏操作。"""
        screen = QGuiApplication.screenAt(QGuiApplication.primaryScreen().geometry().center())
        area = (screen or QGuiApplication.primaryScreen()).geometry()
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(20)
        fm = QFontMetrics(font)
        w = min(area.width() - 80, fm.horizontalAdvance(text) + 40)
        h = fm.height() + 20
        x = area.left() + (area.width() - w) // 2
        y = area.top() + 24
        path = QPainterPath()
        path.addRoundedRect(QRectF(x, y, w, h), 10, 10)
        p.fillPath(path, QColor(0, 0, 0, 200))
        p.setFont(font)
        p.setPen(QColor("#FFC44D"))
        p.drawText(QRect(x + 12, y, w - 24, h), Qt.AlignVCenter | Qt.AlignLeft, text)

    def _paint_block(self, p: QPainter, anchor: QRect, lines: list[str], cfg: dict):
        text = "\n".join(lines).strip()
        if not text:
            return

        ratio = float(cfg.get("game_size_ratio", 0.06) or 0.06)
        want_px = int(cfg.get("game_font_px") or 0)

        # 用户自己框的「译文显示区域」：只在这块里排版换行
        out = cfg.get("game_out_roi") or [0, 0, 0, 0]
        try:
            ox, oy, ow, oh = (int(v) for v in out[:4])
        except Exception:
            ox = oy = ow = oh = 0
        if ow > 24 and oh > 18:
            px = want_px if want_px > 0 else max(14, min(72, int(oh * 0.30 * ratio)))
            self._draw_text(p, QRect(ox, oy, ow, oh), text, cfg, px, pad=10, rounded=True)
            return

        if anchor.width() <= 0 or anchor.height() <= 0:
            return
        px = want_px if want_px > 0 else int(max(12, min(72, anchor.height() * 0.34 * ratio)))
        family = cfg.get("game_font_family") or "Microsoft YaHei UI"
        font = QFont(family)
        font.setPixelSize(px)
        font.setBold(bool(cfg.get("game_bold", False)))
        fm = QFontMetrics(font)

        width = max(160, anchor.width())
        bound = fm.boundingRect(QRect(0, 0, width, 10000), Qt.TextWordWrap, text)
        w = max(bound.width(), 60) + 24
        h = bound.height() + 16

        gap = max(4, int(px * 0.35))
        where = cfg.get("game_anchor") or "below"
        if where == "above":
            x, y = anchor.left(), anchor.top() - h - gap
        elif where == "left":
            x, y = anchor.left() - w - gap, anchor.center().y() - h // 2
        elif where == "right":
            x, y = anchor.right() + gap, anchor.center().y() - h // 2
        elif where == "cover":
            x, y = anchor.left(), anchor.top()
        else:  # below
            x, y = anchor.left(), anchor.bottom() + gap
        x, y = self._clamp(x, y, w, h)
        self._draw_text(p, QRect(x, y, w, h), text, cfg, px, pad=12, rounded=True)

    def _draw_text(self, p: QPainter, box: QRect, text: str, cfg: dict, px: int,
                   pad: int = 12, rounded: bool = True):
        """在给定矩形里画译文：黑底(可选) + 1~2px 黑描边 + 自定义颜色/字号。"""
        family = cfg.get("game_font_family") or "Microsoft YaHei UI"
        font = QFont(family)
        font.setPixelSize(int(max(10, min(96, px))))
        font.setBold(bool(cfg.get("game_bold", False)))

        p.setOpacity(max(0.1, min(1.0, float(cfg.get("game_opacity", 0.95) or 0.95))))
        bg_alpha = int(max(0.0, min(1.0, float(cfg.get("game_bg_alpha", 0.55) or 0.0))) * 255)
        if bg_alpha > 0:
            path = QPainterPath()
            path.addRoundedRect(QRectF(box), 10 if rounded else 0, 10 if rounded else 0)
            p.fillPath(path, QColor(0, 0, 0, bg_alpha))

        text_rect = QRect(box.left() + pad, box.top() + pad // 2,
                          box.width() - pad * 2, box.height() - pad)
        p.setFont(font)
        flags = Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop

        if cfg.get("game_outline", True):
            off = 1 if font.pixelSize() <= 18 else 2
            p.setPen(QColor(0, 0, 0, 215))
            for dx, dy in ((-off, 0), (off, 0), (0, -off), (0, off),
                           (-1, -1), (1, 1), (-1, 1), (1, -1)):
                p.drawText(text_rect.translated(dx, dy), flags, text)

        p.setPen(QColor(cfg.get("game_text_color") or "#FFFFFF"))
        p.drawText(text_rect, flags, text)

    def _clamp(self, x: int, y: int, w: int, h: int) -> tuple[int, int]:
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        area = screen.geometry() if screen is not None else QRect(0, 0, 1920, 1080)
        x = max(area.left() + 2, min(x, area.right() - w - 2))
        y = max(area.top() + 2, min(y, area.bottom() - h - 2))
        return int(x), int(y)
