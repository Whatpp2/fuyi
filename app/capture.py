"""屏幕区域截图。

优先用 Qt 自己抓屏（QScreen.grabWindow），这样多屏 / 不同缩放比例下坐标不会错；
拿不到时退回 mss（物理像素）；游戏全屏下再退回 DXGI（dxcam）与 WGC（按窗口抓帧）。
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

import numpy as np

user32 = ctypes.windll.user32


def grab_physical(left: int, top: int, width: int, height: int) -> np.ndarray:
    if width <= 0 or height <= 0:
        raise ValueError("截图区域为空")
    import mss

    with mss.mss() as sct:
        shot = sct.grab(
            {
                "left": int(left),
                "top": int(top),
                "width": int(width),
                "height": int(height),
            }
        )
    arr = np.asarray(shot, dtype=np.uint8)
    return arr[:, :, :3].copy()  # BGRA -> BGR


def grab_mss_logical(rect) -> np.ndarray:
    """按逻辑坐标抓屏，但走 mss（带 CAPTUREBLT）。

    部分游戏用硬件覆盖层 / 全屏优化时，Qt 的 BitBlt 抓回全黑，
    而 mss 的 BitBlt(SRCCOPY|CAPTUREBLT) 有时还能拿到画面，作为兜底。
    """
    from PySide6.QtGui import QGuiApplication

    if rect is None or rect.width() <= 0 or rect.height() <= 0:
        raise ValueError("截图区域为空")
    screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
    dpr = float(screen.devicePixelRatio() or 1.0) if screen is not None else 1.0
    geo = screen.geometry() if screen is not None else None
    ox, oy = (geo.x(), geo.y()) if geo is not None else (0, 0)
    return grab_physical(
        int(round((rect.x() - ox) * dpr)) + int(round(ox * dpr)),
        int(round((rect.y() - oy) * dpr)) + int(round(oy * dpr)),
        int(round(rect.width() * dpr)),
        int(round(rect.height() * dpr)),
    )


_dxcam_cams: dict[int, object] = {}
_dxcam_broken = False


def grab_dxcam_logical(rect) -> np.ndarray:
    """DXGI Desktop Duplication（dxcam）抓帧。

    很多「无边框全屏 / 全屏优化」的游戏，GDI(BitBlt) 抓回全黑，
    但 DXGI 复制能拿到真实画面（OBS 的「显示器采集」就是这条链路）。
    """
    global _dxcam_broken
    if _dxcam_broken:
        raise RuntimeError("dxcam 此前初始化失败，已停用")
    from PySide6.QtGui import QGuiApplication

    import dxcam

    if rect is None or rect.width() <= 0 or rect.height() <= 0:
        raise ValueError("截图区域为空")
    screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
    if screen is None:
        raise RuntimeError("没有可用的屏幕")
    geo = screen.geometry()
    dpr = float(screen.devicePixelRatio() or 1.0)
    try:
        idx = QGuiApplication.screens().index(screen)
    except ValueError:
        idx = 0
    cam = _dxcam_cams.get(idx)
    if cam is None:
        try:
            cam = dxcam.create(output_idx=idx, output_color="BGR")
        except Exception:
            _dxcam_broken = True
            raise
        _dxcam_cams[idx] = cam
    l = int(round((rect.x() - geo.x()) * dpr))
    t = int(round((rect.y() - geo.y()) * dpr))
    w = max(1, int(round(rect.width() * dpr)))
    h = max(1, int(round(rect.height() * dpr)))
    frame = cam.grab(region=(l, t, l + w, t + h))
    if frame is None:
        raise RuntimeError("dxcam 没拿到帧（画面未变化）")
    return np.ascontiguousarray(frame)


class _WgcSession:
    """对某个窗口做 Windows.Graphics.Capture（WGC）持续抓帧，缓存最新一帧。"""

    def __init__(self, hwnd: int):
        self.hwnd = hwnd
        self.frame = None
        self.ts = 0.0
        self.error = ""
        self._lock = threading.Lock()
        self._control = None
        self._start()

    def _start(self):
        from windows_capture import InternalCaptureControl, WindowsCapture

        cap = WindowsCapture(
            window_hwnd=self.hwnd,
            cursor_capture=False,
            draw_border=False,
            minimum_update_interval=80,
        )
        session = self

        @cap.event
        def on_frame_arrived(frame, control: InternalCaptureControl):
            try:
                arr = np.asarray(frame.frame_buffer)
                with session._lock:
                    session.frame = np.ascontiguousarray(arr[:, :, :3])
                    session.ts = time.time()
            except Exception as e:  # noqa: BLE001
                session.error = repr(e)

        @cap.event
        def on_closed():
            session.error = "窗口已关闭"

        try:
            self._control = cap.start_free_threaded()
        except Exception as e:  # noqa: BLE001
            self.error = repr(e)

    def latest(self, timeout: float = 1.2):
        end = time.time() + timeout
        while time.time() < end:
            with self._lock:
                if self.frame is not None:
                    return self.frame
            time.sleep(0.03)
        return None

    def stop(self):
        try:
            if self._control is not None:
                self._control.stop()
        except Exception:  # noqa: BLE001
            pass
        self._control = None


_wgc_sessions: dict[int, _WgcSession] = {}
_wgc_broken = False


def grab_wgc_logical(rect, hwnd: int | None = None) -> np.ndarray:
    """用 WGC 抓「某个窗口」的画面（DXGI/BitBlt 抓不到时最可靠）。

    很多 galgame 的「全屏」其实是无边框窗口，桌面上 GDI 抓不到，但 WGC 能抓。
    """
    global _wgc_broken
    if _wgc_broken:
        raise RuntimeError("WGC 初始化失败，已停用")
    from PySide6.QtGui import QGuiApplication

    if hwnd is None:
        hwnd = int(user32.GetForegroundWindow())
    if not hwnd:
        raise RuntimeError("没有前台窗口")
    title = _window_title(hwnd)
    if "浮译" in title:
        raise RuntimeError("前台是浮译自己的窗口")
    session = _wgc_sessions.get(hwnd)
    if session is None or session.error:
        if session is not None:
            session.stop()
        try:
            session = _WgcSession(hwnd)
        except Exception:
            _wgc_broken = True
            raise
        _wgc_sessions[hwnd] = session
    frame = session.latest()
    if frame is None:
        raise RuntimeError(session.error or "WGC 没拿到帧（窗口最小化或被独占？）")

    screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
    dpr = float(screen.devicePixelRatio() or 1.0) if screen is not None else 1.0
    wr = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(wr)):
        raise RuntimeError("取窗口矩形失败")
    ox = int(round(rect.x() * dpr)) - wr.left
    oy = int(round(rect.y() * dpr)) - wr.top
    w = max(1, int(round(rect.width() * dpr)))
    h = max(1, int(round(rect.height() * dpr)))
    fh, fw = frame.shape[0], frame.shape[1]
    if ox < 0 or oy < 0 or ox + w > fw or oy + h > fh:
        # 地区超出窗口范围时退化成整窗，交给 OCR 自己找字
        return np.ascontiguousarray(frame)
    return np.ascontiguousarray(frame[oy:oy + h, ox:ox + w])


def stop_wgc_sessions() -> None:
    """停掉所有 WGC 会话（游戏模式关闭时调用，避免后台一直抓帧）。"""
    for session in list(_wgc_sessions.values()):
        session.stop()
    _wgc_sessions.clear()


def _window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 512)
    return buf.value


def grab_logical(rect) -> np.ndarray:
    """rect 是 Qt 逻辑坐标（全局），返回 BGR ndarray。

    用 QScreen.grabWindow 按「所在屏幕」抓，副屏 / 125% 缩放都不会偏移。
    """
    from PySide6.QtGui import QGuiApplication, QImage

    if rect is None or rect.width() <= 0 or rect.height() <= 0:
        raise ValueError("截图区域为空")

    screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
    if screen is None:
        raise RuntimeError("没有可用的屏幕")

    local = rect.translated(-screen.geometry().topLeft())
    pix = screen.grabWindow(0, local.x(), local.y(), local.width(), local.height())
    if pix is None or pix.isNull():
        dpr = float(screen.devicePixelRatio() or 1.0)
        return grab_physical(
            int(round(rect.x() * dpr)),
            int(round(rect.y() * dpr)),
            int(round(rect.width() * dpr)),
            int(round(rect.height() * dpr)),
        )

    img = pix.toImage().convertToFormat(QImage.Format_RGBA8888)
    w, h = img.width(), img.height()
    ptr = img.constBits()
    buf = np.frombuffer(ptr, dtype=np.uint8, count=w * h * 4).reshape((h, w, 4))
    # RGBA8888 内存里是 R,G,B,A；OCR/cv2 要 BGR
    return np.ascontiguousarray(buf[:, :, 2::-1].copy())
