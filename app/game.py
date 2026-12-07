"""游戏实时翻译（galgame / 单机 3A）：固定区域抓帧 → OCR → 翻译 → 贴字层直接显示。

这个模块刻意**不做进程注入**：
- 只用一个全屏、点击穿透的透明层贴字，所以不影响游戏操作；
- 独占全屏游戏盖不住，需要把游戏设成「无边框窗口化」；
- 默认把译文画在原文区域下方（不与抓帧区域重叠），配合 WDA_EXCLUDEFROMCAPTURE
  避免「截到自己贴的字」。
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes

import numpy as np
from PySide6.QtCore import QObject, QRect, QTimer, Signal
from PySide6.QtGui import QGuiApplication

from . import capture, engine, ocr
from .game_overlay import GameLayer

log = logging.getLogger("fuyi.game")


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def foreground_title() -> str:
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        n = u.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value
    except Exception:
        return ""


def is_fullscreen_window(hwnd: int) -> bool:
    """某个窗口是否「全屏」（窗口矩形 ≈ 所在显示器矩形）。"""
    try:
        if not hwnd:
            return False
        u = ctypes.windll.user32
        r = wintypes.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(r)):
            return False
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        mon = u.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not u.GetMonitorInfoW(mon, ctypes.byref(mi)):
            return False
        m = mi.rcMonitor
        w, h = r.right - r.left, r.bottom - r.top
        mw, mh = m.right - m.left, m.bottom - m.top
        return abs(w - mw) <= 2 and abs(h - mh) <= 2
    except Exception:
        return False


def foreground_fullscreen() -> bool:
    """前台窗口是不是「全屏」。

    独占全屏的游戏：截屏可能是黑的，贴字层也会被盖住；无边框全屏（绝大多数
    galgame 的「全屏」）则两者都正常。用这个判断决定要不要提示用户切窗口化。
    """
    try:
        return is_fullscreen_window(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return False


def _process_elevated(pid: int) -> bool:
    """pid 对应的进程是否以管理员身份运行（查 TOKEN_ELEVATION）。"""
    try:
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            token = wintypes.HANDLE()
            if not ctypes.windll.advapi32.OpenProcessToken(
                h, 0x0008, ctypes.byref(token)  # TOKEN_QUERY
            ):
                return False
            try:
                val = wintypes.DWORD()
                size = wintypes.DWORD()
                ctypes.windll.advapi32.GetTokenInformation(
                    token, 20, ctypes.byref(val), ctypes.sizeof(val), ctypes.byref(size)
                )  # TokenElevation = 20
                return bool(val.value)
            finally:
                k.CloseHandle(token)
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def foreground_elevated() -> bool:
    """前台窗口所属进程是否以管理员运行（是的话普通权限的浮译抓不到键、也可能截不到）。"""
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return _process_elevated(int(pid.value))
    except Exception:
        return False


def self_elevated() -> bool:
    """当前进程（浮译）自己是否以管理员运行。"""
    try:
        return _process_elevated(ctypes.windll.kernel32.GetCurrentProcessId())
    except Exception:
        return False


class GameMode(QObject):
    sigDone = Signal(QRect, str, str, str)  # 区域, 原文, 译文, 引擎
    sigClear = Signal()
    sigError = Signal(str)
    sigRunning = Signal(bool)
    sigHint = Signal(str)  # 屏幕上的提示条（主线程更新贴字层）

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = dict(cfg or {})
        self.layer = GameLayer()
        self.layer.hide()
        self._roi = self._roi_from_cfg()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        # 独立的高频置顶定时器：全屏游戏会不停抢 Z 序，3fps 的抓帧间隔里
        # 贴字层很容易被压在下面（用户看到的就是「全屏不显示」）。
        self._top_timer = QTimer(self)
        self._top_timer.timeout.connect(self.layer.keep_top)
        # 线程池：避免每帧新建线程（高频场景资源浪费）
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fuyi_game")
        self._busy = False
        self._enabled = False
        self._last_sample = None
        self._last_text = ""
        self._last_out = ""
        self._misses = 0
        self._hidden_for_grab = False
        self._black = 0
        self._warned_fullscreen = False
        self._mss_tried = False
        self._borderless_ts = 0.0
        self._borderless_tries = 0
        self._dbg_ts = 0.0
        self.sigDone.connect(self._on_done)
        self.sigClear.connect(self.layer.clear)
        self.sigHint.connect(self.layer.show_hint)

    # ---------- 配置 ----------
    def _screen_for(self, rect: QRect):
        from PySide6.QtGui import QGuiApplication

        scr = QGuiApplication.screenAt(rect.center()) if rect.isValid() else None
        return scr or QGuiApplication.primaryScreen()

    def _roi_from_cfg(self) -> QRect:
        """优先用归一化坐标（换分辨率、全屏来回切也不会错位），否则用绝对坐标。"""
        rel = self.cfg.get("game_roi_rel") or []
        try:
            if len(rel) == 4 and float(rel[2]) > 0.02 and float(rel[3]) > 0.02:
                from PySide6.QtGui import QGuiApplication

                scr = QGuiApplication.primaryScreen()
                geo = scr.geometry() if scr else QRect(0, 0, 1920, 1080)
                x = geo.x() + int(round(float(rel[0]) * geo.width()))
                y = geo.y() + int(round(float(rel[1]) * geo.height()))
                w = int(round(float(rel[2]) * geo.width()))
                h = int(round(float(rel[3]) * geo.height()))
                return QRect(x, y, w, h)
        except Exception:
            log.debug("game_roi_rel 解析失败，回退绝对坐标", exc_info=True)

        r = self.cfg.get("game_roi") or [0, 0, 0, 0]
        try:
            return QRect(int(r[0]), int(r[1]), int(r[2]), int(r[3]))
        except Exception:
            return QRect()

    def reload(self, cfg: dict):
        self.cfg = dict(cfg or {})
        # 有绝对坐标就以它为准并重算归一化坐标：设置里重新框选后 rel 必须跟着变，
        # 否则旧 rel 会盖掉新选的区域（表现为「框了没反应」）。
        abs_roi = self.cfg.get("game_roi") or []
        try:
            abs_roi = [int(v) for v in abs_roi[:4]]
        except Exception:
            abs_roi = []
        if len(abs_roi) == 4 and abs_roi[2] >= 20 and abs_roi[3] >= 10:
            self.set_roi(QRect(abs_roi[0], abs_roi[1], abs_roi[2], abs_roi[3]))
        else:
            self._roi = self._roi_from_cfg()
        if self._enabled:
            self._apply_interval()
            if self._last_out:
                self.layer.set_block(self._roi, self._last_out.splitlines(), self.cfg)
            self._hidden_for_grab = False

    def set_roi(self, rect: QRect):
        self._roi = QRect(rect)
        # 同时记录归一化坐标：全屏切换分辨率后仍能贴合原位置
        try:
            geo = self._screen_for(self._roi).geometry()
            if geo.width() > 0 and geo.height() > 0:
                self.cfg["game_roi_rel"] = [
                    round((self._roi.x() - geo.x()) / geo.width(), 4),
                    round((self._roi.y() - geo.y()) / geo.height(), 4),
                    round(self._roi.width() / geo.width(), 4),
                    round(self._roi.height() / geo.height(), 4),
                ]
        except Exception:
            log.debug("计算 game_roi_rel 失败", exc_info=True)
        self._last_sample = None
        self._last_text = ""
        self._misses = 0

    def roi(self) -> QRect:
        return QRect(self._roi)

    def is_running(self) -> bool:
        return self._enabled

    # ---------- 启停 ----------
    def _apply_interval(self):
        fps = int(self.cfg.get("game_fps", 3) or 3)
        fps = max(1, min(10, fps))
        self._timer.start(max(120, int(1000 / fps)))

    def start(self) -> bool:
        if self._enabled:
            return True
        if self._roi.width() < 20 or self._roi.height() < 10:
            self.sigError.emit("还没框选游戏里的文字区域：右键托盘 →「框选游戏文字区域」")
            return False
        self._enabled = True
        self._busy = False
        self._last_sample = None
        self._last_text = ""
        self._misses = 0
        self._black = 0
        self._warned_fullscreen = False
        self._mss_tried = False
        self._borderless_tries = 0
        self._borderless_ts = 0.0
        # 一开启就显示贴字层（哪怕是空的 + 一行提示），否则用户在全屏游戏里
        # 什么都看不到，会以为「全屏无效」。这是之前全屏「无法显示」的直接原因之一。
        self.layer.show()
        self.layer.raise_()
        self.layer.keep_top()
        self.layer.show_hint("游戏模式已开 · 正在识别画面（F8 关闭）")
        # 区域太大时 OCR 会很慢（整屏 2~5 秒/次），用户会以为「没反应」，先提醒一句
        try:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                desk = screen.virtualGeometry()
                ratio = (self._roi.width() * self._roi.height()) / max(1, desk.width() * desk.height())
                if ratio > 0.45:
                    log.warning("游戏文字区域占屏幕 %.0f%%，过大会拖慢识别", ratio * 100)
                    self.sigHint.emit(
                        f"文字区域占了屏幕 {ratio*100:.0f}%，整屏识别很慢；建议只框对白那一块（托盘→框选）"
                    )
        except Exception:
            log.debug("区域比例检查失败", exc_info=True)
        self._apply_interval()
        self._top_timer.start(300)
        log.info("游戏模式启动：ROI=%s 层几何=%s", self._roi, self.layer.geometry())
        # 启动自检：立刻抓一帧，把「是否黑屏 / 前台窗口 / 是否全屏」写进日志，
        # 这样用户说「全屏无效」时能从日志直接判断卡在哪一层。
        try:
            probe = capture.grab_logical(self._roi)
            log.info(
                "启动自检：帧=%dx%d 均值=%.1f 前景=%r 全屏=%s 只认前台=%s",
                probe.shape[1], probe.shape[0], float(probe.mean()),
                foreground_title()[:32], foreground_fullscreen(),
                bool(self.cfg.get("game_only_foreground", True)),
            )
        except Exception as e:
            log.warning("启动自检抓帧失败：%s", e)
        try:
            if foreground_elevated() and not self_elevated():
                log.warning("前台窗口是管理员进程，当前浮译不是管理员")
                self.sigError.emit(
                    "前台游戏是「以管理员身份运行」的：普通权限的浮译收不到热键、"
                    "也可能截不到它的画面。请用托盘菜单「以管理员身份重启」后再试。"
                )
        except Exception:
            pass
        self.sigRunning.emit(True)
        return True

    def stop(self):
        if not self._enabled and not self.layer.isVisible():
            return
        self._enabled = False
        self._busy = False
        self._timer.stop()
        self._top_timer.stop()
        try:
            self.layer.clear()
            self.layer.show_hint("")
            self.layer.hide()
        except Exception:
            pass
        try:
            capture.stop_wgc_sessions()
        except Exception:
            pass
        log.info("游戏模式停止")
        self.sigRunning.emit(False)

    def toggle(self) -> bool:
        if self._enabled:
            self.stop()
            return False
        return self.start()

    # ---------- 抓帧循环 ----------
    def _tick(self):
        if not self._enabled or self._busy:
            return
        if self._roi.width() < 20 or self._roi.height() < 10:
            return

        if self.cfg.get("game_only_foreground", True):
            want = (self.cfg.get("game_window_title") or "").strip().lower()
            if want and want not in foreground_title().lower():
                self.layer.clear()
                self.sigHint.emit(f"等待「{want}」窗口在前台（当前：{foreground_title()[:24] or '无标题'}）")
                return

        # 全屏游戏（尤其无边框全屏的 galgame）会周期性抢到最上层，这里每次把贴字层顶回去
        self.layer.keep_top()

        # 贴字层已设 WDA_EXCLUDEFROMCAPTURE，抓帧不会拍到自己；
        # 之前「cover 模式先 hide 再抓」在异常/无变化路径下不恢复，译文会消失（已修）。
        self._grab_and_process()

    def _grab_and_process(self):
        if not self._enabled or self._busy:
            return
        try:
            img = capture.grab_logical(self._roi)
        except Exception as e:
            log.warning("抓帧失败：%s", e)
            return
        if img is None or getattr(img, "size", 0) == 0:
            return

        # 独占全屏：截回来是全黑，且前台窗口正好是满屏 —— 给出明确提示（可选自动切窗口化）
        frame_mean = float(img.mean())
        now = time.monotonic()
        if now - self._dbg_ts >= 2.0:
            self._dbg_ts = now
            try:
                log.info(
                    "诊断：ROI=(%d,%d,%d,%d) 帧均值=%.1f 前景=%r 全屏=%s 层可见=%s 已有译文=%d字",
                    self._roi.x(), self._roi.y(), self._roi.width(), self._roi.height(),
                    frame_mean, foreground_title()[:24], foreground_fullscreen(),
                    self.layer.isVisible(), len(self._last_text),
                )
            except Exception:
                log.debug("诊断日志写入失败", exc_info=True)
        # 真·全黑（纯黑屏）才会被当成「抓不到」：mean<1.0 且几乎无对比度。
        # 注意：galgame 的黑底字幕画面 mean 常见 2~5，不能一律当黑帧，否则会误报、
        # 甚至误按 Alt+Enter 改动游戏显示（用户明确要求不许动游戏）。
        frame_std = float(img.std())
        is_black = frame_mean < 1.0 and frame_std < 3.0
        if is_black:
            self._black += 1
            # ① 全黑先换抓帧后端：Qt(BitBlt) 抓不到「全屏优化 / 硬件覆盖层」的画面时，
            #    mss 的 CAPTUREBLT 有时还能拿到，试一次再判定。
            if self._black >= 2 and not self._mss_tried:
                self._mss_tried = True
                for name, fn in (
                    ("mss", capture.grab_mss_logical),
                    ("dxcam", capture.grab_dxcam_logical),
                    ("wgc", capture.grab_wgc_logical),
                ):
                    try:
                        alt = fn(self._roi)
                        alt_mean = float(alt.mean()) if alt is not None else 0.0
                        if alt is not None and alt.size and alt_mean >= 1.0:
                            img, frame_mean = alt, alt_mean
                            self._black = 0
                            log.info("Qt 抓屏全黑，改用 %s 抓到画面（均值 %.1f）", name, frame_mean)
                            break
                    except Exception:
                        log.debug("%s 兜底抓屏失败", name, exc_info=True)
            # ② 仍然是真黑：只提示，绝不自动按键改游戏显示（用户要求不动游戏）
            if frame_mean < 1.0 and float(img.std()) < 3.0:
                if time.monotonic() - self._borderless_ts >= 15.0:
                    self._borderless_ts = time.monotonic()
                    self.sigHint.emit("抓不到画面（全黑）· 独占全屏请切「窗口/无边框」并在托盘里看「游戏兼容性」指引")
                return
        else:
            self._black = 0
            self._mss_tried = False
            self._borderless_tries = 0

        # 变化检测：4 倍降采样后比较平均像素差，画面没动就不跑 OCR。
        # 例外：屏幕上还没有译文时不能一直等画面变化（galgame 文字框经常是静止的，
        # 第一帧 OCR 失败后就再也不重试了 —— 这是「全屏没反应」的另一个原因）。
        sample = img[::4, ::4].astype(np.int16)
        if self._last_sample is not None and self._last_sample.shape == sample.shape:
            if float(np.abs(sample - self._last_sample).mean()) < 2.5:
                if self.layer.has_content():
                    return
                if time.monotonic() - getattr(self, "_last_try", 0.0) < 1.5:
                    return
        self._last_sample = sample
        self._last_try = time.monotonic()

        self._busy = True
        cfg = dict(self.cfg)
        roi = QRect(self._roi)

        # 区域占屏幕过大时，只识别下半部分（galgame 对白几乎都在下半屏）。
        # 整屏 OCR 实测 3 秒、裁到下半部分约 1.2 秒，用户才不会觉得「没反应」。
        try:
            screen = QGuiApplication.primaryScreen().virtualGeometry()
            if screen.width() > 0 and (roi.width() * roi.height()) / (
                screen.width() * screen.height()
            ) > 0.30 and img.shape[0] > 240:
                cut = int(img.shape[0] * 0.45)
                img = img[cut:, :]
                if not getattr(self, "_crop_noticed", 0):
                    self._crop_noticed = True
                    log.info("文字区域过大：自动只识别下半部分（%dx%d）", img.shape[1], img.shape[0])
        except Exception:
            log.debug("大区域裁剪失败", exc_info=True)

        def work():
            try:
                t0 = time.monotonic()
                text = (ocr.ocr_image(img) or "").strip()
                cost = time.monotonic() - t0
                if cost > 1.2:
                    log.info("OCR 耗时 %.2fs（%dx%d）", cost, img.shape[1], img.shape[0])
                if not text:
                    self._misses += 1
                    if self._misses == 6:
                        self._dump_failed_frame(img)
                        self.sigHint.emit(
                            "识别不到文字：区域可能选错，或全屏分辨率变了 —— 请重新框选文字区域"
                        )
                    if self._misses >= 4:
                        self._last_text = ""
                        self.sigClear.emit()
                    return
                self._misses = 0
                if text == self._last_text:
                    return
                # 译文只需要贴当前对白：整屏 OCR 出的长文本会拖慢翻译接口，取最近 300 字
                if len(text) > 300:
                    lines = [ln for ln in text.splitlines() if ln.strip()]
                    text = "\n".join(lines[-6:])[:300]
                target = cfg.get("game_target_lang") or "zh-CN"
                out, used = engine.translate_to(text, cfg, target)
                if not out:
                    return
                self._last_text = text
                self.sigDone.emit(roi, text, out, used)
            except Exception as e:
                log.warning("游戏模式翻译失败：%s", e, exc_info=True)
            finally:
                self._busy = False

        self._executor.submit(work)

    def _dump_failed_frame(self, img):
        """连续识别失败时存一张现场图（%APPDATA%\\Fuyi\\game_last.png），方便排查区域/全屏问题。"""
        try:
            from pathlib import Path

            import cv2

            from .config import data_dir

            path = Path(data_dir()) / "game_last.png"
            cv2.imwrite(str(path), img)
            log.info("已保存识别失败现场图：%s", path)
        except Exception:
            log.warning("保存现场图失败", exc_info=True)

    def _try_borderless(self):
        """给前台游戏发一次 Alt+Enter（不注入，只是模拟按键），多数 galgame 用它切窗口化。"""
        try:
            import keyboard

            keyboard.send("alt+enter")
            log.info("已发送 Alt+Enter，尝试把游戏切成窗口化（第 %d 次）", self._borderless_tries)
            self._black = 0
            self._mss_tried = False
            self._last_sample = None
        except Exception:
            log.warning("发送 Alt+Enter 失败", exc_info=True)

    def _on_done(self, roi: QRect, src: str, out: str, used: str):
        if not self._enabled:
            return
        self._last_out = out
        self.layer.set_block(roi, out.splitlines() or [out], self.cfg)
        if not self.layer.isVisible():
            self.layer.show()
            self.layer.raise_()
        self.layer.show_hint("")
        self._hidden_for_grab = False
