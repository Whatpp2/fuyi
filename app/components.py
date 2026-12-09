"""可选组件：检测 / 下载 / 自动配置（设置里的「下载设置区」用）。

覆盖四类「装完才发现缺」的东西：
1. VB-CABLE 虚拟声卡（变声器要它才能把变声替换成麦克风）；
2. ContentVec（RVC 变声的特征模型，361 MB）；
3. Whisper 语音识别模型（484 MB，字幕/语音翻译要用）；
4. Piper 本地音色（两个常用音色约 40 MB，本地合成要用）。

全部走公开下载地址，下完自动配置；VB-CABLE 装驱动需要管理员权限与系统确认框，
安装器会拉起官方安装包，装完由调用方点「重新检测」后自动把输出设备指过去。
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger("fuyi.components")

VBCABLE_URL = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"
VOICEMEETER_URL = "https://download.vb-audio.com/Download_CABLE/VoicemeeterSetup_v2130.zip"

# 安装程序里表示「装驱动 / 继续」的按钮文字（中英）
_INSTALL_BTNS = {
    "install", "install driver", "install now", "next >", "next",
    "安装", "安装驱动", "安装驱动程式", "下一步", "继续",
    "still install", "install this driver software anyway",
    "仍然安装", "仍然安装此驱动程序软件", "是", "yes", "ok", "确定",
}
_INSTALLER_TITLES = ("vb-cable", "voicemeeter", "vb-audio", "driver")


# ---------------- VB-CABLE ----------------
def vbcable_installed() -> bool:
    try:
        import soundcard as sc

        for spk in sc.all_speakers():
            name = (spk.name or "").upper()
            if "CABLE" in name and "INPUT" in name:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _download(url: str, dest: Path, progress=None, label: str = "", retries: int = 3) -> Path:
    """带进度/断点续传/重试的下载。

    官方源在国外，实测可能只有 10–20 KB/s（1.3 MB 要 1–3 分钟），
    所以这里不设总时限，只在「连接/读取卡死」时重试，并支持 Range 续传。
    """
    part = dest.with_name(dest.name + ".part")
    total = 0
    for attempt in range(retries):
        pos = part.stat().st_size if part.exists() else 0
        headers = {"User-Agent": "Fuyi/1.0"}
        if pos:
            headers["Range"] = f"bytes={pos}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r, open(part, "ab" if pos else "wb") as f:
                length = int(r.headers.get("Content-Length") or 0)
                total = length + pos if length else 0
                got = pos
                t0 = time.time()
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if progress and total:
                        pct = int(got * 100 / total)
                        kbps = (got - pos) / 1024 / max(0.001, time.time() - t0)
                        progress(
                            f"{label}下载中 {pct}%（{got/1048576:.1f}/{total/1048576:.1f} MB，{kbps:.0f} KB/s）"
                        )
            size = part.stat().st_size if part.exists() else 0
            if not total or size >= total:
                part.replace(dest)
                if progress:
                    progress(f"{label}下载完成，开始安装/配置…")
                return dest
            log.warning("下载不完整（%s/%s），继续续传", size, total)
        except Exception as e:  # noqa: BLE001
            log.warning("下载中断（第 %s/%s 次）：%s", attempt + 1, retries, e)
            if progress:
                progress(f"{label}下载中断，2 秒后续传（第 {attempt + 2}/{retries} 次）…")
            time.sleep(2)
    size = part.stat().st_size if part.exists() else 0
    tip = f"（已下 {size/1048576:.1f} MB）" if size else ""
    raise RuntimeError(f"{label}下载失败{tip}：官方源在国外，可稍后重试或手动安装")


def _downloads_dir() -> Path:
    d = Path(os.environ.get("APPDATA", tempfile.gettempdir())) / "Fuyi" / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def download_vbcable(progress=None) -> Path:
    """下载官方 zip（带缓存），解压出 64 位安装器，返回 exe 路径。"""
    tmp = Path(tempfile.mkdtemp(prefix="fuyi_vbcable_"))
    zip_path = tmp / "vbcable.zip"
    cached = _downloads_dir() / "VBCABLE_Driver_Pack45.zip"
    if cached.exists() and cached.stat().st_size > 800_000:
        if progress:
            progress("用已缓存好的 VB-CABLE 安装包…")
        shutil.copyfile(cached, zip_path)
    else:
        if progress:
            progress("正在下载 VB-CABLE（约 1.3 MB）…")
        _download(VBCABLE_URL, zip_path, progress, "VB-CABLE ")
        try:
            shutil.copyfile(zip_path, cached)
        except OSError:
            pass

    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(tmp)
    names = list(tmp.rglob("VBCABLE_Setup*.exe"))
    if not names:
        raise RuntimeError("下载的压缩包里没找到 VBCABLE_Setup.exe")
    # 32 位安装器在 64 位系统上会直接退出（不弹窗、不装驱动），必须按系统位数挑
    want_x64 = platform.machine().lower() in ("amd64", "x86_64", "x64")
    if want_x64:
        x64 = next((p for p in names if "x64" in p.name.lower()), None)
        if x64:
            log.info("VB-CABLE 安装包：%s（%s）", x64.name, platform.machine())
            return x64
    picked = next((p for p in names if "x64" not in p.name.lower()), names[0])
    log.info("VB-CABLE 安装包：%s（%s）", picked.name, platform.machine())
    return picked


def _win_text(hwnd) -> str:
    import ctypes

    n = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _is_install_button(text: str) -> bool:
    """把「是(&Y)」「Install Driver(&I)」这类带助记符的文字归一化后判断。"""
    import re

    t = (text or "").replace("&", "").strip().lower()
    t = re.sub(r"[\(（].*?[\)）]", "", t).strip()
    if not t:
        return False
    if "uninstall" in t or "卸载" in t or "退出" in t or "exit" in t or "cancel" in t or "取消" in t:
        return False
    if t in _INSTALL_BTNS:
        return True
    return any(k in t for k in ("install driver", "install", "下一步", "继续", "仍然安装", "yes", "是"))


def _win_class(hwnd) -> str:
    import ctypes

    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def auto_click_installer(timeout: int = 90) -> bool:
    """自动点掉安装程序的「Install Driver / 下一步 / 仍然安装」按钮。

    只做「点按钮」这一件事：弹窗、UAC、驱动签名提示都需要系统确认，
    其中 UAC 必须由用户点一次（除非本程序以管理员身份运行）。
    """
    import ctypes
    import time
    from ctypes import wintypes

    u = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    end = time.time() + timeout
    clicked = False
    kb_sent = False
    seen = [False]

    while time.time() < end:
        found = [False]

        def child(ch, lp):
            raw = _win_text(ch)
            if _win_class(ch).lower() == "button" and _is_install_button(raw):
                u.SendMessageW(ch, 0x00F5, 0, 0)  # BM_CLICK
                found[0] = True
                log.info("自动点击安装按钮：%s", raw)
            return True

        cb_child = WNDENUMPROC(child)

        def top(hwnd, lp):
            title = _win_text(hwnd).lower()
            if any(t in title for t in _INSTALLER_TITLES):
                seen[0] = True
                u.EnumChildWindows(hwnd, cb_child, 0)
            return True

        u.EnumWindows(WNDENUMPROC(top), 0)
        if found[0]:
            clicked = True
        if vbcable_driver_present() or vbcable_installed():
            return True
        # VB-CABLE / VoiceMeeter 是自绘界面，没有 Button 子窗口：回车就是「Install Driver」
        if seen[0] and not kb_sent:
            try:
                hwnd = u.GetForegroundWindow()
                if hwnd:
                    k32 = ctypes.windll.kernel32
                    t1 = u.GetWindowThreadProcessId(hwnd, None)
                    t2 = k32.GetCurrentThreadId()
                    u.AttachThreadInput(t2, t1, True)
                    u.SetForegroundWindow(hwnd)
                    u.AttachThreadInput(t2, t1, False)
                time.sleep(0.3)
                u.keybd_event(0x0D, 0, 0, 0)  # Enter down
                u.keybd_event(0x0D, 0, 2, 0)  # Enter up
                kb_sent = True
                log.info("安装程序是自绘界面，已发送回车触发安装")
            except Exception as e:  # noqa: BLE001
                log.warning("发送回车失败：%s", e)
        time.sleep(0.6)
    return clicked or kb_sent


def install_vbcable_and_wait(progress=None, timeout: int = 120) -> bool:
    """下载 → 提权运行 → 自动点 Install → 等设备出现。返回是否已可用。"""
    exe = download_vbcable(progress)
    if progress:
        progress("正在拉起 VB-CABLE 安装程序（会弹 UAC，请点「是」）…")
    run_elevated(exe)
    if progress:
        progress("正在自动点「Install Driver」…（若 UAC 还没点，请先点「是」）")
    auto_click_installer(timeout=min(timeout, 90))
    for i in range(30):
        if vbcable_installed():
            if progress:
                progress("VB-CABLE 已安装并生效")
            return True
        time.sleep(3)
        if progress:
            progress(f"等驱动生效…（已等 {i * 3 + 3} 秒）")
    if vbcable_driver_present():
        if progress:
            progress("VB-CABLE 驱动已安装：重启电脑后出现「CABLE Input」设备，再点「重新检测」。")
        return True
    return False


def vbcable_driver_present() -> bool:
    """驱动装没装（装完要重启才出现设备，别在这之前报失败）。"""
    for name in ("VBAudioVACWave", "VBAudioCABLE", "vbaudio_cable"):
        try:
            out = subprocess.run(
                ["sc", "query", name], capture_output=True, text=True, timeout=6
            ).stdout.lower()
            if "running" in out or "stopped" in out:
                return True
        except Exception:  # noqa: BLE001
            pass
    for base in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "VB" / "CABLE",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "VB" / "CABLE",
    ):
        try:
            if base.is_dir() and any(base.iterdir()):
                return True
        except OSError:
            pass
    return False


def voicemeeter_installed() -> bool:
    try:
        import soundcard as sc

        for spk in sc.all_speakers():
            if "voicemeeter" in (spk.name or "").lower():
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def install_voicemeeter(progress=None) -> bool:
    """可选方案：Voicemeeter（多路混音，装完需要重启才稳）。"""
    if progress:
        progress("正在下载 VoiceMeeter（约 42 MB）…")
    tmp = Path(tempfile.mkdtemp(prefix="fuyi_voicemeeter_"))
    zip_path = tmp / "voicemeeter.zip"
    _download(VOICEMEETER_URL, zip_path, progress, "VoiceMeeter ")
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(tmp)
    for exe in tmp.rglob("Voicemeeter*Setup*.exe"):
        if progress:
            progress("正在拉起 VoiceMeeter 安装程序（会弹 UAC）…")
        run_elevated(exe)
        auto_click_installer(timeout=60)
        for _ in range(10):
            time.sleep(3)
            if voicemeeter_installed():
                if progress:
                    progress("VoiceMeeter 已安装（建议重启后使用）")
                return True
        return False
    raise RuntimeError("压缩包里没找到 Voicemeeter 安装程序")


def run_elevated(exe: Path, args: str = "") -> None:
    import ctypes

    rc = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", str(exe), args, str(exe.parent), 1
    )
    log.info("ShellExecuteW(runas) %s → %s（>32 表示已启动）", exe.name, rc)
    if rc <= 32:
        raise RuntimeError(f"拉不起安装程序（权限被拒绝？返回码 {rc}）")


def install_vbcable(progress=None) -> None:
    exe = download_vbcable(progress)
    if progress:
        progress("正在拉起 VB-CABLE 安装程序（会弹 UAC，请点「是」并按提示装完）…")
    run_elevated(exe)


# ---------------- ContentVec / Whisper / Piper ----------------
def contentvec_ready() -> bool:
    try:
        from .rvc_engine import find_contentvec

        return find_contentvec() is not None
    except Exception:  # noqa: BLE001
        return False


def ensure_contentvec(progress=None) -> bool:
    from .rvc_engine import ensure_contentvec as _ensure

    _ensure(progress=progress)
    return True


def whisper_ready(size: str = "small") -> bool:
    try:
        from .speech import model_ready

        return bool(model_ready(size))
    except Exception:  # noqa: BLE001
        return False


def ensure_whisper(size: str = "small", progress=None) -> bool:
    from . import speech

    if progress:
        progress(f"正在下载 Whisper {size} 模型（约 484 MB，首次较慢）…")
    speech._get_model(size, "auto")
    return True


def piper_ready() -> bool:
    try:
        from .voice import list_piper_voices

        return bool(list_piper_voices())
    except Exception:  # noqa: BLE001
        return False


def ensure_piper(progress=None) -> bool:
    from .config import load_settings
    from .voice import PIPER_DEFAULT, TtsEngine

    eng = TtsEngine(load_settings())
    for stem in (PIPER_DEFAULT["zh"], PIPER_DEFAULT["en"]):
        if progress:
            progress(f"正在下载本地音色 {stem} …")
        eng._ensure_piper(stem)
    return True


def set_config_output_to_virtual_mic() -> str:
    """把「变声器输出设备」写成 CABLE Input（找到才写），返回设备名或空串。"""
    from . import config
    from .voice_changer import find_virtual_mic

    name = find_virtual_mic()
    if name:
        cfg = config.load_settings()
        cfg["talk_output_device"] = name
        config.save_settings(cfg)
    return name
