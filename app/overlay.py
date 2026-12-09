"""译文悬浮窗：始终置顶、无边框、可拖动、不抢焦点；支持原文/译文分别朗读。"""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import voice

CARD_QSS = """
#card {
    background-color: rgba(18, 20, 27, %d);
    border: 1px solid rgba(255, 255, 255, 40);
    border-radius: 14px;
}
QLabel#title { color: rgba(255,255,255,150); font-size: 12px; }
QLabel#src { color: rgba(190,198,214,190); font-size: 13px; }
QLabel#status { color: rgba(0,200,255,220); font-size: 12px; }
QTextEdit#dst {
    color: #ffffff;
    background: transparent;
    border: none;
    selection-background-color: rgba(0,160,255,150);
}
QPushButton {
    color: rgba(230,236,246,220);
    background: rgba(255,255,255,18);
    border: 1px solid rgba(255,255,255,28);
    border-radius: 7px;
    padding: 3px 10px;
    font-size: 12px;
}
QPushButton:hover { background: rgba(0,170,255,90); }
"""


class Overlay(QWidget):
    WIDTH = 620
    MARGIN = 18
    shown = Signal()
    hidden = Signal()
    speechRequested = Signal()   # 底部「语音翻译」按钮
    captureRequested = Signal()  # 底部「截屏翻译」按钮
    stopSpoken = Signal()        # 底部「停止朗读」按钮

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
        self.setWindowTitle("浮译")
        self.cfg = dict(cfg)
        self._drag_from: QPoint | None = None
        self._user_moved = False
        self._progress = False
        self.tts = voice.TtsEngine(self.cfg)
        self.tts.failed.connect(self._on_tts_error)
        self._build_ui()
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(lambda: self._btn_copy.setText("复制"))

    # ---------- UI ----------
    def _build_ui(self):
        alpha = int(float(self.cfg.get("overlay_opacity", 0.95)) * 255)
        self._card = QFrame(self)
        self._card.setObjectName("card")
        self._card.setStyleSheet(CARD_QSS % alpha)
        self._card.setFixedWidth(self.WIDTH)

        outer = QVBoxLayout(self._card)
        outer.setContentsMargins(self.MARGIN, 12, self.MARGIN, 12)
        outer.setSpacing(8)

        # 顶栏：拖动区 + 状态 + 关闭
        bar = QHBoxLayout()
        bar.setSpacing(6)
        title = QLabel("浮译")
        title.setObjectName("title")
        self._status = QLabel("")
        self._status.setObjectName("status")
        bar.addWidget(title)
        bar.addWidget(self._status)
        bar.addStretch(1)
        self._btn_close = QPushButton("×")
        self._btn_close.clicked.connect(self.hide)
        bar.addWidget(self._btn_close)
        self._bar = bar
        outer.addLayout(bar)

        self._src = QLabel("")
        self._src.setObjectName("src")
        self._src.setWordWrap(True)
        self._src.setMaximumHeight(84)
        self._src.setTextInteractionFlags(Qt.TextSelectableByMouse)
        outer.addWidget(self._src)

        self._dst = QTextEdit()
        self._dst.setObjectName("dst")
        self._dst.setReadOnly(True)
        self._dst.setFrameShape(QFrame.NoFrame)
        self._dst.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._dst.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._dst.setFocusPolicy(Qt.NoFocus)
        self._dst.setFixedHeight(80)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(int(self.cfg.get("font_size", 22)))
        self._dst.setFont(f)
        outer.addWidget(self._dst)

        # 底部：原文/译文分别朗读 + 复制
        foot = QHBoxLayout()
        foot.setSpacing(6)
        self._btn_speak_src = QPushButton("🔊 原文")
        self._btn_speak_dst = QPushButton("🔊 译文")
        self._btn_copy = QPushButton("复制")
        self._btn_stop = QPushButton("⏹ 停止")
        self._btn_speech = QPushButton("🎤 语音翻译")
        self._btn_capture = QPushButton("📷 截屏翻译")
        self._btn_speak_src.setToolTip("朗读上面的原文")
        self._btn_speak_dst.setToolTip("朗读下面的译文")
        self._btn_copy.setToolTip("复制译文到剪贴板")
        self._btn_speech.setToolTip("点一下开始听、再点一下结束并翻译（按钮变红表示正在听）")
        self._btn_capture.setToolTip("拖框选屏幕上的文字翻译")
        self._btn_stop.setToolTip("停止正在播放/合成的声音（原文和译文都停）")
        self._btn_speak_src.clicked.connect(self.speak_source)
        self._btn_speak_dst.clicked.connect(self.speak_target)
        self._btn_copy.clicked.connect(self._copy)
        self._btn_speech.clicked.connect(lambda: self.speechRequested.emit())
        self._btn_capture.clicked.connect(lambda: self.captureRequested.emit())
        self._btn_stop.clicked.connect(lambda: self.stopSpoken.emit())
        foot.addWidget(self._btn_speak_src)
        foot.addWidget(self._btn_speak_dst)
        foot.addWidget(self._btn_copy)
        foot.addWidget(self._btn_stop)
        foot.addWidget(self._btn_speech)
        foot.addWidget(self._btn_capture)
        foot.addStretch(1)
        self._foot = foot
        outer.addLayout(foot)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._card)

    # ---------- 公开 ----------
    def reload(self, cfg: dict):
        self.cfg = dict(cfg)
        self.tts.update_cfg(self.cfg)
        alpha = int(float(self.cfg.get("overlay_opacity", 0.95)) * 255)
        self._card.setStyleSheet(CARD_QSS % alpha)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(int(self.cfg.get("font_size", 22)))
        self._dst.setFont(f)
        if self.isVisible():
            self._place()

    # ---------- 内容 ----------
    def has_content(self) -> bool:
        return bool(self._dst.toPlainText().strip())

    def show_progress(self, message: str, note: str = ""):
        """过程提示（识别中/翻译中）：不朗读、不当作结果。"""
        self._progress = True
        self._src.setVisible(False)
        self._src.setText("")
        self._dst.setPlainText(message)
        self._status.setText(note)
        self._place()
        self.show()
        self.raise_()
        self._hide_timer.stop()

    def show_hint(self, message: str, note: str = ""):
        self.show_progress(message, note or "按截图热键框选文字翻译")

    def show_note(self, message: str):
        """只改顶部状态行：不覆盖译文、不进入进度态，按钮继续可用。

        用于「已停止朗读」这类操作反馈——之前调 show_hint 会把 _progress 置 True，
        译文被替换掉、🔊译文 按钮也随之失效。
        """
        if not self.isVisible() and not self.has_content():
            return
        self._status.setText(message)
        self.show()

    def show_partial(self, source: str, note: str = "翻译中…"):
        """OCR 一出结果就先摆出来，译文位置显示「翻译中…」，减少等待感。"""
        self._progress = True
        self._src.setVisible(bool(source))
        self._src.setText(source or "")
        self._src.setToolTip(source or "")
        self._dst.setVisible(True)
        self._dst.setPlainText("翻译中…")
        self._status.setText(note or "翻译中…")
        self._place()
        self.show()
        self.raise_()

    def show_result(self, source: str, target: str, note: str = ""):
        self._progress = False
        self._src.setText(source if source else "")
        self._src.setVisible(bool(source))
        self._dst.setPlainText(target)
        self._status.setText(note)
        self._place()
        self.show()
        self.raise_()
        if self.cfg.get("auto_hide_seconds", 0):
            self._hide_timer.start(int(self.cfg["auto_hide_seconds"] * 1000))
        if (
            self.cfg.get("auto_speak")
            and target
            and not target.startswith("⚠")
            and not target.endswith("…")
        ):
            self.speak_target()

    def show_error(self, msg: str):
        self._progress = False
        self._hide_timer.stop()
        self._src.setVisible(False)
        self._src.setText("")
        self._dst.setPlainText("⚠ " + msg)
        self._status.setText("失败")
        self._place()
        self.show()
        self.raise_()

    def _on_tts_error(self, msg: str):
        # 不覆盖译文，只在状态栏说明；原文/译文按钮仍可重试
        self._status.setText("朗读已回退系统语音")
        self._status.setToolTip(msg)

    def _copy(self):
        QGuiApplication.clipboard().setText(self._dst.toPlainText())
        self._btn_copy.setText("已复制")
        self._copy_timer.start(1200)

    def set_speech_recording(self, on: bool):
        """底部「语音翻译」按钮的状态：录音中显示红色圆点，提示再点一次结束。"""
        if on:
            self._btn_speech.setText("🔴 正在听…")
            self._btn_speech.setStyleSheet(
                "QPushButton{color:#fff;background:#b3261e;border:1px solid #b3261e;"
                "border-radius:6px;padding:4px 10px;} QPushButton:hover{background:#d93025;}"
            )
        else:
            self._btn_speech.setText("🎤 语音翻译")
            self._btn_speech.setStyleSheet("")

    def _speak_note(self) -> str:
        vid = str(self.cfg.get("voice_id") or "")
        if vid.startswith("rvc:"):
            return "RVC 变声中…（首次约 10 秒，之后约 3 秒）"
        if vid.startswith("piper:"):
            return "本地音色生成中…（首次约 2 秒）"
        return "朗读中…（云端合成约 1–2 秒）"

    def speak_source(self):
        text = self._src.text().strip()
        if not text:
            self._status.setText("没有可朗读的原文")
            return
        self._status.setText(self._speak_note())
        self.tts.speak(text)

    def speak_target(self):
        text = self._dst.toPlainText().strip()
        if not text or self._progress:
            if not text:
                self._status.setText("没有可朗读的译文")
            return
        self._status.setText(self._speak_note())
        self.tts.speak(text)

    # ---------- 布局与拖动 ----------
    def _place(self):
        """手工计算尺寸：避免 QLabel 自动换行把 sizeHint 压到很窄。"""
        inner = self.WIDTH - self.MARGIN * 2

        self._dst.setFixedWidth(inner)
        self._dst.document().setTextWidth(inner)
        doc_h = self._dst.document().size().height()
        dst_h = int(min(max(doc_h + 16, 34), 330))
        self._dst.setFixedHeight(dst_h)

        src_h = 0
        if self._src.text() and not self._src.isHidden():
            self._src.setFixedWidth(inner)
            src_h = int(min(max(self._src.heightForWidth(inner), 18), 150))
            self._src.setFixedHeight(src_h)

        bar_h = self._bar.sizeHint().height()
        foot_h = self._foot.sizeHint().height()
        h = 12 + bar_h + 8 + (src_h + 8 if src_h else 0) + dst_h + 8 + foot_h + 12
        self.setFixedSize(self.WIDTH, h)

        if self._user_moved:
            self._clamp()
            return
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.WIDTH) // 2
        y = geo.y() + geo.height() - h - 72
        self.move(max(geo.x(), x), max(geo.y(), y))

    def _clamp(self):
        screen = QGuiApplication.screenAt(self.pos()) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        p = self.pos()
        x = min(max(p.x(), geo.x()), geo.x() + geo.width() - self.width())
        y = min(max(p.y(), geo.y()), geo.y() + geo.height() - self.height())
        self.move(x, y)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.shown.emit()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self.hidden.emit()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._drag_from = ev.globalPosition().toPoint() - self.pos()
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._drag_from is not None:
            self.move(ev.globalPosition().toPoint() - self._drag_from)
            self._user_moved = True
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._drag_from = None
        super().mouseReleaseEvent(ev)
