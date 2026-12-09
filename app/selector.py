"""框选屏幕区域。"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QPushButton, QWidget


class RegionSelector(QWidget):
    """全屏半透明遮罩，拖拽框选；选中后发出全局逻辑坐标 QRect。"""

    regionSelected = Signal(QRect)
    cancelled = Signal()
    _live: set = set()  # 活着的遮罩，供 Esc 兜底统一关闭

    def __init__(self, mask_opacity: float = 0.45):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setCursor(Qt.CrossCursor)
        # 注意：Windows 上 alpha=0 的分层窗口不接收鼠标点击（会被当成穿透），
        # 所以即使把遮罩浓度调到 0%，也保留 1/255 的底色，保证还能拖拽框选。
        self.mask_alpha = max(1, int(max(0.0, min(0.9, float(mask_opacity))) * 255))
        geo = QGuiApplication.primaryScreen().virtualGeometry()
        self.setGeometry(geo)
        self._start: QPoint | None = None
        self._cur: QPoint | None = None
        self._geo = geo
        self._done = False

        # 鼠标也能取消：键盘钩子失效时还有这条路（用户反馈「无法退出框选」）
        self._btn_cancel = QPushButton("✕ 取消（Esc）", self)
        self._btn_cancel.setCursor(Qt.ArrowCursor)
        self._btn_cancel.setStyleSheet(
            "QPushButton{background:rgba(18,18,22,230);color:#fff;border:1px solid #3a3a44;"
            "border-radius:6px;padding:6px 14px;font-size:13px;}"
            "QPushButton:hover{background:#2a2a34;border-color:#4f46e5;}"
        )
        self._btn_cancel.clicked.connect(lambda: self._finish(None))
        self._btn_cancel.adjustSize()

    # ---- 绘制 ----
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor(0, 0, 0, self.mask_alpha))

        if self._start and self._cur:
            sel = QRect(self._start, self._cur).normalized()
            p.setCompositionMode(QPainter.CompositionMode_Clear)
            p.fillRect(sel, Qt.transparent)
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
            p.setPen(QPen(QColor(0, 200, 255, 230), 2))
            p.drawRect(sel)
            for corner in (
                sel.topLeft(),
                sel.topRight(),
                sel.bottomLeft(),
                sel.bottomRight(),
            ):
                p.fillRect(QRect(corner - QPoint(3, 3), corner + QPoint(3, 3)), QColor(0, 200, 255))

            p.setPen(QColor(255, 255, 255))
            f = QFont("Microsoft YaHei UI", 10)
            p.setFont(f)
            p.drawText(
                sel.adjusted(4, 4, -4, -4),
                Qt.AlignTop | Qt.AlignRight,
                f"{sel.width()} × {sel.height()}",
            )
        else:
            p.setPen(QColor(255, 255, 255, 230))
            p.setFont(QFont("Microsoft YaHei UI", 13))
            p.drawText(
                self.rect().adjusted(0, 40, 0, 0),
                Qt.AlignTop | Qt.AlignHCenter,
                "拖动鼠标框选要翻译的区域      Esc / 右键取消",
            )

    # ---- 交互 ----
    def showEvent(self, ev):
        """全屏遮罩打开后顺手抢一次焦点；Esc 的兜底在 main 里用全局键盘钩子做。"""
        super().showEvent(ev)
        RegionSelector._live.add(self)
        if hasattr(self, "_btn_cancel"):
            self._btn_cancel.move(max(8, self.width() - self._btn_cancel.width() - 24), 16)
            self._btn_cancel.raise_()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.ActiveWindowFocusReason)

    def _global(self, ev) -> QPoint:
        return ev.globalPosition().toPoint()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.RightButton:
            self._finish(None)
            return
        self._start = self._global(ev)
        self._cur = self._start
        self.update()

    def mouseMoveEvent(self, ev):
        if self._start is not None:
            self._cur = self._global(ev)
            self.update()

    def mouseReleaseEvent(self, ev):
        if self._start is None:
            return
        end = self._global(ev)
        rect = QRect(self._start, end).normalized()
        self._start = self._cur = None
        if rect.width() >= 8 and rect.height() >= 8:
            self._finish(rect)
        else:
            self._finish(None)

    def closeEvent(self, ev):
        """Alt+F4 / 外部关闭也要当作「取消」，否则调用方永远等不到 cancelled。"""
        if not self._done:
            self._done = True
            self.cancelled.emit()
        ev.accept()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self._finish(None)

    def cancel(self):
        """外部（Esc / 托盘 / 关窗）调用：取消并关闭。"""
        self._finish(None)

    def _finish(self, rect: QRect | None):
        if self._done:
            return
        self._done = True
        try:
            if rect is not None:
                self.regionSelected.emit(rect)
            else:
                self.cancelled.emit()
        finally:
            # 关键：槽函数里抛异常也不能把全屏遮罩留在屏幕上（否则整屏变砖、点哪儿都没反应）
            try:
                RegionSelector._live.discard(self)
            except Exception:
                pass
            self.close()
