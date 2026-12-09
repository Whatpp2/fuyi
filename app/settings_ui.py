"""设置对话框：分组、可自定义热键、声音选择、遮罩浓度预览。"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import config, hardware, voice
from .hotword import hotwords_to_text, parse_hotwords_text

log = logging.getLogger("fuyi.settings")
from .engine import translate
from .game_overlay import ANCHORS
from .selector import RegionSelector


def _slider_line(slider: QSlider, label: QLabel) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addWidget(slider, 1)
    row.addWidget(label)
    return row


def _open_dir(path) -> None:
    try:
        os.startfile(str(path))  # type: ignore[attr-defined]
    except Exception:
        pass

_KEY_NAMES = {
    Qt.Key_Escape: "esc",
    Qt.Key_Tab: "tab",
    Qt.Key_Backspace: "backspace",
    Qt.Key_Return: "enter",
    Qt.Key_Enter: "enter",
    Qt.Key_Insert: "insert",
    Qt.Key_Delete: "delete",
    Qt.Key_Home: "home",
    Qt.Key_End: "end",
    Qt.Key_PageUp: "page up",
    Qt.Key_PageDown: "page down",
    Qt.Key_Up: "up",
    Qt.Key_Down: "down",
    Qt.Key_Left: "left",
    Qt.Key_Right: "right",
    Qt.Key_CapsLock: "caps lock",
    Qt.Key_NumLock: "num lock",
    Qt.Key_ScrollLock: "scroll lock",
    Qt.Key_Print: "print screen",
    Qt.Key_Pause: "pause",
    Qt.Key_Menu: "menu",
    Qt.Key_Space: "space",
}
for _i in range(1, 25):
    _k = getattr(Qt, f"Key_F{_i}", None)
    if _k is not None:
        _KEY_NAMES[_k] = f"f{_i}"

_PUNCT_KEYS = {
    Qt.Key_Minus: "-",
    Qt.Key_Equal: "=",
    Qt.Key_BracketLeft: "[",
    Qt.Key_BracketRight: "]",
    Qt.Key_Backslash: "\\",
    Qt.Key_Semicolon: ";",
    Qt.Key_Apostrophe: "'",
    Qt.Key_Comma: ",",
    Qt.Key_Period: ".",
    Qt.Key_Slash: "/",
    Qt.Key_QuoteLeft: "`",
}


class HotkeyEdit(QLineEdit):
    """点击后按下按键即可录制；单键或最多 2 键组合（如 ctrl+q、shift+t、f9）。"""

    changed = Signal(str)

    def __init__(self, value: str = ""):
        super().__init__()
        self.setReadOnly(True)
        self.setText(value)
        self._committed = value
        self.setPlaceholderText("点击这里，然后按下按键（最多 2 个键）")
        self.setToolTip("按住 Ctrl / Alt / Shift 再按一个键（如 ctrl+q）；也可以只按一个键（如 F9）。最多 2 个键。")

    def _mods_text(self, mods) -> str:
        out = []
        if mods & Qt.ControlModifier:
            out.append("ctrl")
        if mods & Qt.AltModifier:
            out.append("alt")
        if mods & Qt.ShiftModifier:
            out.append("shift")
        if mods & Qt.MetaModifier:
            out.append("windows")
        return "+".join(out)

    def _key_name(self, ev) -> str:
        k = ev.key()
        if k in _KEY_NAMES:
            return _KEY_NAMES[k]
        # Ctrl / Alt 组合时 ev.text() 可能为空或控制字符，必须按 Qt.Key 反推字母数字
        if Qt.Key_A <= k <= Qt.Key_Z:
            return chr(ord("a") + (k - Qt.Key_A))
        if Qt.Key_0 <= k <= Qt.Key_9:
            return chr(ord("0") + (k - Qt.Key_0))
        if k in _PUNCT_KEYS:
            return _PUNCT_KEYS[k]
        text = ev.text().lower().strip()
        if len(text) == 1 and text.isprintable():
            return text
        return ""

    def keyPressEvent(self, ev):
        k = ev.key()
        if k in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta):
            mods = self._mods_text(ev.modifiers())
            self.setText(mods or "…")
            return
        if k == Qt.Key_Escape:
            self.setText(self._committed)
            self.clearFocus()
            return
        if k in (Qt.Key_Return, Qt.Key_Enter):
            self.clearFocus()
            return
        name = self._key_name(ev)
        if not name:
            return
        mods = self._mods_text(ev.modifiers())
        combo = f"{mods}+{name}" if mods else name
        if len(combo.split("+")) > 2:
            # 最多 2 个键：按住 2 个修饰键再按字母（如 ctrl+alt+q）就不收，提示一秒后还原
            self.setText("最多 2 个键，如 ctrl+q")
            QTimer.singleShot(1200, lambda: self.setText(self._committed))
            return
        self._committed = combo
        self.setText(combo)
        self.changed.emit(combo)
        self.clearFocus()

    def combo(self) -> str:
        """当前有效组合键：只按修饰键/提示文本不会污染保存值。"""
        return (self._committed or "").strip()

    def mousePressEvent(self, ev):
        super().mousePressEvent(ev)
        self.selectAll()


class MaskPreview(QWidget):
    """模拟桌面内容，实时显示遮罩变黑程度。"""

    def __init__(self, alpha: float = 0.45):
        super().__init__()
        self._alpha = float(alpha)
        self.setFixedHeight(46)
        self.setMinimumWidth(260)

    def set_alpha(self, value: float):
        self._alpha = max(0.0, min(0.9, float(value)))
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect().adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(QRectF(r), 9, 9)
        p.setClipPath(path)

        g = QLinearGradient(r.topLeft(), r.topRight())
        g.setColorAt(0.0, QColor("#1c2a4a"))
        g.setColorAt(0.55, QColor("#274b3a"))
        g.setColorAt(1.0, QColor("#4a2a2a"))
        p.fillRect(r, g)

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(14)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255, 235))
        p.drawText(r.adjusted(12, 0, -12, 0), Qt.AlignVCenter, "框选时的屏幕示例 · Sample text")

        p.fillRect(r, QColor(0, 0, 0, int(self._alpha * 255)))
        p.setClipping(False)
        p.setPen(QColor(255, 255, 255, 90))
        p.drawRoundedRect(r, 9, 9)


class VoiceDialog(QDialog):
    def __init__(self, cfg: dict, engine: voice.TtsEngine, parent=None):
        super().__init__(parent)
        self.setWindowTitle("浮译 · 选择朗读声音")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.resize(720, 460)
        self.cfg = dict(cfg)
        self.engine = engine
        self.selected_id = self.cfg.get("voice_id") or voice.AUTO_EDGE

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["名称", "语言", "来源", "说明"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 250)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 90)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.doubleClicked.connect(lambda _i: self._preview())

        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setStyleSheet("color:#666;font-size:12px;")

        btn_preview = QPushButton("试听")
        btn_import = QPushButton("导入声音模型…")
        btn_open = QPushButton("声音文件夹")
        btn_preview.clicked.connect(self._preview)
        btn_import.clicked.connect(self._import_model)
        btn_open.clicked.connect(self._open_dir)
        self.table.itemSelectionChanged.connect(self._sync_info)
        self.engine.failed.connect(self.on_failed)

        line = QHBoxLayout()
        line.addWidget(btn_preview)
        line.addWidget(btn_import)
        line.addWidget(btn_open)
        line.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Ok).setText("使用此声音")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("内置云端音色 + 系统语音 + 自己导入的 Piper 模型（.onnx）"))
        lay.addWidget(self.table, 1)
        lay.addWidget(self.info)
        lay.addLayout(line)
        lay.addWidget(buttons)

        self._reload()

    def _reload(self):
        self._voices = voice.all_voices()
        self.table.setRowCount(0)
        for v in self._voices:
            r = self.table.rowCount()
            self.table.insertRow(r)
            for c, text in enumerate((v.name, v.lang, v.provider, v.note)):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, v.vid)
                self.table.setItem(r, c, item)
        for r in range(self.table.rowCount()):
            vid = self.table.item(r, 0).data(Qt.UserRole)
            if vid == self.selected_id:
                self.table.selectRow(r)
                break
        self._sync_info()

    def _current_vid(self) -> str:
        row = self.table.currentRow()
        if row < 0:
            return self.selected_id
        return self.table.item(row, 0).data(Qt.UserRole)

    def _sync_info(self):
        vid = self._current_vid()
        tips = {
            "edge": "云端音色：更自然，需要联网；断网时自动改用系统语音。",
            "system": "系统语音：完全离线，质量取决于 Windows 已装语音包。",
            "piper": "自己导入的模型：离线可用，音色由模型决定。",
        }
        provider = vid.split(":", 1)[0] if vid else "edge"
        if vid == voice.AUTO_EDGE:
            self.info.setText("自动：中文用晓晓，英文用 Aria（均为云端音色，需要联网）。")
        else:
            self.info.setText(tips.get(provider, ""))

    def _preview(self):
        vid = self._current_vid()
        if not vid:
            return
        self.info.setText("正在生成试听…")
        self.engine.speak(voice.sample_text(vid), force_voice=vid)

    def on_failed(self, msg: str):
        """engine.failed 是共享信号：试听失败时明确告诉用户，避免误以为「声音没换」。"""
        self.info.setText("⚠ " + msg.splitlines()[0][:80])
        QTimer.singleShot(4000, self._sync_info)

    def _import_model(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Piper 语音模型（.onnx，可带同名 .onnx.json）", str(voice.voices_dir()), "Piper 语音 (*.onnx)"
        )
        if not path:
            return
        try:
            info = voice.import_piper_model(path)
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        self.selected_id = info.vid
        self._reload()

    def _open_dir(self):
        import os

        os.startfile(str(voice.voices_dir()))

    def accept(self):
        self.selected_id = self._current_vid()
        super().accept()


class SettingsDialog(QDialog):
    testDone = Signal(bool, str)
    compProgress = Signal(str)
    compDone = Signal(str, bool, str)

    def __init__(self, parent=None, engine: voice.TtsEngine | None = None):
        super().__init__(parent)
        self.setWindowTitle("浮译 · 设置")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        # 默认 QDialog 只有关闭按钮，用户要求能最小化/缩放
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowMaximizeButtonHint
            | Qt.WindowSystemMenuHint
        )
        self.setSizeGripEnabled(True)
        self.resize(600, 720)
        self.cfg = config.load_settings()
        self._engine = engine
        self._voice_id = self.cfg.get("voice_id") or voice.AUTO_EDGE
        self._preview_engine = None

        # ------- 翻译 -------
        self.engine_box = QComboBox()
        self.engine_box.addItem("MyMemory（免费，免配置）", "mymemory")
        self.engine_box.addItem("OpenAI 兼容接口（更准，需 Key）", "openai")
        idx = max(0, self.engine_box.findData(self.cfg.get("engine", "mymemory")))
        self.engine_box.setCurrentIndex(idx)

        self.base = QLineEdit(self.cfg.get("openai_base", ""))
        self.base.setPlaceholderText("https://api.deepseek.com/v1")
        self.model = QLineEdit(self.cfg.get("openai_model", ""))
        self.key = QLineEdit(self.cfg.get("openai_key", ""))
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("仅保存在本机设置文件")

        self.test_btn = QPushButton("测试翻译")
        self.test_out = QLabel("")
        self.test_out.setWordWrap(True)
        self.test_out.setMinimumHeight(36)
        self.test_btn.clicked.connect(self._test)
        self.testDone.connect(self._on_test_done)

        fr = QFormLayout()
        fr.setSpacing(8)
        fr.addRow("翻译引擎", self.engine_box)
        fr.addRow("接口地址", self.base)
        fr.addRow("模型名", self.model)
        fr.addRow("API Key", self.key)
        row = QHBoxLayout()
        row.addWidget(self.test_btn)
        row.addWidget(self.test_out, 1)
        fr.addRow("", row)
        g_trans = self._group("翻译", fr)

        # ------- 朗读 -------
        self.voice_label = QLabel(voice.describe(self._voice_id))
        self.voice_label.setStyleSheet("color:#2563eb;")
        # 合成方式总开关：云端 edge / 本地 Piper。改它会自动把音色切到对应 provider。
        self.tts_mode_box = QComboBox()
        self.tts_mode_box.addItem("云端合成 · edge（音色多，需要联网）", "cloud")
        self.tts_mode_box.addItem("本地合成 · Piper（完全离线，音色少）", "local")
        cur_mode = str(self.cfg.get("tts_mode") or "cloud")
        mi = self.tts_mode_box.findData(cur_mode)
        self.tts_mode_box.setCurrentIndex(mi if mi >= 0 else 0)
        self.tts_mode_box.currentIndexChanged.connect(self._on_tts_mode_changed)
        self.btn_voice = QPushButton("选择声音…")
        self.btn_voice.clicked.connect(self._pick_voice)
        self.btn_preview_voice = QPushButton("试听")
        self.btn_preview_voice.clicked.connect(self._preview_voice)
        self.auto_speak = QCheckBox("翻译完成后自动朗读译文")
        self.auto_speak.setChecked(bool(self.cfg.get("auto_speak", False)))

        # 播放设备：默认走系统默认扬声器，可指定（多设备时很容易放错）
        self.out_box = QComboBox()
        self.out_box.addItem("跟随系统默认", "")
        try:
            from PySide6.QtMultimedia import QMediaDevices

            for dev in QMediaDevices.audioOutputs():
                self.out_box.addItem(dev.description(), dev.description())
        except Exception:
            pass
        current_out = str(self.cfg.get("output_device", "") or "")
        idx = self.out_box.findData(current_out)
        self.out_box.setCurrentIndex(idx if idx >= 0 else 0)

        vr = QFormLayout()
        vr.setSpacing(8)
        vrow = QHBoxLayout()
        vrow.addWidget(self.voice_label, 1)
        vrow.addWidget(self.btn_voice)
        vrow.addWidget(self.btn_preview_voice)
        vr.addRow("合成方式", self.tts_mode_box)
        vr.addRow("朗读声音", vrow)
        vr.addRow("播放设备", self.out_box)
        vr.addRow("", self.auto_speak)
        g_voice = self._group("朗读（弹窗里也可分别朗读原文 / 译文）", vr)

        # ------- RVC 变声 -------
        self.rvc_model = QComboBox()
        for v in voice.list_rvc_voices():
            self.rvc_model.addItem(v.name, v.vid)
        self.rvc_model.addItem("（不使用 RVC）", "")
        cur_rvc = self._voice_id if self._voice_id.startswith("rvc:") else ""
        self.rvc_model.setCurrentIndex(max(0, self.rvc_model.findData(cur_rvc)))
        self.rvc_model.currentIndexChanged.connect(self._on_rvc_model)

        self.btn_rvc_import = QPushButton("导入 RVC 模型…")
        self.btn_rvc_import.clicked.connect(self._import_rvc)
        self.btn_rvc_dir = QPushButton("模型文件夹")
        self.btn_rvc_dir.clicked.connect(
            lambda: voice.rvc_models_dir().exists() and _open_dir(voice.rvc_models_dir())
        )

        def slider_row(lo: int, hi: int, val: int, fmt) -> tuple[QSlider, QLabel]:
            s = QSlider(Qt.Horizontal)
            s.setRange(lo, hi)
            s.setValue(val)
            lb = QLabel(fmt(val))
            lb.setFixedWidth(64)
            s.valueChanged.connect(lambda v: lb.setText(fmt(v)))
            return s, lb

        self.rvc_key, self.rvc_key_label = slider_row(
            -12, 12, int(self.cfg.get("rvc_f0_key", 0) or 0), lambda v: f"{v:+d} 半音"
        )
        self.rvc_index, self.rvc_index_label = slider_row(
            0, 100, int(float(self.cfg.get("rvc_index_rate", 0.75)) * 100), lambda v: f"{v}%"
        )
        self.rvc_protect, self.rvc_protect_label = slider_row(
            0, 50, int(float(self.cfg.get("rvc_protect", 0.33)) * 100), lambda v: f"{v}%"
        )
        self.rvc_rms, self.rvc_rms_label = slider_row(
            0, 100, int(float(self.cfg.get("rvc_rms_mix", 1.0)) * 100), lambda v: f"{v}%"
        )
        self.rvc_f0 = QComboBox()
        self.rvc_f0.addItem("harvest（稳，推荐）", "harvest")
        self.rvc_f0.addItem("crepe（更准，更慢）", "crepe")
        fi = max(0, self.rvc_f0.findData(self.cfg.get("rvc_f0_method", "harvest")))
        self.rvc_f0.setCurrentIndex(fi)

        rr = QFormLayout()
        rr.setSpacing(8)
        self.device_box = QComboBox()
        self.device_box.addItem("自动（有 NVIDIA 显卡就用 GPU）", "auto")
        self.device_box.addItem("仅 CPU（兼容性最好）", "cpu")
        self.device_box.addItem("强制 NVIDIA CUDA", "cuda")
        di = max(0, self.device_box.findData(self.cfg.get("device", "auto")))
        self.device_box.setCurrentIndex(di)
        self.hw_label = QLabel("（检测硬件中…）")
        self.hw_label.setStyleSheet("color:#666;font-size:12px;")
        self.hw_label.setWordWrap(True)
        QTimer.singleShot(150, self._show_hw)
        rrow = QHBoxLayout()
        rrow.addWidget(self.rvc_model, 1)
        rrow.addWidget(self.btn_rvc_import)
        rrow.addWidget(self.btn_rvc_dir)
        rr.addRow("RVC 声线", rrow)
        rr.addRow("运算设备", self.device_box)
        rr.addRow("", self.hw_label)
        rr.addRow("变调", _slider_line(self.rvc_key, self.rvc_key_label))
        rr.addRow("检索比例", _slider_line(self.rvc_index, self.rvc_index_label))
        rr.addRow("音色保护", _slider_line(self.rvc_protect, self.rvc_protect_label))
        rr.addRow("响度混合", _slider_line(self.rvc_rms, self.rvc_rms_label))
        rr.addRow("音高算法", self.rvc_f0)
        g_rvc = self._group("RVC 变声（离线；有 NVIDIA 显卡走 GPU，否则 CPU 每句 10–30 秒）", rr)

        # ------- 语音识别 -------
        self.audio_source = QComboBox()
        self.audio_source.addItem("麦克风 + 系统声音（开会推荐）", "both")
        self.audio_source.addItem("仅麦克风（面对面说话）", "mic")
        self.audio_source.addItem("仅系统声音（网课 / 视频 / 会议对方）", "system")
        si = max(0, self.audio_source.findData(self.cfg.get("audio_source", "both")))
        self.audio_source.setCurrentIndex(si)

        self.hot_speech = HotkeyEdit(self.cfg.get("hotkey_speech", "shift+t"))

        self.whisper = QComboBox()
        for name, label in (
            ("tiny", "tiny（最快，准确率一般）"),
            ("base", "base（推荐）"),
            ("small", "small（更准，更吃 CPU）"),
        ):
            self.whisper.addItem(label, name)
        wi = max(0, self.whisper.findData(self.cfg.get("whisper_model", "base")))
        self.whisper.setCurrentIndex(wi)

        sr = QFormLayout()
        sr.setSpacing(8)
        sr.addRow("声音来源", self.audio_source)
        sr.addRow("开始 / 结束热键", self.hot_speech)
        sr.addRow("识别模型", self.whisper)
        g_speech = self._group("语音识别（按一次开始，再按一次结束）", sr)

        # ------- 实时字幕 -------
        self.subtitle_hotkey = HotkeyEdit(str(self.cfg.get("hotkey_subtitle") or "ctrl+alt+d"))

        self.subtitle_history = QSpinBox()
        self.subtitle_history.setRange(10, 1000)
        self.subtitle_history.setSingleStep(10)
        self.subtitle_history.setValue(int(self.cfg.get("subtitle_history_max") or 10))
        self.subtitle_history.setSuffix(" 句")

        self.hotwords_after_edit = QPlainTextEdit()
        self.hotwords_after_edit.setPlaceholderText("每行一条：原文=译文（翻译完成后套用）")
        self.hotwords_after_edit.setFixedHeight(70)
        if isinstance(self.cfg.get("hotwords_after"), dict):
            self.hotwords_after_edit.setPlainText(
                "\n".join(f"{k}={v}" for k, v in self.cfg["hotwords_after"].items())
            )

        srl = QFormLayout()
        srl.setSpacing(8)
        srl.addRow("字幕热键", self.subtitle_hotkey)
        srl.addRow("历史保留", self.subtitle_history)
        srl.addRow("译后替换", self.hotwords_after_edit)
        g_subtitle = self._group("实时字幕（常开录音 + 自动断句）", srl)

        # ------- 热键 -------
        self.hot_capture = HotkeyEdit(self.cfg.get("hotkey_capture", "ctrl+alt+q"))
        self.hot_clip = HotkeyEdit(self.cfg.get("hotkey_clipboard", "ctrl+alt+c"))
        self.hot_toggle = HotkeyEdit(self.cfg.get("hotkey_show_hide", "ctrl+alt+h"))
        hr = QFormLayout()
        hr.setSpacing(8)
        hr.addRow("截屏翻译", self.hot_capture)
        hr.addRow("翻译剪贴板", self.hot_clip)
        hr.addRow("显示 / 隐藏悬浮窗", self.hot_toggle)
        g_hot = self._group("热键（点击输入框后按下按键，最多 2 键组合）", hr)

        # 旧配置里可能还有 3 键组合（例如 ctrl+alt+q）：不强行改，只在这里提示
        self.hot_long_note = QLabel("")
        self.hot_long_note.setWordWrap(True)
        self.hot_long_note.setStyleSheet("color:#f4b740;padding:6px 0 0 4px;")
        self.hot_long_note.hide()
        g_hot.layout().addWidget(self.hot_long_note)
        self._refresh_hot_long_note()
        for edit in (self.hot_capture, self.hot_clip, self.hot_toggle, self.hot_speech,
                     self.subtitle_hotkey):
            edit.changed.connect(self._refresh_hot_long_note)

        # ------- 游戏实时翻译 -------
        self.game_auto = QCheckBox("启动浮译时自动开启游戏贴字")
        self.game_auto.setChecked(bool(self.cfg.get("game_enabled", False)))

        self.game_win = QLineEdit(str(self.cfg.get("game_window_title") or ""))
        self.game_win.setPlaceholderText("游戏窗口标题里的关键字（如 Elden、原神）；留空 = 不判断前台")

        self._game_roi = [int(v) for v in (self.cfg.get("game_roi") or [0, 0, 0, 0])]
        self._game_roi_rel = [float(v) for v in (self.cfg.get("game_roi_rel") or [])]
        self.game_roi_label = QLabel(self._roi_text())
        self.game_roi_label.setStyleSheet("color:#888;")
        self.game_roi_btn = QPushButton("框选游戏文字区域…")
        self.game_roi_btn.clicked.connect(self._pick_game_roi)

        self.game_anchor = QComboBox()
        for key, label in ANCHORS.items():
            self.game_anchor.addItem(label, key)
        idx = self.game_anchor.findData(self.cfg.get("game_anchor", "below"))
        self.game_anchor.setCurrentIndex(max(0, idx))

        self.game_size = QDoubleSpinBox()
        self.game_size.setRange(0.02, 2.0)
        self.game_size.setSingleStep(0.01)
        self.game_size.setValue(float(self.cfg.get("game_size_ratio", 0.06) or 0.06))

        # 字号（像素）：0 = 根据框选区域自动；显式数值优先
        self.game_font_px = QSpinBox()
        self.game_font_px.setRange(0, 96)
        self.game_font_px.setSingleStep(2)
        self.game_font_px.setSpecialValueText("自动（按区域高度）")
        self.game_font_px.setSuffix(" px")
        self.game_font_px.setValue(int(self.cfg.get("game_font_px", 0) or 0))
        self.game_font_px.setToolTip("译文文字大小。0 = 自动按文字区域高度算；想固定大小就拖成 16~72。")

        # 译文显示区域：用户自己框一块地，译文只画在这里
        self._game_out_roi = [int(v) for v in (self.cfg.get("game_out_roi") or [0, 0, 0, 0])]
        self.game_out_label = QLabel(self._out_roi_text())
        self.game_out_label.setStyleSheet("color:#888;")
        self.game_out_btn = QPushButton("框选译文字幕区域…")
        self.game_out_btn.setToolTip("自己框一块区域，译文只显示在这里（留空 = 画在文字区域下方）")
        self.game_out_btn.clicked.connect(self._pick_game_out_roi)
        self.game_out_clear = QPushButton("清除")
        self.game_out_clear.setFixedWidth(60)
        self.game_out_clear.clicked.connect(self._clear_game_out_roi)

        self._game_color = str(self.cfg.get("game_text_color") or "#FFFFFF")
        self.game_color_btn = QPushButton()
        self.game_color_btn.setFixedWidth(78)
        self._paint_game_color()
        self.game_color_btn.clicked.connect(self._pick_game_color)

        self.game_outline = QCheckBox("文字描边（亮背景上也看得清）")
        self.game_outline.setChecked(bool(self.cfg.get("game_outline", True)))

        self.game_bg = QSlider(Qt.Horizontal)
        self.game_bg.setRange(0, 100)
        self.game_bg.setValue(int(float(self.cfg.get("game_bg_alpha", 0.55) or 0) * 100))
        self.game_bg_label = QLabel(f"{self.game_bg.value()}%")
        self.game_bg_label.setFixedWidth(42)
        self.game_op = QSlider(Qt.Horizontal)
        self.game_op.setRange(10, 100)
        self.game_op.setValue(int(float(self.cfg.get("game_opacity", 0.95) or 0.95) * 100))
        self.game_op_label = QLabel(f"{self.game_op.value()}%")
        self.game_op_label.setFixedWidth(42)
        self.game_bg.valueChanged.connect(lambda v: self.game_bg_label.setText(f"{v}%"))
        self.game_op.valueChanged.connect(lambda v: self.game_op_label.setText(f"{v}%"))

        self.game_fps = QSpinBox()
        self.game_fps.setRange(1, 10)
        self.game_fps.setValue(int(self.cfg.get("game_fps", 3) or 3))

        self.game_fg = QCheckBox("只在游戏窗口在前台时显示")
        self.game_fg.setChecked(bool(self.cfg.get("game_only_foreground", True)))

        # 不再自动按键改游戏显示：只在真正抓不到时由用户自己决定要不要 Alt+Enter。
        # 保留配置键（老配置兼容），界面上不再提供开关。
        self.game_borderless = QCheckBox("全屏游戏抓不到画面时，自动发 Alt+Enter 切窗口化")
        self.game_borderless.setChecked(False)
        self.game_borderless.setVisible(False)
        self.game_borderless.setToolTip("已停用：浮译不会替你按任何键改动游戏显示。")

        # 游戏自动朗读：单独开关 + 单独声音（用户 2026-12-09 要求可自己切换）
        self.game_tts = QCheckBox("自动朗读译文（游戏贴字出现新句子时）")
        self.game_tts.setChecked(bool(self.cfg.get("game_tts", False)))
        self.game_voice = QComboBox()
        self.game_voice.addItem("跟朗读声音", "")
        try:
            for _v in voice.all_voices():
                self.game_voice.addItem(_v.name, _v.vid)
        except Exception:
            pass
        _gi = self.game_voice.findData(str(self.cfg.get("game_voice_id") or ""))
        self.game_voice.setCurrentIndex(max(0, _gi))
        self.game_voice.setEnabled(self.game_tts.isChecked())
        self.game_tts.toggled.connect(self.game_voice.setEnabled)
        self.game_voice.setToolTip("只影响游戏模式的自动朗读；留「跟朗读声音」就用设置里那个音色")

        self.hot_game = HotkeyEdit(self.cfg.get("game_hotkey", "f8"))
        self.hot_game.changed.connect(self._refresh_hot_long_note)

        gr = QFormLayout()
        gr.setSpacing(8)
        gr.addRow("", self.game_auto)
        gr.addRow("游戏窗口标题", self.game_win)
        roi_row = QHBoxLayout()
        roi_row.addWidget(self.game_roi_btn)
        roi_row.addWidget(self.game_roi_label, 1)
        gr.addRow("文字区域", roi_row)
        gr.addRow("译文位置", self.game_anchor)
        gr.addRow("字号", self.game_font_px)
        gr.addRow("字号比例", self.game_size)
        gr.addRow("", self.game_tts)
        gr.addRow("朗读声音", self.game_voice)
        out_row = QHBoxLayout()
        out_row.addWidget(self.game_out_btn)
        out_row.addWidget(self.game_out_label, 1)
        out_row.addWidget(self.game_out_clear)
        gr.addRow("译文显示区域", out_row)
        gr.addRow("文字颜色", self.game_color_btn)
        gr.addRow("", self.game_outline)
        gr.addRow("背景不透明度", _slider_line(self.game_bg, self.game_bg_label))
        gr.addRow("整体不透明度", _slider_line(self.game_op, self.game_op_label))
        gr.addRow("抓帧频率", self.game_fps)
        gr.addRow("", self.game_fg)
        gr.addRow("", self.game_borderless)
        gr.addRow("开 / 关热键", self.hot_game)
        g_game = self._group("游戏实时翻译（galgame / 3A；不注入，全屏也能贴）", gr)
        game_note = QLabel(
            "无边框全屏（多数 galgame 的「全屏」）可直接用；独占全屏会抓不到画面并自动提示切窗口化。"
            "「字号」填 0 = 按区域高度自动，填 16–72 = 固定像素。"
            "「译文显示区域」可以单独框一块地：译文只在这块里换行，不再跟着文字区域跑。"
            "开启游戏模式后屏幕上会先显示一行提示，确认贴字层是活的。"
        )
        game_note.setWordWrap(True)
        game_note.setStyleSheet("color:#666;font-size:12px;")
        g_game.layout().addWidget(game_note)

        # ------- 对讲变声 -------
        self.hot_talk = HotkeyEdit(self.cfg.get("hotkey_talk", "ctrl+alt+t"))
        self.talk_mode = QComboBox()
        self.talk_mode.addItem("翻译变声（中↔英，先翻译再变声）", "translate")
        self.talk_mode.addItem("直通变声（低延迟，只改音色，不翻译）", "direct")
        _tm = self.talk_mode.findData(str(self.cfg.get("talk_mode", "translate")))
        self.talk_mode.setCurrentIndex(max(0, _tm))
        self.talk_mode.setToolTip(
            "翻译变声：说完一句 → 识别 → 翻译 → 用角色音色读出来（2–5 秒）\n"
            "直通变声：麦克风分块直接过 RVC，只换音色（GPU 约 1–1.6 秒），适合游戏语音"
        )
        self.talk_out = QComboBox()
        self.talk_out.addItem("跟随系统默认", "")
        try:
            for dev in QMediaDevices.audioOutputs():
                self.talk_out.addItem(dev.description(), dev.description())
        except Exception:  # noqa: BLE001
            pass
        _to = self.talk_out.findData(str(self.cfg.get("talk_output_device") or ""))
        self.talk_out.setCurrentIndex(max(0, _to))
        self.talk_translate = QCheckBox("翻译后再变声（关掉 = 只换音色，不翻译）")
        self.talk_translate.setChecked(bool(self.cfg.get("talk_translate", True)))
        self.talk_lang = QComboBox()
        self.talk_lang.addItem("自动（说中→英，说英→中）", "auto")
        self.talk_lang.addItem("一律输出中文", "zh-CN")
        self.talk_lang.addItem("一律输出英文", "en")
        _tl = self.talk_lang.findData(str(self.cfg.get("talk_target_lang", "auto")))
        self.talk_lang.setCurrentIndex(max(0, _tl))
        self.talk_lang.setEnabled(self.talk_translate.isChecked())
        self.talk_translate.toggled.connect(self.talk_lang.setEnabled)

        def _talk_mode_changed(*_a):
            direct = self.talk_mode.currentData() == "direct"
            self.talk_translate.setEnabled(not direct)
            self.talk_lang.setEnabled((not direct) and self.talk_translate.isChecked())
            self.talk_denoise.setEnabled(not direct)

        self.talk_mode.currentIndexChanged.connect(_talk_mode_changed)
        self.talk_denoise = QComboBox()
        self.talk_denoise.addItem("关（原声直通）", "off")
        self.talk_denoise.addItem("轻（推荐，日常风扇/键盘）", "light")
        self.talk_denoise.addItem("强（嘈杂环境，人声会薄一点）", "strong")
        _td = self.talk_denoise.findData(str(self.cfg.get("talk_denoise", "light")))
        self.talk_denoise.setCurrentIndex(max(0, _td))
        self.talk_voice = QComboBox()
        self.talk_voice.addItem("跟朗读声音", "")
        for _v in voice.all_voices():
            self.talk_voice.addItem(_v.name, _v.vid)
        _tv = self.talk_voice.findData(str(self.cfg.get("talk_voice_id") or ""))
        self.talk_voice.setCurrentIndex(max(0, _tv))
        self.talk_voice.setToolTip("留「跟朗读声音」就用上面那个音色；可单独指定角色音色")
        tr = QFormLayout()
        tr.setSpacing(8)
        tr.addRow("开 / 关热键", self.hot_talk)
        tr.addRow("", self.talk_translate)
        tr.addRow("输出语言", self.talk_lang)
        tr.addRow("降噪", self.talk_denoise)
        _talk_mode_changed()
        talk_note = QLabel(
            "按住说一句、松开后 2–4 秒出声音。输出设备选 CABLE Input 时，"
            "游戏/微信里选 CABLE Output 当麦克风就能用变声后的声音。"
        )
        talk_note.setWordWrap(True)
        talk_note.setStyleSheet("color:#666;font-size:12px;")
        tr.addRow("", talk_note)
        g_talk = self._group("对讲变声（说完一句，翻译后用角色音色读出来）", tr)

        # ------- 变声器（独立设置区） -------
        self.dc_mic = QComboBox()
        self.dc_mic.addItem("跟随系统默认麦克风", "")
        try:
            for dev in QMediaDevices.audioInputs():
                self.dc_mic.addItem(dev.description(), dev.description())
        except Exception:  # noqa: BLE001
            pass
        _mi = self.dc_mic.findData(str(self.cfg.get("talk_mic_device") or ""))
        self.dc_mic.setCurrentIndex(max(0, _mi))

        self.dc_source = QComboBox()
        self.dc_source.addItem("麦克风（只变自己说话）", "mic")
        self.dc_source.addItem("系统声音（变电脑里正在放的声音）", "system")
        self.dc_source.addItem("麦克风 + 系统声音", "both")
        _si = self.dc_source.findData(str(self.cfg.get("direct_source") or "mic"))
        self.dc_source.setCurrentIndex(max(0, _si))

        self.dc_virtual_btn = QPushButton("一键用虚拟麦克风（VB-CABLE）")
        self.dc_virtual_btn.setToolTip(
            "把输出设备切到 CABLE Input；随后在游戏/微信/会议里把麦克风选 CABLE Output，\n"
            "对方就只会听到变声后的声音。没装 VB-CABLE 时会提示你先装。"
        )
        self.dc_virtual_btn.clicked.connect(self._use_virtual_mic)

        # 变调：滑块（范围 -24…+24 半音）+ 数字框；数字框双击即可输入
        self.dc_key_slider = QSlider(Qt.Horizontal)
        self.dc_key_slider.setRange(-24, 24)
        self.dc_key = QSpinBox()
        self.dc_key.setRange(-24, 24)
        self.dc_key.setSuffix(" 半音")
        self.dc_key.setFixedWidth(104)
        self.dc_key.setKeyboardTracking(False)
        self.dc_key.setToolTip("拖动滑块，或双击数字框直接输入（支持负数）")
        _dkv = int(self.cfg.get("dc_f0_key", 0) or 0)
        self.dc_key_slider.setValue(_dkv)
        self.dc_key.setValue(_dkv)
        self.dc_key_slider.valueChanged.connect(self.dc_key.setValue)
        self.dc_key.valueChanged.connect(self.dc_key_slider.setValue)

        self.dc_method = QComboBox()
        self.dc_method.addItem("harvest（稳，推荐）", "harvest")
        self.dc_method.addItem("crepe（更准，更慢）", "crepe")
        self.dc_method.addItem("rmvpe（需要 rmvpe.pt）", "rmvpe")
        _dm = self.dc_method.findData(str(self.cfg.get("dc_f0_method") or "harvest"))
        self.dc_method.setCurrentIndex(max(0, _dm))

        def _pct(key: str, default: float):
            sl = QSlider(Qt.Horizontal)
            sl.setRange(0, 100)
            sp = QSpinBox()
            sp.setRange(0, 100)
            sp.setSuffix(" %")
            sp.setFixedWidth(84)
            sp.setKeyboardTracking(False)
            sp.setToolTip("可以直接输入数字（双击全选）")
            v = int(float(self.cfg.get(key, default)) * 100)
            sl.setValue(v)
            sp.setValue(v)
            sl.valueChanged.connect(sp.setValue)
            sp.valueChanged.connect(sl.setValue)
            return sl, sp

        self.dc_index, self.dc_index_spin = _pct("dc_index_rate", 0.75)
        self.dc_protect, self.dc_protect_spin = _pct("dc_protect", 0.33)
        self.dc_rms, self.dc_rms_spin = _pct("dc_rms_mix", 1.0)

        # 内置推荐方案：选一个 → 点「应用」，一次把 4 个旋钮设好，之后还能继续微调
        self._dc_presets = (
            ("男声 → 男声（自然）", 0, 75, 33, 100),
            ("男声 → 女声（抬 12 半音）", 12, 50, 33, 100),
            ("女声 → 女声（自然）", 0, 75, 33, 100),
            ("女声 → 男声（降 12 半音）", -12, 50, 33, 100),
        )
        self.dc_preset_box = QComboBox()
        for name in self._dc_presets:
            self.dc_preset_box.addItem(name[0])
        self.dc_preset_btn = QPushButton("应用")
        self.dc_preset_btn.setFixedWidth(64)
        self.dc_preset_btn.setToolTip("套用后可以继续拖动滑块微调")
        self.dc_preset_btn.clicked.connect(self._apply_changer_preset)
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        preset_row.addWidget(self.dc_preset_box, 1)
        preset_row.addWidget(self.dc_preset_btn)

        self.dc_win = QSpinBox()
        self.dc_win.setRange(400, 1500)
        self.dc_win.setSingleStep(50)
        self.dc_win.setSuffix(" ms")
        self.dc_win.setValue(int(self.cfg.get("dc_window_ms", 900) or 900))
        self.dc_hop = QSpinBox()
        self.dc_hop.setRange(200, 800)
        self.dc_hop.setSingleStep(50)
        self.dc_hop.setSuffix(" ms")
        self.dc_hop.setValue(int(self.cfg.get("dc_hop_ms", 450) or 450))

        dr = QFormLayout()
        dr.setSpacing(8)
        dr.addRow("模式", self.talk_mode)
        dr.addRow("麦克风", self.dc_mic)
        dr.addRow("声音来源", self.dc_source)
        dr.addRow("输出设备", self.talk_out)
        dr.addRow("", self.dc_virtual_btn)
        dr.addRow("变声音色", self.talk_voice)
        dr.addRow("推荐方案", preset_row)
        dr.addRow("变调", _slider_line(self.dc_key_slider, self.dc_key))
        dr.addRow("音高算法", self.dc_method)
        dr.addRow("检索比例", _slider_line(self.dc_index, self.dc_index_spin))
        dr.addRow("音色保护", _slider_line(self.dc_protect, self.dc_protect_spin))
        dr.addRow("响度混合", _slider_line(self.dc_rms, self.dc_rms_spin))
        dr.addRow("窗口长度", self.dc_win)
        dr.addRow("前进步长", self.dc_hop)
        dc_note = QLabel(
            "只换音色、不翻译：「窗口长度」是每块送进 RVC 的音频长度，「前进步长」是块间隔；"
            "两者越小越连贯、显卡压力越大。GPU 下 900/450 的端到端延迟约 1.1–1.3 秒，CPU 会明显更慢。"
        )
        dc_note.setWordWrap(True)
        dc_note.setStyleSheet("color:#666;font-size:12px;")
        dr.addRow("", dc_note)
        g_changer = self._group("变声器（实时直通 RVC，独立设置）", dr)
        self.g_changer = g_changer

        # ------- 热词表 -------
        self.hotwords_edit = QPlainTextEdit()
        self.hotwords_edit.setPlaceholderText(
            "每行一对：原词=替换词\n"
            "示例：\n"
            "HP=生命值\n"
            "MP=魔力值\n"
            "NPC=非玩家角色\n"
            "Miyazaki=宫崎骏"
        )
        hotwords_text = self.cfg.get("hotwords_before") or self.cfg.get("hotwords") or {}
        self.hotwords_edit.setPlainText(hotwords_to_text(hotwords_text))
        self.hotwords_note = QLabel(
            "翻译前替换原文中的专业术语（人名/地名/游戏专有名词）。"
        )
        self.hotwords_note.setStyleSheet("color:#666;font-size:12px;")
        g_hotword = self._group("热词表（专业术语自动替换）", self._form_with_note("热词表", self.hotwords_edit, self.hotwords_note))

        # ------- 外观 -------
        self.opacity = QDoubleSpinBox()
        self.opacity.setRange(0.4, 1.0)
        self.opacity.setSingleStep(0.05)
        self.opacity.setValue(float(self.cfg.get("overlay_opacity", 0.95)))
        self.font_size = QSpinBox()
        self.font_size.setRange(14, 48)
        self.font_size.setValue(int(self.cfg.get("font_size", 22)))
        self.auto_hide = QSpinBox()
        self.auto_hide.setRange(0, 120)
        self.auto_hide.setSuffix(" 秒（0 = 不自动隐藏）")
        self.auto_hide.setValue(int(self.cfg.get("auto_hide_seconds", 0)))

        self.mask_slider = QSlider(Qt.Horizontal)
        self.mask_slider.setRange(0, 90)
        self.mask_slider.setValue(int(float(self.cfg.get("mask_opacity", 0.45)) * 100))
        self.mask_label = QLabel(f"{self.mask_slider.value()}%")
        self.mask_label.setFixedWidth(42)
        self.mask_preview = MaskPreview(self.mask_slider.value() / 100.0)
        self.mask_slider.valueChanged.connect(self._on_mask)

        ar = QFormLayout()
        ar.setSpacing(8)
        ar.addRow("悬浮窗不透明度", self.opacity)
        ar.addRow("译文字号", self.font_size)
        ar.addRow("自动隐藏", self.auto_hide)
        mrow = QHBoxLayout()
        mrow.addWidget(self.mask_slider, 1)
        mrow.addWidget(self.mask_label)
        ar.addRow("截屏遮罩浓度", mrow)
        ar.addRow("", self.mask_preview)
        g_look = self._group("外观", ar)

        tip = QLabel(
            "提示：悬浮窗可以拖动；右键托盘图标可再打开设置。单键热键可能与打字冲突，建议用组合键。"
            "语音热键若是字母组合（如 shift+t），需按住 0.3 秒才触发，避免打大写字母误开录音。"
        )
        tip.setStyleSheet("color:#666;font-size:12px;")
        tip.setWordWrap(True)

        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 6, 0)
        g_comp = self._build_components()
        for w in (g_trans, g_voice, g_rvc, g_speech, g_subtitle, g_hot, g_game, g_talk, g_changer, g_comp, g_hotword, g_look, tip):
            body_lay.addWidget(w)
        body_lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(body)
        scroll.setFrameShape(QFrame.NoFrame)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, Qt.Horizontal, self
        )
        buttons.button(QDialogButtonBox.Save).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addWidget(scroll, 1)
        lay.addWidget(buttons)

        self.engine_box.currentIndexChanged.connect(self._sync_engine_fields)
        self._sync_engine_fields()
        self._style_mask_slider(self.mask_slider.value())

    # ---------- 小工具 ----------
    @staticmethod
    def _group(title: str, form: QFormLayout) -> QGroupBox:
        box = QGroupBox(title)
        box.setLayout(form)
        return box

    def _refresh_hot_long_note(self, *_):
        """旧配置里超过 2 键的热键：保留可用，但提示重新录制会限制成 2 键。"""
        edits = [x for x in (self.hot_capture, self.hot_clip, self.hot_toggle,
                             self.hot_speech, getattr(self, 'hot_talk', None)) if x is not None]
        game_edit = getattr(self, "hot_game", None)
        if game_edit is not None:
            edits.append(game_edit)
        longs = [
            e.text().strip()
            for e in edits
            if len(e.text().strip().split("+")) > 2
        ]
        if longs:
            self.hot_long_note.setText(
                "旧配置里有 3 键组合：" + "、".join(longs) + "（仍然能用）；重新录制时会限制成最多 2 键。"
            )
            self.hot_long_note.show()
        else:
            self.hot_long_note.hide()

    # ---------- 游戏模式 ----------
    def _roi_text(self) -> str:
        x, y, w, h = self._game_roi
        if w >= 20 and h >= 10:
            return f"已选 ({x}, {y}) {w}×{h}"
        return "未框选"

    def _paint_game_color(self):
        c = QColor(self._game_color)
        bright = (c.red() * 299 + c.green() * 587 + c.blue() * 114) / 1000
        fg = "#000000" if bright > 150 else "#FFFFFF"
        self.game_color_btn.setStyleSheet(
            f"background:{self._game_color};color:{fg};border:1px solid #555;border-radius:4px;"
        )
        self.game_color_btn.setText(self._game_color)

    def _pick_game_color(self):
        c = QColorDialog.getColor(QColor(self._game_color), self, "选择译文颜色")
        if c.isValid():
            self._game_color = c.name().upper()
            self._paint_game_color()

    # ---------------- 下载设置区 ----------------
    def _build_components(self) -> QGroupBox:
        box = QGroupBox("下载设置区（可选组件：装完才发现缺的东西在这里补）")
        box.setToolTip("装的都是官方包；只有 UAC 那一下需要你点「是」，下载/点 Install/检测都自动完成。")
        lay = QVBoxLayout(box)
        self._comp_rows = {}
        self._comp_worker = None
        self._comp_busy = False

        specs = [
            ("vbcable", "虚拟声卡 VB-CABLE（变声器「替换麦克风」必需）",
             "没装：变声只能自己听，游戏/微信里选不到虚拟麦克风。点「下载并配置」→ 官方源在国外，1.3 MB 可能要 1–3 分钟；弹 UAC 点『是』→ 自动点 Install → 装完需重启一次才出现设备。"),
            ("voicemeeter", "多路混音 VoiceMeeter（可选，42 MB，装完建议重启）",
             "需要多路混音/多条虚拟线时用；只想替换麦克风装 VB-CABLE 就够。"),
            ("contentvec", "RVC 特征模型 ContentVec（361 MB）",
             "没下：RVC 变声/朗读用不了。首次使用也会自动下载。"),
            ("whisper", "语音识别模型 Whisper small（484 MB）",
             "没下：语音翻译、实时字幕用不了。首次使用也会自动下载。"),
            ("piper", "本地合成音色 Piper（约 40 MB，中文+英文各一个）",
             "没下：朗读只能用云端 edge；断网时没有本地音色。"),
        ]
        for key, title, hint in specs:
            row = QHBoxLayout()
            name = QLabel(title)
            name.setMinimumWidth(300)
            st = QLabel("检测中…")
            st.setStyleSheet("color:#888;")
            btn = QPushButton("下载并配置")
            btn.setFixedWidth(110)
            btn.clicked.connect(lambda _=False, k=key: self._run_component(k))
            row.addWidget(name)
            row.addWidget(st, 1)
            row.addWidget(btn)
            lay.addLayout(row)
            tip = QLabel(hint)
            tip.setWordWrap(True)
            tip.setMinimumWidth(0)
            tip.setStyleSheet("color:#666;font-size:11px;")
            lay.addWidget(tip)
            self._comp_rows[key] = (st, btn)

        bottom = QHBoxLayout()
        self._comp_status = QLabel("")
        self._comp_status.setStyleSheet("color:#666;")
        recheck = QPushButton("重新检测")
        recheck.setFixedWidth(90)
        recheck.clicked.connect(self._refresh_components)
        bottom.addWidget(self._comp_status, 1)
        bottom.addWidget(recheck)
        lay.addLayout(bottom)

        self._comp_bar = QProgressBar()
        self._comp_bar.setRange(0, 0)
        self._comp_bar.setTextVisible(False)
        self._comp_bar.setFixedHeight(6)
        self._comp_bar.hide()
        lay.addWidget(self._comp_bar)

        self.compProgress.connect(self._comp_status.setText)
        self.compDone.connect(self._comp_finished)
        QTimer.singleShot(200, self._refresh_components)
        return box

    def _refresh_components(self):
        from . import components

        try:
            states = {
                "vbcable": (components.vbcable_installed(), "已安装", "未安装"),
                "voicemeeter": (components.voicemeeter_installed(), "已安装", "未安装"),
                "contentvec": (components.contentvec_ready(), "已就绪", "未下载"),
                "whisper": (components.whisper_ready("small"), "已就绪", "未下载"),
                "piper": (components.piper_ready(), "已就绪", "未下载"),
            }
        except Exception as e:  # noqa: BLE001
            self._comp_status.setText(f"检测失败：{e}")
            return
        for key, (ok, good, bad) in states.items():
            st, btn = self._comp_rows[key]
            st.setText(("✔ " + good) if ok else ("✘ " + bad))
            st.setStyleSheet("color:#22c55e;" if ok else "color:#f59e0b;")
            btn.setEnabled(not ok and not self._comp_busy)
        self._comp_status.setText("点「下载并配置」补齐缺失组件；VB-CABLE 会弹 UAC，按提示装完即可。")

    def _run_component(self, key: str):
        if self._comp_busy:
            return
        from . import components

        self._comp_busy = True
        for _st, btn in self._comp_rows.values():
            btn.setEnabled(False)
        self._comp_rows[key][1].setText("处理中…")
        self._comp_bar.show()
        self._comp_status.setText("准备中…")

        def work():
            try:
                if key == "vbcable":
                    ok = components.install_vbcable_and_wait(self.compProgress.emit)
                    if ok:
                        name = components.set_config_output_to_virtual_mic()
                        msg = f"安装完成，已把变声器输出设为 {name}。" if name else "安装完成。"
                        self.compDone.emit(key, True, msg)
                    else:
                        self.compDone.emit(
                            key, False,
                            "驱动还没装上——多半是 UAC 弹窗没点「是」（没点它安装不会开始）。"
                            "请重试一次并点「是」；剩下的 Install Driver 我们自动点。",
                        )
                elif key == "voicemeeter":
                    ok = components.install_voicemeeter(self.compProgress.emit)
                    self.compDone.emit(
                        key, ok,
                        "VoiceMeeter 已安装（建议重启后再用）。" if ok else "VoiceMeeter 没装上：请重试并在 UAC 点「是」。",
                    )
                elif key == "contentvec":
                    components.ensure_contentvec(self.compProgress.emit)
                    self.compDone.emit(key, True, "ContentVec 下载完成，RVC 变声可以直接用。")
                elif key == "whisper":
                    components.ensure_whisper("small", self.compProgress.emit)
                    self.compDone.emit(key, True, "Whisper small 下载完成，语音识别可以直接用。")
                elif key == "piper":
                    components.ensure_piper(self.compProgress.emit)
                    self.compDone.emit(key, True, "本地音色下载完成，朗读/变声可以直接用。")
            except Exception as e:  # noqa: BLE001
                self.compDone.emit(key, False, f"失败：{e}")

        import threading

        try:
            threading.Thread(target=work, name="fuyi-components", daemon=True).start()
        except Exception as e:  # noqa: BLE001
            self._comp_busy = False
            self._comp_bar.hide()
            self._refresh_components()
            self._comp_status.setText(f"✘ 启动下载失败：{e}")

    def _comp_finished(self, key: str, ok: bool, msg: str):
        self._comp_busy = False
        self._comp_bar.hide()
        for key2, (_st, btn) in self._comp_rows.items():
            btn.setText("下载并配置")
        self._refresh_components()
        self._comp_status.setText(("✔ " if ok else "✘ ") + msg)
        if ok:
            QMessageBox.information(self, "已完成", msg)
        else:
            QMessageBox.warning(self, "组件补装失败", msg)
        if ok and key == "vbcable":
            from .voice_changer import find_virtual_mic

            name = find_virtual_mic()
            if name:
                idx = self.talk_out.findData(name)
                if idx < 0:  # 驱动刚装上，下拉里还没有这个设备
                    self.talk_out.addItem(name, name)
                    idx = self.talk_out.count() - 1
                self.talk_out.setCurrentIndex(idx)

    def _apply_changer_preset(self):
        """把变声器的 4 个旋钮一次设成下拉框选的推荐值（之后仍可手动微调）。"""
        i = self.dc_preset_box.currentIndex()
        if not (0 <= i < len(self._dc_presets)):
            return
        _, key, index, protect, rms = self._dc_presets[i]
        for widget, value in (
            (self.dc_key, max(-24, min(24, key))),
            (self.dc_index, index),
            (self.dc_protect, protect),
            (self.dc_rms, rms),
        ):
            widget.setValue(value)

    def _use_virtual_mic(self):
        from .voice_changer import find_virtual_mic

        name = find_virtual_mic()
        if not name:
            QMessageBox.information(
                self, "没有找到虚拟麦克风",
                "本机没有 VB-CABLE。运行安装程序时勾选「安装 VB-CABLE 虚拟声卡」，"
                "装完在 Windows 声音设置里能看到 CABLE Input / CABLE Output。",
            )
            return
        idx = self.talk_out.findData(name)
        if idx >= 0:
            self.talk_out.setCurrentIndex(idx)
        QMessageBox.information(
            self, "已切到虚拟麦克风",
            f"输出设备 → {name}\n\n"
            "接下来在游戏 / 微信 / 会议里把「麦克风」选成 CABLE Output，"
            "对方就只会听到变声后的声音。",
        )

    def _pick_game_roi(self):
        """对话框是模态的，先把模态关掉再让全屏框选层能接鼠标。"""
        self.setWindowModality(Qt.NonModal)
        self.hide()
        sel = RegionSelector(mask_opacity=0.3)
        self._game_sel = sel

        def done(rect):
            self._game_roi = [rect.x(), rect.y(), rect.width(), rect.height()]
            # 归一化坐标要一起更新，否则 game_roi_rel 还是旧的，切全屏后会跑位
            scr = QGuiApplication.primaryScreen()
            geo = scr.geometry() if scr else rect
            if geo.width() > 0 and geo.height() > 0:
                self._game_roi_rel = [
                    round((rect.x() - geo.x()) / geo.width(), 4),
                    round((rect.y() - geo.y()) / geo.height(), 4),
                    round(rect.width() / geo.width(), 4),
                    round(rect.height() / geo.height(), 4),
                ]
            self.game_roi_label.setText(self._roi_text())
            self._game_sel = None
            self._restore_after_pick()

        def cancelled():
            self._game_sel = None
            self._restore_after_pick()

        sel.regionSelected.connect(done)
        sel.cancelled.connect(cancelled)
        sel.show()
        sel.raise_()
        sel.activateWindow()

    def _out_roi_text(self) -> str:
        x, y, w, h = self._game_out_roi
        if w <= 0 or h <= 0:
            return "未单独指定（画在文字区域附近）"
        return f"({x}, {y}) {w}×{h}"

    def _pick_game_out_roi(self):
        """框选「译文显示区域」：框多大，译文就只在多大的范围里排版换行。"""
        self.setWindowModality(Qt.NonModal)
        self.hide()
        sel = RegionSelector(mask_opacity=0.3)
        self._game_out_sel = sel

        def done(rect):
            self._game_out_roi = [rect.x(), rect.y(), rect.width(), rect.height()]
            self.game_out_label.setText(self._out_roi_text())
            self._game_out_sel = None
            self._restore_after_pick()

        def cancelled():
            self._game_out_sel = None
            self._restore_after_pick()

        sel.regionSelected.connect(done)
        sel.cancelled.connect(cancelled)
        sel.show()
        sel.raise_()
        sel.activateWindow()

    def _clear_game_out_roi(self):
        self._game_out_roi = [0, 0, 0, 0]
        self.game_out_label.setText(self._out_roi_text())

    def _restore_after_pick(self):
        self.setWindowModality(Qt.ApplicationModal)
        self.show()
        self.raise_()
        self.activateWindow()


    def _engine_obj(self) -> voice.TtsEngine:
        if self._engine is not None:
            return self._engine
        if self._preview_engine is None:
            self._preview_engine = voice.TtsEngine(self.result_cfg())
            self._preview_engine.failed.connect(self._on_tts_failed)
        return self._preview_engine

    def _on_tts_failed(self, msg: str):
        """试听失败时把原因显示在声音标签上（之前只在状态栏一闪而过，用户以为「声音没变」）。"""
        self.voice_label.setText("⚠ " + msg.splitlines()[0][:60])
        QTimer.singleShot(
            4000, lambda: self.voice_label.setText(voice.describe(self._voice_id or voice.AUTO_EDGE))
        )

    def _on_mask(self, v: int):
        self.mask_label.setText(f"{v}%")
        self.mask_preview.set_alpha(v / 100.0)
        self._style_mask_slider(v)

    def _style_mask_slider(self, v: int):
        """滑动条本身从亮到黑，直观反映遮罩浓度。"""
        p = v / 90.0
        light = 235
        dark = int(235 - p * 205)
        self.mask_slider.setStyleSheet(
            f"""
            QSlider::groove:horizontal {{ height: 8px; border-radius: 4px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 rgb({light},{light},{light}), stop:1 rgb({dark},{dark},{dark})); }}
            QSlider::handle:horizontal {{ background: #00a8ff; border: 1px solid #0077b6;
                width: 14px; margin: -4px 0; border-radius: 7px; }}
            """
        )

    def _pick_voice(self):
        dlg = VoiceDialog(self.cfg, self._engine_obj(), self)
        if dlg.exec():
            self._voice_id = dlg.selected_id or voice.AUTO_EDGE
            self.voice_label.setText(voice.describe(self._voice_id))
            self.cfg["voice_id"] = self._voice_id
            if self._voice_id.startswith("piper:"):
                new_mode = "local"
            elif self._voice_id.startswith("rvc:"):
                # RVC 只是声线，底音仍按当前「合成方式」走：本地 Piper 或 edge
                new_mode = self.tts_mode_box.currentData() or "cloud"
            else:
                new_mode = "cloud"
            self.cfg["tts_mode"] = new_mode
            self._sync_engine()
            idx = self.rvc_model.findData(self._voice_id if self._voice_id.startswith("rvc:") else "")
            self.rvc_model.setCurrentIndex(max(0, idx))
            mi = self.tts_mode_box.findData(new_mode)
            if mi >= 0 and mi != self.tts_mode_box.currentIndex():
                self.tts_mode_box.blockSignals(True)
                self.tts_mode_box.setCurrentIndex(mi)
                self.tts_mode_box.blockSignals(False)

    def _on_tts_mode_changed(self, _idx: int):
        mode = self.tts_mode_box.currentData() or "cloud"
        if mode == "local":
            if self._voice_id.startswith("rvc:"):
                # RVC 声线也吃这个底音：保留 RVC 音色，只把底音换成 Piper
                self.voice_label.setText(voice.describe(self._voice_id) + " ｜ 底音=Piper 本地")
            else:
                pis = voice.list_piper_voices()
                if not pis:
                    self.voice_label.setText("还没有本地模型：点「选择声音」→「导入声音模型」导入 Piper .onnx")
                    self.voice_label.setStyleSheet("color:#b45309;")
                    return
                zh = [v for v in pis if v.vid.lower().startswith("piper:zh")]
                self._voice_id = (zh or pis)[0].vid
                self.voice_label.setText(voice.describe(self._voice_id))
            self.voice_label.setStyleSheet("color:#2563eb;")
        else:
            if self._voice_id.startswith("rvc:"):
                self.voice_label.setText(voice.describe(self._voice_id) + " ｜ 底音=edge 云端")
            else:
                self._voice_id = voice.AUTO_EDGE
                self.voice_label.setText(voice.describe(self._voice_id))
            self.voice_label.setStyleSheet("color:#2563eb;")
        self.cfg["voice_id"] = self._voice_id
        self.cfg["tts_mode"] = mode
        self._sync_engine()

    def _show_hw(self):
        """torch 探测要 1–2 秒，放到对话框显示之后再做，避免打开设置卡住。"""
        try:
            self.hw_label.setText(hardware.summary())
        except Exception as e:
            self.hw_label.setText(f"硬件检测失败：{e}")

    def _on_rvc_model(self, _idx: int):
        vid = self.rvc_model.currentData() or ""
        if not vid:
            return
        self._voice_id = vid
        self.cfg["voice_id"] = vid
        self.voice_label.setText(voice.describe(vid))

    def _import_rvc(self):
        pth, _ = QFileDialog.getOpenFileName(
            self, "选择 RVC 模型（*.pth）", str(Path.home()), "RVC 模型 (*.pth)"
        )
        if not pth:
            return
        try:
            vi = voice.import_rvc_model(Path(pth))
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        idx = self.rvc_model.findData(vi.vid)
        if idx < 0:
            self.rvc_model.addItem(vi.name, vi.vid)
            idx = self.rvc_model.findData(vi.vid)
        self.rvc_model.setCurrentIndex(idx)
        QMessageBox.information(
            self,
            "已导入",
            f"已导入 RVC 声线：{vi.name}\n同目录下的 .index 会一起复制。\n选好点「试听」，CPU 下每句约 10–30 秒。",
        )

    def _sync_engine(self):
        """把界面上的合成方式/音色立刻同步给试听引擎，否则「改完没保存」试听还是旧声音。"""
        try:
            eng = self._engine_obj()
            eng.update_cfg(
                {
                    **self.cfg,
                    "voice_id": self._voice_id,
                    "tts_mode": self.tts_mode_box.currentData() or "cloud",
                }
            )
        except Exception as e:
            log.debug("试听引擎同步失败：%s", e)

    def _preview_voice(self):
        if not self.btn_preview_voice.isEnabled():
            return  # 连点会并发多次云端合成
        self._sync_engine()
        self.btn_preview_voice.setEnabled(False)
        self.btn_preview_voice.setText("生成中…")
        self._engine_obj().speak(
            voice.sample_text(self._voice_id or voice.AUTO_EDGE),
            force_voice=self._voice_id or voice.AUTO_EDGE,
        )

        def again():
            self.btn_preview_voice.setEnabled(True)
            self.btn_preview_voice.setText("试听")

        # RVC 在 CPU 上要十几秒到半分钟，别过早解锁
        slow = (self._voice_id or "").startswith("rvc:")
        QTimer.singleShot(45000 if slow else 2500, again)

    def _sync_engine_fields(self):
        on = self.engine_box.currentData() == "openai"
        for w in (self.base, self.model, self.key):
            w.setEnabled(on)

    def _test(self):
        self.test_btn.setEnabled(False)
        self.test_out.setText("翻译中…")
        cfg = self.result_cfg()

        def work():
            try:
                out = translate("Hello, how can I help you today?", cfg)
                self.testDone.emit(True, out)
            except Exception as e:
                self.testDone.emit(False, str(e))

        threading.Thread(target=work, daemon=True).start()

    def _on_test_done(self, ok: bool, msg: str):
        self.test_btn.setEnabled(True)
        self.test_out.setText(("✅ " if ok else "❌ ") + msg)

    # ---------- 结果 ----------
    def result_cfg(self) -> dict:
        cfg = dict(self.cfg)
        cfg.update(
            {
                "engine": self.engine_box.currentData(),
                "openai_base": self.base.text().strip(),
                "openai_model": self.model.text().strip() or "deepseek-chat",
                "openai_key": self.key.text().strip(),
                "voice_id": self._voice_id,
                "auto_speak": self.auto_speak.isChecked(),
            "tts_mode": self.tts_mode_box.currentData() or "cloud",
                "output_device": self.out_box.currentData() or "",
                "audio_source": self.audio_source.currentData(),
                "hotkey_capture": self.hot_capture.combo() or "ctrl+alt+q",
                "hotkey_clipboard": self.hot_clip.combo() or "ctrl+alt+c",
                "hotkey_show_hide": self.hot_toggle.combo() or "ctrl+alt+h",
                "hotkey_speech": self.hot_speech.combo() or "shift+t",
        "hotkey_talk": self.hot_talk.combo() or "ctrl+alt+t",
        "talk_output_device": self.talk_out.currentData() or "",
            "talk_mode": self.talk_mode.currentData() or "translate",
        "talk_translate": self.talk_translate.isChecked(),
        "talk_target_lang": self.talk_lang.currentData() or "auto",
        "talk_denoise": self.talk_denoise.currentData() or "light",
        "talk_voice_id": self.talk_voice.currentData() or "",
        "talk_mic_device": self.dc_mic.currentData() or "",
        "direct_source": self.dc_source.currentData() or "mic",
        "dc_f0_key": int(self.dc_key.value()),
        "dc_f0_method": self.dc_method.currentData() or "harvest",
        "dc_index_rate": round(self.dc_index.value() / 100.0, 2),
        "dc_protect": round(self.dc_protect.value() / 100.0, 2),
        "dc_rms_mix": round(self.dc_rms.value() / 100.0, 2),
        "dc_window_ms": int(self.dc_win.value()),
        "dc_hop_ms": int(self.dc_hop.value()),
                "whisper_model": self.whisper.currentData(),
                "overlay_opacity": round(self.opacity.value(), 2),
                "font_size": int(self.font_size.value()),
                "auto_hide_seconds": int(self.auto_hide.value()),
                "mask_opacity": round(self.mask_slider.value() / 100.0, 2),
                "rvc_f0_key": int(self.rvc_key.value()),
                "rvc_f0_method": self.rvc_f0.currentData(),
                "rvc_index_rate": round(self.rvc_index.value() / 100.0, 2),
                "rvc_protect": round(self.rvc_protect.value() / 100.0, 2),
                "rvc_rms_mix": round(self.rvc_rms.value() / 100.0, 2),
                "device": self.device_box.currentData() or "auto",
                "tts": bool(self.cfg.get("tts", True)),
                "game_enabled": bool(self.game_auto.isChecked()),
                "game_hotkey": self.hot_game.text().strip() or "f8",
                "game_roi": [int(v) for v in self._game_roi],
                "game_roi_rel": [float(v) for v in self._game_roi_rel],
                "game_out_roi": [int(v) for v in self._game_out_roi],
                "game_font_px": int(self.game_font_px.value()),
                "game_anchor": self.game_anchor.currentData() or "below",
                "game_size_ratio": round(float(self.game_size.value()), 2),
            "game_tts": bool(self.game_tts.isChecked()),
            "game_voice_id": str(self.game_voice.currentData() or ""),
                "game_text_color": self._game_color,
                "game_bg_alpha": round(self.game_bg.value() / 100.0, 2),
                "game_opacity": round(self.game_op.value() / 100.0, 2),
                "game_outline": bool(self.game_outline.isChecked()),
                "game_fps": int(self.game_fps.value()),
                "game_only_foreground": bool(self.game_fg.isChecked()),
                "game_window_title": self.game_win.text().strip(),
                "game_auto_borderless": bool(self.game_borderless.isChecked()),
                "hotwords_before": parse_hotwords_text(self.hotwords_edit.toPlainText()),
                "hotkey_subtitle": self.subtitle_hotkey.combo() or "ctrl+alt+d",
                "subtitle_history_max": int(self.subtitle_history.value()),
                "hotwords_after": parse_hotwords_text(self.hotwords_after_edit.toPlainText()),
                "game_target_lang": self.cfg.get("game_target_lang", "auto"),
            }
        )
        return cfg

    def _form_with_note(self, label: str, widget: QWidget, note: QLabel) -> QFormLayout:
        """辅助函数：组合表单项和底部说明。"""
        fl = QFormLayout()
        fl.setSpacing(8)
        fl.addRow(label, widget)
        fl.addRow("", note)
        return fl

    def accept(self):
        cfg = self.result_cfg()
        combos = [
            cfg["hotkey_capture"],
            cfg["hotkey_clipboard"],
            cfg["hotkey_show_hide"],
            cfg["hotkey_speech"],
            cfg["hotkey_subtitle"],
            cfg["game_hotkey"],
        ]
        dup = [c for c in set(combos) if combos.count(c) > 1]
        if dup:
            QMessageBox.warning(
                self, "热键重复", "这几个功能用了同一个热键：" + "、".join(dup) + "\n请改成不同的组合。"
            )
            return
        if not config.save_settings(cfg):
            QMessageBox.warning(self, "保存失败", "设置写不进 " + str(config.settings_path()))
            return
        super().accept()
