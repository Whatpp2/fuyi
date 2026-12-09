"""浮译主程序：托盘、热键、截图/剪贴板翻译、语音翻译、悬浮窗。"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

try:
    import keyboard as kb
except Exception:  # 极少数环境无该模块
    kb = None

from . import capture, config, engine, ocr, speech, talk
from .game import GameMode
from .game_fixer import GameFixer
from .game_fixer_ui import GameFixerDialog
from .overlay import Overlay
from .selector import RegionSelector
from .settings_ui import SettingsDialog
from .subtitle import SubtitleRecorder
from .subtitle_window import SubtitleWindow

log = logging.getLogger("fuyi.main")

SERVER_NAME = "Fuyi-single-instance-7f3a"

_HOTKEY_MODS = {"ctrl", "control", "alt", "shift", "windows", "win", "meta"}


def _hotkey_ok(combo: str) -> bool:
    """合法性：必须有且只有一个非修饰键；单键只允许 F1–F24（单字母/数字会与打字冲突）。"""
    parts = [p for p in (combo or "").strip().lower().split("+") if p]
    if not parts or all(p in _HOTKEY_MODS for p in parts):
        return False
    keys = [p for p in parts if p not in _HOTKEY_MODS]
    if len(keys) != 1:
        return False
    if len(parts) > 1:
        return True
    k = keys[0]
    return len(k) > 1 and k.startswith("f") and k[1:].isdigit()


def make_icon() -> QIcon:
    # 优先用 assets/fuyi.ico（安装包、托盘、窗口共用同一套图）
    ico = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fuyi.ico")
    if os.path.exists(ico):
        icon = QIcon(ico)
        if not icon.isNull():
            return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#16a34a"))
    p.drawEllipse(2, 2, 60, 60)
    p.setPen(QColor("#ffffff"))
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(36)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, "译")
    p.end()
    return QIcon(pm)


class Fuyi(QObject):
    sigResult = Signal(str, str, str)
    sigPartial = Signal(str, str)  # 原文, 译文, 状态
    sigError = Signal(str)
    sigSpeechError = Signal(str)
    hkCapture = Signal()
    hkClipboard = Signal()
    hkToggle = Signal()
    hkSpeech = Signal()
    hkGame = Signal()
    hkSubtitle = Signal()
    hkTalk = Signal()
    hkCancel = Signal()

    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        self.cfg = config.load_settings()
        self.overlay = Overlay(self.cfg)
        self.overlay.tts.progress.connect(self.overlay.show_note)
        self.overlay.hide()
        self._selector: RegionSelector | None = None
        self._game_selector: RegionSelector | None = None
        self._busy = False          # 截图/剪贴板识别翻译中
        self._speech_busy = False   # 语音转写中
        self._game_last_spoken = ""  # 游戏自动朗读去重
        self._capture_restore = False
        self._pick_then_start = False
        self.recorder = speech.Recorder()
        self.subtitle_window = SubtitleWindow(self.cfg)
        self.subtitle_recorder = SubtitleRecorder(self.cfg, self.subtitle_window)
        self.subtitle_recorder.segment_ready.connect(
            self.subtitle_window.append_text, Qt.QueuedConnection
        )
        self.subtitle_window.pause_clicked.connect(self._on_subtitle_pause)
        self.subtitle_window.clear_clicked.connect(self._on_subtitle_clear)
        self.subtitle_window.close_clicked.connect(self._on_subtitle_close)
        self.talk = talk.TalkTranslator(self.cfg)
        self.talk.result.connect(self._on_talk_result)
        self.talk.status.connect(self._on_talk_status)
        self.talk.failed.connect(self._on_speech_error)
        self.direct = None  # 直通变声（低延迟，只改音色）
        self.game = GameMode(self.cfg)
        self.game.sigError.connect(self._on_game_error)
        self.game.sigHint.connect(self._on_game_hint)
        self.game.sigRunning.connect(self._sync_game_text)
        self.game.sigDone.connect(self._on_game_done)  # 游戏译文自动朗读
        self.fixer = GameFixer(config.data_dir() / "game_fixer")

        self.sigResult.connect(self._on_result)
        self.sigPartial.connect(self.overlay.show_partial)
        self.sigError.connect(self._on_error)
        self.sigSpeechError.connect(self._on_speech_error)
        self.hkCapture.connect(self.start_capture)
        self.hkClipboard.connect(self.translate_clipboard)
        self.hkToggle.connect(self.toggle_overlay)
        self.hkSpeech.connect(self.toggle_speech)
        self.hkSubtitle.connect(self.toggle_subtitle)
        self.hkGame.connect(self.toggle_game)
        self.hkTalk.connect(self.toggle_talk)
        self.hkCancel.connect(self._on_cancel_hotkey)
        self.overlay.speechRequested.connect(self.toggle_speech)
        self.overlay.captureRequested.connect(self.start_capture)
        self.overlay.stopSpoken.connect(self.stop_spoken)

        self._build_tray()
        self.overlay.shown.connect(self._sync_toggle_text)
        self.overlay.hidden.connect(self._sync_toggle_text)
        self._register_hotkeys(self.cfg)
        self._sync_toggle_text()
        self._sync_speech_text()
        self._sync_game_text(False)
        if self.cfg.get("game_enabled"):
            QTimer.singleShot(800, self._autostart_game)
        # 选了 RVC 音色时，后台先把模型加载 + 预热好，避免第一句要等 10 秒
        if str(self.cfg.get("voice_id") or "").startswith("rvc:"):
            QTimer.singleShot(2500, self._prewarm_rvc)

        # OCR 引擎也后台预热：第一次框选不再额外等模型加载（约 0.5-1s）
        def _warm_ocr():
            try:
                from . import ocr

                ocr.warmup()
            except Exception:
                pass

        threading.Thread(target=_warm_ocr, daemon=True).start()

    def _prewarm_rvc(self):
        name = str(self.cfg.get("voice_id") or "")[4:]
        if not name:
            return

        def work():
            try:
                from .rvc_engine import scan_models
                from .voice import rvc_models_dir

                models = {m["name"]: m for m in scan_models(rvc_models_dir())}
                model = models.get(name)
                if model is None:
                    log.warning("RVC 预热跳过：找不到音色 %s", name)
                    return
                engine = self.overlay.tts._rvc()
                engine.load(model["pth"], model["index"])
                log.info("RVC 后台预热完成：%s（设备 %s）", name, engine.device)
            except Exception as e:
                log.warning("RVC 后台预热失败：%s", e)

        threading.Thread(target=work, daemon=True).start()

    def _autostart_game(self):
        r = self.game.roi()
        if r.width() >= 20 and r.height() >= 10:
            self.game.start()
            # 自动开启后必须明确告知，否则用户进游戏按 F8 会把它「关掉」，看起来就是全屏无效
            try:
                self.tray.showMessage(
                    "浮译 · 游戏贴字",
                    "游戏贴字已在运行（按 F8 关闭；想手动开关就取消勾选「启动时自动开启」）",
                    QSystemTrayIcon.Information,
                    6000,
                )
            except Exception:
                pass
        else:
            self.sigError.emit("游戏贴字已开启但还没框选文字区域：托盘 → 框选游戏文字区域…")

    # ---------- 托盘 ----------
    def _build_tray(self):
        self.tray = QSystemTrayIcon(make_icon(), self)
        self.tray.setToolTip("浮译 · 截屏/剪贴板/语音翻译")

        menu = QMenu()
        menu.addAction("截屏翻译").triggered.connect(self.start_capture)
        menu.addAction("翻译剪贴板").triggered.connect(self.translate_clipboard)
        self.act_speech = menu.addAction("语音翻译")
        self.act_speech.triggered.connect(self.toggle_speech)
        self.act_talk = menu.addAction("对讲变声（中↔英）")
        self.act_talk.triggered.connect(self.toggle_talk)
        self.act_subtitle = menu.addAction("实时字幕")
        self.act_subtitle.triggered.connect(self.toggle_subtitle)
        menu.addSeparator()
        self.act_game = menu.addAction("游戏实时翻译")
        self.act_game.setCheckable(True)
        self.act_game.triggered.connect(self.toggle_game)
        menu.addAction("框选游戏文字区域…").triggered.connect(self.pick_game_roi)
        menu.addAction("框选译文字幕区域…").triggered.connect(self.pick_game_out_roi)
        menu.addAction("以管理员身份重启").triggered.connect(self.restart_elevated)
        menu.addAction("让游戏切窗口化（Alt+Enter）").triggered.connect(self.force_borderless)
        menu.addAction("游戏全屏修复工具…").triggered.connect(self.open_game_fixer)
        menu.addAction("游戏模式自检…").triggered.connect(self.game_selfcheck)
        menu.addSeparator()
        self.act_toggle = menu.addAction("显示悬浮窗")
        self.act_toggle.triggered.connect(self.toggle_overlay)
        menu.addAction("设置…").triggered.connect(self.open_settings)
        menu.addSeparator()
        menu.addAction("退出").triggered.connect(self.quit)

        self.menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self._update_tray_tip()
        self.tray.show()

    def _update_tray_tip(self):
        c = self.cfg
        self.tray.setToolTip(
            f"浮译 · 截屏 {c.get('hotkey_capture')} · 剪贴板 {c.get('hotkey_clipboard')}"
            f" · 语音 {c.get('hotkey_speech')} · 字幕 {c.get('hotkey_subtitle')}"
        )

    def _sync_toggle_text(self):
        self.act_toggle.setText("隐藏悬浮窗" if self.overlay.isVisible() else "显示悬浮窗")

    def _sync_speech_text(self, recording: bool | None = None):
        if recording is None:
            recording = self.recorder.recording
        hot = self.cfg.get("hotkey_speech") or "shift+t"
        self.act_speech.setText(
            "结束录音并翻译" if recording else f"语音翻译（{hot}，再按一次结束）"
        )

    def _sync_subtitle_text(self, running: bool | None = None):
        if running is None:
            running = self.subtitle_recorder.is_running
        hot = self.cfg.get("hotkey_subtitle") or "ctrl+alt+d"
        self.act_subtitle.setChecked(bool(running))
        self.act_subtitle.setText(
            "关闭实时字幕" if running else f"实时字幕（{hot}，再按一次关闭）"
        )

    def _sync_game_text(self, running: bool | None = None):
        if running is None:
            running = self.game.is_running()
        hot = self.cfg.get("game_hotkey") or "f8"
        self.act_game.setChecked(bool(running))
        self.act_game.setText("关闭游戏实时翻译" if running else f"游戏实时翻译（{hot}）")

    def toggle_game(self, *_):
        """托盘/热键都走这里：开→关，关→开。"""
        if self.game.is_running():
            self.game.stop()
            # 明确告诉用户「刚才是关掉」，否则在游戏里按 F8 会误以为没生效
            try:
                self.tray.showMessage(
                    "浮译 · 游戏贴字", "已关闭游戏贴字（再按 F8 开启）", QSystemTrayIcon.Information, 3000
                )
            except Exception:
                pass
        else:
            if not (self.game.roi().width() >= 20 and self.game.roi().height() >= 10):
                # 没有区域时别只弹错误：直接拉起框选，用户在游戏里按一下就顺手框了
                log.info("游戏模式：未设置文字区域，自动打开框选")
                try:
                    self.tray.showMessage(
                        "浮译 · 游戏贴字",
                        "还没框选文字区域：现在拖动鼠标框住游戏里的对白，框完自动开始",
                        QSystemTrayIcon.Information,
                        4000,
                    )
                except Exception:
                    pass
                self._pick_then_start = True
                self.pick_game_roi()
                self._sync_game_text(False)
                return
            if self.game.start():
                try:
                    self.tray.showMessage(
                        "浮译 · 游戏贴字", "已开启游戏贴字（按 F8 关闭）", QSystemTrayIcon.Information, 3000
                    )
                except Exception:
                    pass
        self._sync_game_text()

    def pick_game_roi(self):
        """框选游戏文字区域（游戏里文字的位置），不依赖设置对话框。"""
        was_running = self.game.is_running()
        self.game.stop()
        self._sync_game_text(False)
        if self._game_selector is not None:
            try:
                self._game_selector.close()
            except Exception:
                pass
            self._game_selector = None
        sel = RegionSelector(mask_opacity=0.3)
        self._game_selector = sel

        def done(rect):
            self._game_selector = None
            self.cfg["game_roi"] = [rect.x(), rect.y(), rect.width(), rect.height()]
            # 先 set_roi：它会同时算出归一化坐标，之后一起存盘（换全屏分辨率也不跑位）
            self.game.set_roi(rect)
            rel = self.game.cfg.get("game_roi_rel")
            if rel:
                self.cfg["game_roi_rel"] = list(rel)
            try:
                config.save_settings(self.cfg)
            except Exception:
                log.exception("保存游戏文字区域失败")
            self.tray.showMessage(
                "浮译",
                f"游戏文字区域已设为 {rect.width()}×{rect.height()}（托盘里可随时重选）",
                QSystemTrayIcon.Information,
                4000,
            )
            # 从 F8 直接拉起的框选：框完立刻开始贴字，不用再按一次
            if was_running or self._pick_then_start:
                self._pick_then_start = False
                if self.game.start():
                    self._sync_game_text(True)

        def cancelled():
            self._game_selector = None
            self._pick_then_start = False
            if was_running:
                self.game.start()
                self._sync_game_text(True)

        sel.regionSelected.connect(done)
        sel.cancelled.connect(cancelled)
        sel.show()
        sel.raise_()
        sel.activateWindow()

    def pick_game_out_roi(self):
        """框选「译文字幕区域」：框多大，译文就只在这块里换行排版。"""
        was_running = self.game.is_running()
        self.game.stop()
        self._sync_game_text(False)
        if self._game_selector is not None:
            try:
                self._game_selector.close()
            except Exception:
                pass
            self._game_selector = None
        sel = RegionSelector(mask_opacity=0.3)
        self._game_selector = sel

        def done(rect):
            self._game_selector = None
            self.cfg["game_out_roi"] = [rect.x(), rect.y(), rect.width(), rect.height()]
            try:
                config.save_settings(self.cfg)
            except Exception:
                log.exception("保存译文字幕区域失败")
            self.game.reload(self.cfg)
            self.tray.showMessage(
                "浮译",
                f"译文字幕区域已设为 {rect.width()}×{rect.height()}（设置里可清除）",
                QSystemTrayIcon.Information,
                4000,
            )
            try:
                self.talk.cfg = dict(self.cfg)
            except Exception:  # noqa: BLE001
                log.debug("同步对讲配置失败", exc_info=True)
            if was_running:
                self.game.start()
                self._sync_game_text(True)

        def cancelled():
            self._game_selector = None
            if was_running:
                self.game.start()
                self._sync_game_text(True)

        sel.regionSelected.connect(done)
        sel.cancelled.connect(cancelled)
        sel.show()
        sel.raise_()
        sel.activateWindow()

    def _on_cancel_hotkey(self):
        """全局 Esc：关掉所有还活着的框选遮罩（包括引用丢失的孤儿窗口）。"""
        from PySide6.QtWidgets import QApplication

        for w in QApplication.topLevelWidgets():
            if isinstance(w, RegionSelector) and w.isVisible():
                try:
                    w.cancel()
                except Exception:
                    log.exception("Esc 取消框选失败")
        self._selector = None
        self._game_selector = None

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self.toggle_overlay()

    # ---------- 热键 ----------
    _TYPING_KEYS = set("abcdefghijklmnopqrstuvwxyz0123456789-=[]\\;',./`")

    def _register_hotkeys(self, cfg: dict):
        if kb is None:
            log.warning("keyboard 模块不可用，全局热键关闭")
            self.sigError.emit("全局热键不可用：没有安装 keyboard 模块（托盘菜单仍可用）")
            return
        try:
            kb.unhook_all()
        except Exception:
            pass
        pairs = [
            (cfg.get("hotkey_capture") or "ctrl+alt+q", self.hkCapture),
            (cfg.get("hotkey_clipboard") or "ctrl+alt+c", self.hkClipboard),
            (cfg.get("hotkey_show_hide") or "ctrl+alt+h", self.hkToggle),
            (cfg.get("game_hotkey") or "f8", self.hkGame),
            (cfg.get("hotkey_subtitle") or "ctrl+alt+d", self.hkSubtitle),
            (cfg.get("hotkey_talk") or "ctrl+alt+t", self.hkTalk),
        ]
        failed = []
        for combo, sig in pairs:
            if not _hotkey_ok(combo):
                log.warning("跳过不合法热键：%s（单字母或纯修饰键会与打字冲突）", combo)
                failed.append(f"{combo}（不合法）")
                continue
            try:
                kb.add_hotkey(combo, sig.emit, suppress=False)
            except Exception as e:
                log.warning("热键注册失败 %s: %s", combo, e)
                failed.append(combo)
        self._register_speech_hotkey(cfg.get("hotkey_speech") or "shift+t", failed)
        log.info(
            "已注册热键：%s",
            "、".join([f"{c}" for c, _ in pairs] + [cfg.get("hotkey_speech") or "shift+t", "esc"]),
        )
        # Esc 取消框选：托盘程序没有前台焦点，Qt 收不到键，只能走全局钩子
        try:
            kb.on_press_key("esc", lambda _e: self.hkCancel.emit(), suppress=False)
        except Exception as e:
            log.warning("Esc 取消热键注册失败：%s", e)
        if failed:
            self.sigError.emit("热键注册失败：" + "、".join(failed) + "（可能被其他软件占用，可在设置里改）")

    def _register_speech_hotkey(self, combo: str, failed: list):
        """语音热键：纯字母/数字组合（如 shift+t）必须按住 0.3 秒，避免打字误触；带 ctrl/alt 的组合按下即触发。"""
        combo = (combo or "").strip().lower()
        if not combo:
            return
        if not _hotkey_ok(combo):
            log.warning("跳过不合法语音热键：%s", combo)
            failed.append(f"{combo}（不合法）")
            return
        parts = [p.strip() for p in combo.split("+") if p.strip()]
        key = parts[-1]
        mods = set(parts[:-1])
        # 带 ctrl/alt/win 的组合、或非字母数字键，直接交给 keyboard 原生解析：
        # 原生解析会把 "." ";" 等标点换成正确的键名，避免自定义比较 e.name 对不上（如 ctrl+. 无效）。
        if mods & {"ctrl", "alt", "windows"} or key not in self._TYPING_KEYS:
            try:
                kb.add_hotkey(combo, self.hkSpeech.emit, suppress=False)
            except Exception as e:
                log.warning("语音热键注册失败 %s: %s", combo, e)
                failed.append(combo)
            return
        self._sp_down = None
        # 只有「纯字母/数字键 + 不含 ctrl/alt/win」的组合才需要按住，避免打字误触；
        # ctrl/alt 组合键正常打字不会出现，按下即触发。
        self._sp_hold = key in self._TYPING_KEYS and not (mods & {"ctrl", "alt", "windows"})

        def on_key(e):
            try:
                if e.event_type not in ("down", "up"):
                    return
                name = (e.name or "").lower()
                # Shift+T 送来的是大写 T，统一转小写再比
                if name != key:
                    return
                if e.event_type == "down":
                    held = set()
                    for m in ("ctrl", "alt", "shift", "windows"):
                        try:
                            if kb.is_pressed(m):
                                held.add(m)
                        except Exception:
                            pass
                    if held != mods:
                        return
                    if self._sp_hold:
                        if self._sp_down is None:
                            self._sp_down = time.time()
                    else:
                        self.hkSpeech.emit()
                else:
                    if self._sp_down is not None and time.time() - self._sp_down >= 0.3:
                        self.hkSpeech.emit()
                    self._sp_down = None
            except Exception:
                log.exception("语音热键回调异常")

        try:
            kb.hook(on_key, suppress=False)
        except Exception as e:
            log.warning("语音热键注册失败 %s: %s", combo, e)
            failed.append(combo)

    # ---------- 成功 / 失败（主线程） ----------
    def _on_result(self, source: str, target: str, note: str):
        # note 以「语音」开头的是语音转写链路，别去清截图翻译的 _busy
        if note.startswith("语音"):
            self._speech_busy = False
        else:
            self._busy = False
        self.overlay.show_result(source, target, note)

    def _on_error(self, msg: str):
        self._busy = False
        self.overlay.show_error(msg)

    def _on_speech_error(self, msg: str):
        self._speech_busy = False
        self.overlay.show_error(msg)

    # ---------- 截屏翻译 ----------
    def stop_spoken(self):
        """弹窗「⏹ 停止」：原文/译文共用同一个 TtsEngine，一次 stop 全停。"""
        try:
            self.overlay.tts.stop()
        except Exception:
            log.debug("停止朗读失败", exc_info=True)
        self.overlay.show_note("已停止朗读（原文 / 译文的声音都停了）")

    def start_capture(self):
        # 万一上次框选异常残留了遮罩，先全部收掉，避免「新的点不动、旧的关不掉」
        from PySide6.QtWidgets import QApplication

        for w in QApplication.topLevelWidgets():
            if isinstance(w, RegionSelector) and w.isVisible():
                try:
                    w.cancel()
                except Exception:
                    pass
        if self._busy:
            self.overlay.show_progress("还在处理上一条…", "稍等")
            return
        if self._selector is not None:
            try:
                self._selector.close()
            except Exception:
                pass
            self._selector = None
        self._capture_restore = self.overlay.isVisible() or self.overlay.has_content()
        self.overlay.hide()
        sel = RegionSelector(mask_opacity=self.cfg.get("mask_opacity", 0.45))
        self._selector = sel
        sel.regionSelected.connect(self._on_region)
        sel.cancelled.connect(self._on_capture_cancelled)
        sel.show()
        sel.raise_()
        sel.activateWindow()

    def _hotkey_label(self, name: str) -> str:
        combo = (self.cfg.get(name) or "").strip()
        if not combo:
            return ""
        return "+".join(p.upper() if len(p) == 1 else p.capitalize() for p in combo.split("+"))

    def _on_capture_cancelled(self):
        self._selector = None
        # 取消框选后把之前的内容/窗口还回来，否则用户会觉得窗口凭空消失了
        if self._capture_restore:
            self.overlay.show()
        else:
            tip = self._hotkey_label("hotkey_capture") or "Ctrl+Alt+Q"
            self.overlay.show_hint(f"把鼠标拖到要翻译的文字上，按 {tip} 截图翻译")

    def _on_region(self, rect):
        self._selector = None
        QTimer.singleShot(60, lambda: self._grab_and_translate(rect))

    def _grab_and_translate(self, rect):
        if self._busy:
            log.info("上一条仍在处理，忽略新的截图")
            return
        try:
            img = capture.grab_logical(rect)
        except Exception as e:
            log.exception("截图失败")
            self.sigError.emit(f"截图失败：{e}")
            return
        self._busy = True
        self.overlay.show_progress("识别中…", "OCR")
        self._pipeline(img=img)

    # ---------- 剪贴板翻译 ----------
    def translate_clipboard(self):
        text = QGuiApplication.clipboard().text().strip()
        if not text:
            self.sigError.emit("剪贴板是空的，先复制一段文字")
            return
        if self._busy:
            log.info("上一条仍在处理，忽略剪贴板请求")
            return
        self._busy = True
        self.overlay.show_progress("翻译中…", "剪贴板")
        self._pipeline(text=text)

    # ---------- 语音翻译 ----------
    # ---------- 对讲变声（中↔英） ----------
    def _direct_running(self) -> bool:
        return self.direct is not None and getattr(self.direct, "_running", False)

    def toggle_talk(self):
        direct_mode = (self.cfg.get("talk_mode") or "translate") == "direct"
        try:
            if direct_mode:
                if self._direct_running():
                    self.direct.stop()
                    self.direct = None
                else:
                    if self.recorder.recording:
                        self.recorder.stop()
                        self._sync_speech_text(False)
                        self.overlay.set_speech_recording(False)
                        log.info("直通变声开启，已停掉语音翻译")
                    if self.talk.is_running():
                        self.talk.stop()
                    from .voice_changer import RealtimeChanger

                    try:
                        from . import components

                        if not components.vbcable_installed():
                            self.tray.showMessage(
                                "浮译",
                                "没装虚拟声卡：变声现在只能自己听到。设置 → 下载设置区 → 安装 VB-CABLE，装完一键配置。",
                                self.tray.icon(), 6000,
                            )
                    except Exception:
                        pass
                    self.direct = RealtimeChanger(
                        self.cfg, on_status=self._on_talk_status,
                        on_error=lambda m: self.sigError.emit(m),
                    )
                    self.direct.start()
            elif self.talk.is_running():
                self.talk.stop()
            else:
                # 麦克风是独占资源：先停掉正在进行的语音翻译录音，避免两边抢设备
                if self.recorder.recording:
                    self.recorder.stop()
                    self._sync_speech_text(False)
                    self.overlay.set_speech_recording(False)
                    self.overlay.show_note("已停掉语音翻译，开始对讲变声")
                if self._direct_running():
                    self.direct.stop()
                    self.direct = None
                self.talk.cfg = dict(self.cfg)
                self.talk.start()
        except Exception as e:
            log.exception("变声器启动失败")
            if direct_mode:
                try:
                    self.tray.showMessage("浮译", f"变声器启动失败：{e}", self.tray.icon(), 4000)
                except Exception:
                    pass
            else:
                self.sigError.emit(f"对讲变声启动失败：{e}")
        self._sync_talk_text()

    def _sync_talk_text(self):
        act = getattr(self, "act_talk", None)
        if act is not None:
            running = self.talk.is_running() or self._direct_running()
            direct = (self.cfg.get("talk_mode") or "translate") == "direct"
            act.setText("关闭" + ("直通变声" if direct else "对讲变声") if running
                        else ("直通变声（低延迟变声）" if direct else "对讲变声（中↔英）"))

    def _talk_is_direct(self) -> bool:
        return (self.cfg.get("talk_mode") or "translate") == "direct"

    def _on_talk_status(self, msg: str):
        log.info("%s", msg)
        if self._talk_is_direct():
            # 变声器是「挂后台」的功能：只更新托盘提示，不弹悬浮窗打扰
            try:
                self.tray.setToolTip(f"浮译 · {msg}")
            except Exception:
                pass
            return
        if self.overlay.isVisible():
            self.overlay.show_note(msg)
        else:
            self.overlay.show_hint(msg)

    def _on_talk_result(self, src: str, dst: str):
        if self.cfg.get("talk_show_subtitle", True):
            self.overlay.show_result(src, dst, "对讲变声")

    def toggle_speech(self):
        if self._speech_busy:
            self.overlay.show_progress("还在识别上一条语音…", "稍等")
            return
        if not self.recorder.recording:
            # 对讲变声也在占用麦克风，先把它停掉
            if self.talk.is_running():
                self.talk.stop()
            if self._direct_running():
                self.direct.stop()
                self.direct = None
                self._sync_talk_text()
                log.info("语音翻译开始，先停掉对讲变声")
            source = self.cfg.get("audio_source", "both")
            try:
                self.recorder.start(source)
            except Exception as e:
                log.warning("录音打不开：%s", e)
                self.sigError.emit(f"录音打不开：{e}")
                self._sync_speech_text(False)
                self.overlay.set_speech_recording(False)
                return
            self._sync_speech_text(True)
            self.overlay.set_speech_recording(True)
            name = {"mic": "麦克风", "system": "系统声音", "both": "麦克风+系统声音"}.get(source, source)
            note = "再按一次热键结束"
            if self.recorder.warnings:
                note = "；".join(self.recorder.warnings)
            self.overlay.show_progress(f"🎤 正在听…（{name}）", note)
            return

        audio = self.recorder.stop()
        self._sync_speech_text(False)
        self.overlay.set_speech_recording(False)
        self._speech_busy = True
        cfg = dict(self.cfg)
        model = cfg.get("whisper_model", "base") or "base"
        if not speech.model_ready(model):
            mb = int(speech._MODEL_BYTES.get(model, 74e6) / 1e6)
            self.overlay.show_progress(
                f"首次使用 {model} 模型：正在下载（约 {mb} MB）…",
                "下载完会自动继续识别，期间请稍等",
            )
            log.info("语音模型 %s 未就绪，开始下载", model)
        else:
            self.overlay.show_progress("识别中…", f"Whisper {model} 正在转写")

        def work():
            try:
                text = speech.transcribe(
                    audio,
                    cfg.get("whisper_model", "base"),
                    cfg.get("device", "auto") or "auto",
                )
                if not text:
                    self.sigSpeechError.emit(
                        "没听到清晰的声音。若开会/看视频，把「声音来源」改成「仅系统声音」再试。"
                    )
                    return
                out, used = engine.translate_info(text, cfg)
                self.sigResult.emit(text, out, f"语音 · {used}")
            except Exception as e:
                log.exception("语音识别失败")
                self.sigSpeechError.emit(f"语音识别失败：{e}")

        threading.Thread(target=work, daemon=True).start()

    # ---------- 实时字幕 ----------
    def toggle_subtitle(self):
        if self.subtitle_recorder.is_running:
            self.subtitle_recorder.stop()
            self.subtitle_window.hide()
            log.info("实时字幕已关闭")
        else:
            source = self.cfg.get("audio_source", "both")
            ok = self.subtitle_recorder.start(source)
            if not ok:
                self.sigError.emit("实时字幕开启失败：录音设备不可用（详见日志）")
                self._sync_subtitle_text()
                return
            self.subtitle_window.show()
            log.info(f"实时字幕已开启（{source}）")
        self._sync_subtitle_text()

    def _on_subtitle_pause(self):
        """字幕窗「暂停」按钮回调：暂停时不再断句/转写/翻译（录音仍在跑，恢复即继续）。"""
        paused = self.subtitle_window.is_paused
        self.subtitle_recorder.set_paused(paused)
        state = "暂停" if paused else "继续"
        log.info(f"实时字幕 {state}")

    def _on_subtitle_clear(self):
        """字幕窗「清空」按钮回调"""
        self.subtitle_window.clear_text()
        log.info("字幕已清空")

    def _on_subtitle_close(self):
        """字幕窗「关闭」按钮回调"""
        self.subtitle_recorder.stop()
        self.subtitle_window.hide()
        self._sync_subtitle_text()
        log.info("实时字幕已关闭")

    # ---------- 公共流程 ----------
    def _on_game_done(self, rect, source: str, target: str, engine: str):
        """游戏模式出现一句新译文：若开了「自动朗读译文」就按游戏专用声音朗读。"""
        if not self.cfg.get("game_tts"):
            return
        text = (target or "").strip()
        if not text or text == self._game_last_spoken:
            return
        self._game_last_spoken = text
        vid = str(self.cfg.get("game_voice_id") or "").strip()
        self.overlay.tts.speak(text, force_voice=vid or None)

    def _on_game_error(self, message: str):
        """游戏模式的错误除了画在贴字层上，也写日志 + 弹托盘气泡。

        独占全屏时贴字层本身就看不见，托盘气泡是唯一能到达用户的提示渠道。
        """
        log.warning("游戏模式提示：%s", message)
        try:
            self.tray.showMessage("浮译 · 游戏模式", message, QSystemTrayIcon.Warning, 5000)
        except Exception:
            pass

    def _on_game_hint(self, message: str):
        if not message:
            return
        log.info("游戏模式状态：%s", message)
        if any(k in message for k in ("抓不到", "识别不到", "独占", "窗口化")):
            try:
                self.tray.showMessage("浮译 · 游戏模式", message, QSystemTrayIcon.Warning, 5000)
            except Exception:
                pass

    def restart_elevated(self):
        """以管理员身份重启（有些游戏/启动器是管理员权限，普通权限收不到热键）。"""
        import ctypes
        import sys
        from pathlib import Path

        try:
            exe = Path(sys.executable)
            pyw = exe.with_name("pythonw.exe") if exe.name.lower() == "python.exe" else exe
            run = Path(__file__).resolve().parents[1] / "run.py"
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", str(pyw), f'"{run}"', str(run.parent), 1
            )
            if rc > 32:
                log.info("已请求以管理员身份重启")
                QTimer.singleShot(400, self.quit)
            else:
                self.sigError.emit("以管理员身份重启被取消（UAC 未确认）")
        except Exception as e:
            log.exception("以管理员身份重启失败")
            self.sigError.emit(f"以管理员身份重启失败：{e}")

    def force_borderless(self):
        """托盘手动：给前台窗口发一次 Alt+Enter，把独占全屏切成窗口化。

        独占全屏下外部程序既截不到画面、也盖不上贴字层，只能让游戏自己切窗口化。
        """
        try:
            import keyboard as kb_mod

            kb_mod.send("alt+enter")
            log.info("托盘触发：已向前台发送 Alt+Enter")
            self.tray.showMessage(
                "浮译",
                "已发送 Alt+Enter。若游戏没切成窗口化，请在游戏设置里选「窗口化/无边框窗口化」。",
                QSystemTrayIcon.Information,
                5000,
            )
        except Exception as e:
            log.warning("发送 Alt+Enter 失败：%s", e)
            self.sigError.emit(f"发送 Alt+Enter 失败：{e}")

    def open_game_fixer(self):
        """打开游戏全屏修复工具对话框"""
        dialog = GameFixerDialog(self.fixer, parent=None)
        dialog.show()

    def game_selfcheck(self):
        """游戏模式一键自检：抓一帧 + OCR，把关键数据同时写日志和弹窗。

        用户说「全屏无效」时，这一条能直接区分：抓不到帧 / 抓到黑帧 / OCR 空 / 层被盖。
        """
        from PySide6.QtWidgets import QMessageBox

        from . import capture, game as game_mod, ocr

        r = self.game.roi()
        if r.width() < 20 or r.height() < 10:
            QMessageBox.warning(None, "游戏模式自检", "还没框选游戏文字区域。")
            return
        lines = [f"区域：({r.x()}, {r.y()}) {r.width()}×{r.height()}"]
        try:
            img = capture.grab_logical(r)
            mean = float(img.mean())
            lines.append(f"抓帧：{img.shape[1]}×{img.shape[0]}，帧均值 {mean:.1f}")
            try:
                mss_img = capture.grab_mss_logical(r)
                mss_mean = float(mss_img.mean()) if mss_img is not None else 0.0
                lines.append(f"mss 兜底抓帧均值：{mss_mean:.1f}（>1.5 说明换后端能救）")
                if mean < 1.5 and mss_mean >= 1.5:
                    img, mean = mss_img, mss_mean
                    lines.append("→ 已改用 mss 画面做 OCR")
            except Exception as e:
                lines.append(f"mss 兜底抓帧失败：{e}")
            try:
                dx_img = capture.grab_dxcam_logical(r)
                dx_mean = float(dx_img.mean()) if dx_img is not None else 0.0
                lines.append(f"dxcam 兜底抓帧均值：{dx_mean:.1f}（DXGI 桌面复制，无边框全屏常用）")
                if mean < 1.5 and dx_mean >= 1.5:
                    img, mean = dx_img, dx_mean
                    lines.append("→ 已改用 dxcam 画面做 OCR")
            except Exception as e:
                lines.append(f"dxcam 兜底抓帧失败：{e}")
            try:
                wg_img = capture.grab_wgc_logical(r)
                wg_mean = float(wg_img.mean()) if wg_img is not None else 0.0
                lines.append(f"WGC 按窗口抓帧均值：{wg_mean:.1f}（无边框全屏最可靠）")
                if mean < 1.5 and wg_mean >= 1.5:
                    img, mean = wg_img, wg_mean
                    lines.append("→ 已改用 WGC 画面做 OCR")
            except Exception as e:
                lines.append(f"WGC 按窗口抓帧失败：{e}")
            lines.append("黑帧（独占全屏 / 全屏优化）" if mean < 1.5 else "非黑帧")
            text = (ocr.ocr_image(img) or "").strip()
            lines.append(f"OCR：{len(text)} 字")
            if text:
                lines.append("识别内容：" + text[:120].replace("\n", " / "))
            else:
                try:
                    from pathlib import Path

                    import cv2

                    from .config import data_dir

                    p = Path(data_dir()) / "game_last.png"
                    cv2.imwrite(str(p), img)
                    lines.append(f"已存现场图：{p}")
                except Exception:
                    pass
        except Exception as e:
            lines.append(f"抓帧失败：{e}")
        lines.append(f"前台窗口：{game_mod.foreground_title()[:40] or '无'}")
        lines.append(f"前台全屏：{game_mod.foreground_fullscreen()}")
        lines.append(f"前台是否管理员：{game_mod.foreground_elevated()}（本程序管理员：{game_mod.self_elevated()}）")
        lines.append(f"贴字层可见：{self.game.layer.isVisible()}")
        for ln in lines:
            log.info("游戏自检：%s", ln)
        QMessageBox.information(None, "游戏模式自检", "\n".join(lines))

    def _pipeline(self, text: str | None = None, img=None):
        cfg = dict(self.cfg)

        def work():
            try:
                src = text if text is not None else ocr.ocr_image(img)
                src = (src or "").strip()
                if not src:
                    self.sigError.emit("没有识别到文字，换一块区域再试")
                    return
                self.sigPartial.emit(src, "识别完成，翻译中…")
                out, used = engine.translate_info(src, cfg)
                self.sigResult.emit(src, out, used)
            except Exception as e:
                log.exception("翻译失败")
                self.sigError.emit(str(e))

        threading.Thread(target=work, daemon=True).start()

    # ---------- 其它 ----------
    def toggle_overlay(self):
        if self.overlay.isVisible():
            self.overlay.hide()
        elif self.overlay.has_content():
            self.overlay.show()
            self.overlay.raise_()
        else:
            self.overlay.show_hint(f"把鼠标拖到要翻译的文字上，按 {self._hotkey_label("hotkey_capture") or "Ctrl+Alt+Q"} 截图翻译")

    def test_speak(self):
        """自检：复现「悬浮窗按键朗读」这条路径，用于排查没声音的问题。"""
        log.info("自检：显示悬浮窗并朗读测试句")
        self.overlay.show_result(
            "Hello, this is a playback self test.",
            "这是一次播放自检。",
            "自检",
        )
        if os.environ.get("FUYI_SELFTEST") == "2":
            from PySide6.QtTest import QTest

            log.info("自检：用真实鼠标事件点击「🔊 译文」并按「🔊 原文」")
            QTimer.singleShot(800, lambda: QTest.mouseClick(self.overlay._btn_speak_dst, Qt.LeftButton))
            QTimer.singleShot(6000, lambda: QTest.mouseClick(self.overlay._btn_speak_src, Qt.LeftButton))
            return
        self.overlay.tts.speak("这是一次播放自检。", force_voice=self.cfg.get("voice_id"))

    def open_settings(self):
        old_cfg = dict(self.cfg or {})
        dlg = SettingsDialog(engine=self.overlay.tts)
        if not dlg.exec():
            return
        self.cfg = config.load_settings()
        self.overlay.reload(self.cfg)
        # 直通变声正在跑：参数热更新，改完立刻生效（不用重开变声器）
        if self._direct_running():
            info = self.direct.reload(self.cfg)
            if info.get("voice_changed"):
                self.direct.stop()
                self.direct = None
                self.overlay.show_note("音色变了：按 Ctrl+. 重新开启变声")
            elif (self.cfg.get("talk_mode") or "translate") != "direct":
                self.direct.stop()
                self.direct = None
                self.overlay.show_note("已切到对讲变声模式，直通变声已停")
            else:
                self.overlay.show_note("变声参数已更新（立即生效）")
            log.info("直通变声参数热更新：%s", info)
        if old_cfg.get("device") != self.cfg.get("device"):
            # 运算设备改了：丢掉旧 RVC 引擎，下次朗读按新设备重建
            try:
                self.overlay.tts.reset_rvc()
            except Exception:
                log.debug("重置 RVC 引擎失败", exc_info=True)
            log.info("运算设备：%s -> %s（RVC 引擎下次朗读时重建）", old_cfg.get("device"), self.cfg.get("device"))
        self.game.reload(self.cfg)
        if getattr(self, "subtitle_recorder", None) is not None:
            try:
                self.subtitle_recorder.update_cfg(self.cfg)
            except Exception:
                log.debug("字幕配置同步失败", exc_info=True)
        win = getattr(self, "subtitle_window", None)
        if win is not None and hasattr(win, "reload"):
            win.reload(self.cfg)
        if self.cfg.get("game_enabled"):
            if self.game.roi().width() >= 20 and self.game.roi().height() >= 10:
                self.game.start()
            else:
                self.sigError.emit("游戏贴字已开启但还没框选文字区域：托盘 → 框选游戏文字区域…")
        else:
            self.game.stop()
        self._sync_game_text()
        self._register_hotkeys(self.cfg)
        self._update_tray_tip()
        self._sync_toggle_text()
        self._sync_speech_text()

    def quit(self):
        try:
            if getattr(self, "talk", None) is not None:
                self.talk.stop()
            if getattr(self, "direct", None) is not None:
                self.direct.stop()
                self.direct = None
        except Exception:  # noqa: BLE001
            log.debug("退出时停止对讲失败", exc_info=True)
        for fn in (self.game.stop, self.overlay.tts.stop, self.subtitle_recorder.stop):
            try:
                fn()
            except Exception:
                log.debug("退出收尾失败", exc_info=True)
        try:
            if self.recorder.recording:
                self.recorder.stop()
        except Exception:
            pass
        try:
            if kb is not None:
                kb.unhook_all()
        except Exception:
            pass
        self.tray.hide()
        self.app.quit()


def _notify_existing(timeout_ms: int = 500) -> bool:
    """连得上已有实例就通知它显示窗口，返回 True。"""
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(timeout_ms):
        return False
    sock.write(b"show")
    sock.waitForBytesWritten(timeout_ms)
    sock.disconnectFromServer()
    return True


def _make_single_instance() -> tuple[QLocalServer | None, bool]:
    """返回 (server, is_first)。

    Windows 下同名命名管道允许多个监听者，所以不能先 listen 再判断——
    必须先试着连接已有实例：连上了就是第二个进程，通知后退出；
    连不上才清理残留并 listen。否则会出现两个「第一实例」，热键双触发。
    """
    if _notify_existing():
        return None, False
    QLocalServer.removeServer(SERVER_NAME)  # 上次崩溃留下的残留
    server = QLocalServer()
    if server.listen(SERVER_NAME):
        return server, True
    return None, False


def main():
    config.setup_logging()
    app = QApplication(sys.argv)
    app.setApplicationName("Fuyi")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(make_icon())

    server, first = _make_single_instance()
    if not first:
        log.info("已有实例在运行，本次启动退出")
        return 0

    if not QSystemTrayIcon.isSystemTrayAvailable():
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(None, "浮译", "系统托盘不可用，无法运行。")
        return 1

    f = Fuyi(app)

    def on_new_connection():
        conn = server.nextPendingConnection()
        if conn is None:
            return

        def read():
            data = bytes(conn.readAll()).decode("utf-8", "ignore")
            if "show" in data:
                f.overlay.show_hint("浮译已经在运行（再次双击启动图标只会叫出这个窗口）")

        conn.readyRead.connect(read)

    server.newConnection.connect(on_new_connection)

    c = f.cfg
    f.tray.showMessage(
        "浮译已启动",
        f"{c.get('hotkey_capture')} 截屏翻译 · {c.get('hotkey_clipboard')} 翻译剪贴板 · "
        f"{c.get('hotkey_speech')} 语音翻译 · {c.get('hotkey_show_hide')} 显隐悬浮窗 · "
        f"{c.get('hotkey_subtitle')} 实时字幕",
        QSystemTrayIcon.Information,
        6000,
    )
    log.info("浮译启动")
    if os.environ.get("FUYI_SELFTEST"):
        log.info("自检模式启动")
        QTimer.singleShot(1500, f.test_speak)
    return app.exec()
