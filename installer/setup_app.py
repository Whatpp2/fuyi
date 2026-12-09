# -*- coding: utf-8 -*-
"""浮译 安装程序（Windows）。

- 默认安装到 D:\\Fuyi，可改；
- 解压 payload.zip 到安装目录；
- 可选：创建桌面 / 开始菜单快捷方式；
- 可选：创建独立 Python 环境并 pip 安装依赖（需要联网，5–10 分钟）；
- 写卸载.bat。
打包：python scripts/build_installer.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_NAME = "浮译"
EXE_NAME = "浮译.exe"
DEFAULT_DIR = r"D:\Fuyi"
MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
CREATE_NO_WINDOW = 0x08000000
VBCABLE_URL = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"


def install_vbcable(say) -> None:
    """下载并启动 VB-CABLE 驱动安装（需要管理员；用户点 Install Driver）。"""
    try:
        say("下载虚拟声卡 VB-CABLE（约 1.3 MB）…")
        tmp = Path(tempfile.mkdtemp(prefix="vbcable_"))
        zip_path = tmp / "VBCABLE_Driver_Pack45.zip"
        urllib.request.urlretrieve(VBCABLE_URL, zip_path)
        shutil.unpack_archive(str(zip_path), str(tmp))
        exe = tmp / "VBCABLE_Setup_x64.exe"
        if not exe.exists():
            exe = tmp / "VBCABLE_Setup.exe"
        if not exe.exists():
            say("没找到安装器，请手动到 vb-audio.com 下载 VB-CABLE")
            return
        say("已启动驱动安装：请在弹窗里点 Install Driver，装完重启生效")
        subprocess.Popen([str(exe)], cwd=str(tmp))
    except Exception as e:  # noqa: BLE001
        say(f"VB-CABLE 安装失败：{e}（可手动到 vb-audio.com 下载）")



def install_bundled_models(target: Path, say=None) -> int:
    """把随包内置的音色模型装到 %APPDATA%\\Fuyi\\rvc\\<名字>（已存在则跳过）。"""
    bundled = target / "bundled" / "rvc"
    if not bundled.exists():
        return 0
    dst_root = Path(os.environ["APPDATA"]) / "Fuyi" / "rvc"
    n = 0
    for model_dir in bundled.iterdir():
        if not model_dir.is_dir():
            continue
        dst = dst_root / model_dir.name
        if dst.exists() and any(dst.iterdir()):
            if say:
                say(f"内置音色 {model_dir.name} 已存在，跳过")
            continue
        dst_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(model_dir, dst)
        n += 1
        if say:
            say(f"已安装内置音色：{model_dir.name}")
    return n


def resource(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / name


def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
    p = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def make_shortcut(target: Path, lnk: Path, icon: Path) -> None:
    ps = (
        "$w=New-Object -ComObject WScript.Shell;"
        f"$s=$w.CreateShortcut('{lnk}');"
        f"$s.TargetPath='{target}';"
        f"$s.WorkingDirectory='{target.parent}';"
        f"$s.IconLocation='{icon}';"
        "$s.Description='浮译：悬浮窗截图/语音翻译';"
        "$s.Save()"
    )
    code, out = run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps])
    if code != 0:
        raise RuntimeError(out.strip()[:300])


def find_python() -> str | None:
    """安装程序本身是打包的 exe（sys.executable 不是 Python），这里找系统的 Python 3.10+。"""
    for cmd in (["py", "-3"], ["python"], ["python3"]):
        try:
            p = subprocess.run(
                cmd + ["-c", "import sys;print(sys.executable, sys.version_info[:2])"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW, timeout=20,
            )
            if p.returncode == 0 and p.stdout.strip():
                path, ver = p.stdout.strip().split(maxsplit=1)
                major, minor = ver.strip("()").split(",")
                if int(major) == 3 and int(minor) >= 10:
                    return path
        except Exception:  # noqa: BLE001
            continue
    return None


class Installer(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("浮译 安装程序")
        self.geometry("620x470")
        self.resizable(False, False)
        self.configure(bg="#111114")
        ico = resource("fuyi.ico")
        if ico.exists():
            try:
                self.iconbitmap(str(ico))
            except tk.TclError:
                pass

        self.dir_var = tk.StringVar(value=DEFAULT_DIR)
        self.desktop_var = tk.BooleanVar(value=True)
        self.menu_var = tk.BooleanVar(value=True)
        self.venv_var = tk.BooleanVar(value=True)
        self.vbcable_var = tk.BooleanVar(value=False)
        self.busy = False

        self._build()

    def _label(self, text: str, size: int = 10, bold: bool = False, fg: str = "#e5e7eb") -> tk.Label:
        return tk.Label(
            self,
            text=text,
            bg="#111114",
            fg=fg,
            font=("Microsoft YaHei UI", size, "bold" if bold else "normal"),
            anchor="w",
            justify="left",
        )

    def _build(self) -> None:
        head = tk.Frame(self, bg="#111114")
        head.pack(fill="x", padx=24, pady=(20, 6))
        logo = tk.Label(head, bg="#111114")
        png = resource("fuyi-256.png")
        if png.exists():
            try:
                img = tk.PhotoImage(file=str(png))
                self._img = img.subsample(max(1, img.width() // 56))
                logo.configure(image=self._img)
            except tk.TclError:
                pass
        logo.pack(side="left", padx=(0, 14))
        box = tk.Frame(head, bg="#111114")
        box.pack(side="left", fill="x", expand=True)
        tk.Label(box, text="浮译  ·  安装", bg="#111114", fg="#ffffff",
                 font=("Microsoft YaHei UI", 16, "bold"), anchor="w").pack(fill="x")
        tk.Label(box, text="悬浮窗截图 / 语音翻译 · 游戏贴字 · 离线语音识别",
                 bg="#111114", fg="#9ca3af", font=("Microsoft YaHei UI", 9), anchor="w").pack(fill="x")

        tk.Frame(self, bg="#27272a", height=1).pack(fill="x", padx=24, pady=10)

        row = tk.Frame(self, bg="#111114")
        row.pack(fill="x", padx=24)
        self._label("安装位置", 10, True).pack(in_=row, side="left")
        self.entry = tk.Entry(
            row, textvariable=self.dir_var, bg="#1c1c20", fg="#e5e7eb",
            insertbackground="#e5e7eb", relief="flat", font=("Consolas", 10),
        )
        self.entry.pack(in_=row, side="left", fill="x", expand=True, padx=10, ipady=4)
        tk.Button(row, text="浏览…", command=self.pick_dir, bg="#27272a", fg="#e5e7eb",
                  relief="flat", activebackground="#3f3f46", padx=10).pack(in_=row, side="left")

        opts = tk.Frame(self, bg="#111114")
        opts.pack(fill="x", padx=24, pady=(10, 2))
        for var, text in (
            (self.desktop_var, "创建桌面快捷方式"),
            (self.menu_var, "创建开始菜单项"),
            (self.venv_var, "安装后创建 Python 环境并下载依赖（需要联网，约 5–10 分钟）"),
            (self.vbcable_var, "顺便装虚拟声卡 VB-CABLE（变声输出可当麦克风，需管理员确认）"),
        ):
            tk.Checkbutton(opts, text=text, variable=var, bg="#111114", fg="#d4d4d8",
                           activebackground="#111114", activeforeground="#ffffff",
                           selectcolor="#1c1c20", anchor="w",
                           font=("Microsoft YaHei UI", 9)).pack(fill="x")

        bar = tk.Frame(self, bg="#111114")
        bar.pack(side="bottom", fill="x", padx=24, pady=(6, 16))
        try:
            st = ttk.Style(self)
            st.theme_use("clam")
            st.configure(
                "TProgressbar",
                troughcolor="#1c1c20",
                background="#4f46e5",
                bordercolor="#1c1c20",
                lightcolor="#6366f1",
                darkcolor="#4338ca",
                thickness=8,
            )
        except tk.TclError:
            pass
        self.progress = ttk.Progressbar(bar, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        tk.Button(bar, text="退出", command=self.destroy, bg="#27272a", fg="#e5e7eb",
                  relief="flat", activebackground="#3f3f46", padx=18, pady=6).pack(side="right")
        self.btn = tk.Button(bar, text="安装", command=self.start, bg="#4f46e5", fg="white",
                             relief="flat", activebackground="#4338ca", padx=26, pady=6,
                             font=("Microsoft YaHei UI", 10, "bold"))
        self.btn.pack(side="right", padx=(0, 8))

        self.log = tk.Text(self, height=8, bg="#0b0b0d", fg="#a1a1aa", relief="flat",
                           font=("Consolas", 9), padx=10, pady=8, state="disabled")
        self.log.pack(side="top", fill="both", expand=True, padx=24, pady=(6, 6))
        self.geometry("640x665")
        self.minsize(640, 560)

    def pick_dir(self) -> None:
        d = filedialog.askdirectory(initialdir="D:\\")
        if d:
            self.dir_var.set(os.path.join(d, APP_NAME))

    def say(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        self.update_idletasks()

    def set_progress(self, v: float) -> None:
        self.progress["value"] = v
        self.update_idletasks()

    def start(self) -> None:
        if self.busy:
            return
        target = Path(self.dir_var.get().strip() or DEFAULT_DIR)
        low = str(target).lower()
        if not low.startswith("d:\\") and not messagebox.askyesno(
            "确认", f"默认装在 D 盘，你选的是：\n{target}\n\n继续？"
        ):
            return
        if target.exists() and any(target.iterdir()):
            if not messagebox.askyesno("目录非空", f"{target} 已有文件，继续会覆盖同名文件。继续？"):
                return
        self.busy = True
        self.btn.configure(state="disabled", text="安装中…")
        threading.Thread(target=self._install, args=(target,), daemon=True).start()

    def _install(self, target: Path) -> None:
        try:
            payload = resource("payload.zip")
            self.say(f"安装到：{target}")
            target.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(payload) as z:
                items = z.infolist()
                for i, it in enumerate(items):
                    z.extract(it, target)
                    if i % 20 == 0:
                        self.set_progress(5 + i / max(1, len(items)) * 45)
            self.say(f"已解压 {len(items)} 个文件")
            self.set_progress(52)

            # 随包内置的音色模型 → 复制到 %APPDATA%\Fuyi\rvc\<名字>（已存在则跳过）
            if install_bundled_models(target, self.say):
                self.set_progress(55)

            exe = target / EXE_NAME
            if not exe.exists():
                exe = target / "启动浮译.bat"
            ico = target / "assets" / "fuyi.ico"
            if self.desktop_var.get():
                desktop = Path(os.path.expanduser("~")) / "Desktop"
                if desktop.exists():
                    make_shortcut(exe, desktop / f"{APP_NAME}.lnk", ico)
                    self.say("已创建桌面快捷方式")
            if self.menu_var.get():
                menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / APP_NAME
                menu.mkdir(parents=True, exist_ok=True)
                make_shortcut(exe, menu / f"{APP_NAME}.lnk", ico)
                self.say("已创建开始菜单项")
            self.set_progress(60)

            if self.venv_var.get():
                py0 = find_python()
                if not py0:
                    self.say("没找到 Python 3.10+，跳过环境安装。请到 python.org 装 Python 后重跑本安装程序。")
                else:
                    self.say(f"创建独立 Python 环境：{py0} -m venv .venv")
                    code, out = run([py0, "-m", "venv", str(target / ".venv")])
                    if code != 0:
                        self.say("创建 venv 失败（将使用系统 Python）：" + out.strip()[-300:])
                    py = target / ".venv" / "Scripts" / "python.exe"
                    if not py.exists():
                        py = Path(py0)
                    self.say("安装依赖（先试清华镜像，失败回退官方源）…")
                    for i, extra in enumerate([["-i", MIRROR], []]):
                        code, out = run([str(py), "-m", "pip", "install", "-q", "-r", str(target / "requirements.txt"), *extra])
                        if code == 0:
                            self.say("依赖安装完成")
                            break
                        self.say(f"源 {i + 1} 失败：" + out.strip().splitlines()[-1][:200])
                self.set_progress(92)

            if self.vbcable_var.get():
                self.say("安装虚拟声卡 VB-CABLE…")
                install_vbcable(self.say)
                self.set_progress(96)

            (target / "卸载浮译.bat").write_text(
                "@echo off\r\nchcp 65001 >nul\r\n"
                f'del "%USERPROFILE%\\Desktop\\{APP_NAME}.lnk" 2>nul\r\n'
                f'del "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\{APP_NAME}\\{APP_NAME}.lnk" 2>nul\r\n'
                f'start "" cmd /c ping 127.0.0.1 -n 2 >nul & rmdir /s /q "{target}"\r\n',
                encoding="utf-8",
            )
            self.set_progress(100)
            self.say("安装完成。双击桌面「浮译」即可启动。")
            self.after(0, lambda: messagebox.showinfo("完成", f"浮译已安装到：\n{target}\n\n双击桌面图标启动。"))
        except Exception as e:  # noqa: BLE001
            err = str(e)
            self.say(f"安装失败：{err}")
            self.after(0, lambda: messagebox.showerror("安装失败", err))
        finally:
            self.busy = False
            self.after(0, lambda: self.btn.configure(state="normal", text="安装"))


def headless_install(target: Path, venv: bool = False) -> int:
    """--test-install：不开界面，只解包，供打包自检用。"""
    payload = resource("payload.zip")
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(payload) as z:
        z.extractall(target)
    (target / "卸载浮译.bat").write_text("@echo off\r\n", encoding="utf-8")
    n = install_bundled_models(target, lambda m: print(m))
    print(f"installed -> {target}  ({len(list(target.rglob('*')))} entries, bundled models: {n})")
    return 0


if __name__ == "__main__":
    if "--test-install" in sys.argv:
        i = sys.argv.index("--test-install")
        dest = Path(sys.argv[i + 1] if len(sys.argv) > i + 1 else DEFAULT_DIR)
        raise SystemExit(headless_install(dest))
    Installer().mainloop()
