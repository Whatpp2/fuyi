"""实时字幕悬浮窗：滚动显示逐句翻译"""

import html
import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

log = logging.getLogger(__name__)

DISPLAY_MAX_CHARS = 200

SUBTITLE_QSS = """
QWidget#subtitle_window {
    background-color: rgba(18, 20, 27, 220);
    border: 1px solid rgba(255, 255, 255, 40);
    border-radius: 12px;
}
QTextEdit#subtitle_text {
    color: #ffffff;
    background: transparent;
    border: none;
    font-size: 14px;
}
QPushButton {
    color: rgba(230,236,246,220);
    background: rgba(255,255,255,18);
    border: 1px solid rgba(255,255,255,28);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 11px;
}
QPushButton:hover { background: rgba(0,170,255,90); }
"""


class SubtitleWindow(QWidget):
    """实时字幕窗口：滚动显示、可暂停、可清空、可关闭"""

    pause_clicked = Signal()
    clear_clicked = Signal()
    close_clicked = Signal()

    def __init__(self, cfg: dict):
        super().__init__(
            None,
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setObjectName("subtitle_window")

        self.cfg = cfg
        self._paused = False
        self._rows: list[tuple[str, str]] = []
        try:
            self._max_rows = int(cfg.get("subtitle_history_max", 10))
        except (TypeError, ValueError):
            self._max_rows = 10
        self._max_rows = max(10, min(1000, self._max_rows))

        # 文本区
        self.text_edit = QTextEdit()
        self.text_edit.setObjectName("subtitle_text")
        self.text_edit.setReadOnly(True)
        self.text_edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.text_edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        font = QFont("Microsoft YaHei UI", 14)
        self.text_edit.setFont(font)

        # 控制按钮
        self.btn_pause = QPushButton("⏸ 暂停")
        self.btn_clear = QPushButton("🗑 清空")
        self.btn_close = QPushButton("✕ 关闭")

        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_clear.clicked.connect(self.clear_clicked.emit)
        self.btn_close.clicked.connect(self.close_clicked.emit)

        button_row = QHBoxLayout()
        button_row.addWidget(self.btn_pause)
        button_row.addWidget(self.btn_clear)
        button_row.addStretch(1)
        button_row.addWidget(self.btn_close)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(self.text_edit, 1)
        layout.addLayout(button_row)

        self.setStyleSheet(SUBTITLE_QSS)
        self.resize(500, 300)

        # 拖动支持
        self._drag_pos = None

    @staticmethod
    def _clip(text: str, limit: int = DISPLAY_MAX_CHARS) -> str:
        """单条显示截断（存储不截，只在界面截）。"""
        text = str(text or "").strip()
        if len(text) > limit:
            return text[:limit] + "…"
        return text

    def _render(self):
        """按上限重绘（历史全量在 SubtitleRecorder.history 里，这里只保显示条数）。"""
        rows = [
            '<div style="margin-bottom:8px;">'
            '<div style="color:rgba(190,198,214,160);font-size:12px;">'
            + html.escape(o)
            + '</div>'
            '<div style="color:#ffffff;font-size:14px;margin-top:2px;">'
            + html.escape(t)
            + "</div></div>"
            for o, t in self._rows[-self._max_rows :]
        ]
        self.text_edit.setHtml("".join(rows))
        self.text_edit.verticalScrollBar().setValue(
            self.text_edit.verticalScrollBar().maximum()
        )

    def append_text(self, original: str, translated: str):
        """追加一句字幕（原文+译文）；HTML 转义、单条截 200 字、显示条数有上限。"""
        if self._paused:
            return
        self._rows.append((self._clip(original), self._clip(translated)))
        if len(self._rows) > self._max_rows:
            del self._rows[: len(self._rows) - self._max_rows]
        self._render()

    def clear_text(self):
        """清空所有字幕"""
        self._rows.clear()
        self.text_edit.clear()

    def reload(self, cfg: dict):
        """设置保存后同步显示上限。"""
        self.cfg = cfg
        try:
            n = int(cfg.get("subtitle_history_max", 10))
        except (TypeError, ValueError):
            n = 10
        self._max_rows = max(10, min(1000, n))
        if len(self._rows) > self._max_rows:
            del self._rows[: len(self._rows) - self._max_rows]
        self._render()

    def _toggle_pause(self):
        """切换暂停/继续"""
        self._paused = not self._paused
        if self._paused:
            self.btn_pause.setText("▶ 继续")
        else:
            self.btn_pause.setText("⏸ 暂停")
        self.pause_clicked.emit()

    @property
    def is_paused(self):
        return self._paused

    # ---------- 拖动 ----------
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and self._drag_pos:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = None
