# -*- coding: utf-8 -*-
"""打安装包：生成 payload.zip → PyInstaller 打包 installer/setup_app.py。

用法（项目根目录）：python scripts/build_installer.py
产物：dist/浮译-安装程序.exe（自带图标、默认安装到 D:\\Fuyi）
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"
PAYLOAD = ROOT / "installer" / "payload.zip"

INCLUDE_DIRS = ["app", "assets", "docs", "examples", "scripts"]
INCLUDE_FILES = [
    "run.py",
    "启动浮译.bat",
    "requirements.txt",
    "说明.md",
    "浮译-软件介绍.txt",
    "README.md",
    "LICENSE",
]
SKIP_DIRS = {"__pycache__", ".venv", "models", "logs", "草稿", "dist", "build", "installer", ".git"}
SKIP_SUFFIX = {".pyc", ".pyo"}


def make_launcher() -> Path:
    """用 .NET 自带 csc 编译一个无控制台的 浮译.exe（找不到 pythonw 会弹窗提示）。"""
    csc = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
    src = ROOT / "installer" / "Launcher.cs"
    ico = ROOT / "assets" / "fuyi.ico"
    out = BUILD / "浮译.exe"
    out.parent.mkdir(parents=True, exist_ok=True)
    if not csc.exists():
        raise SystemExit("找不到 csc.exe（.NET Framework 4.x），无法生成启动器")
    cmd = [
        str(csc), "/nologo", "/target:winexe", f"/win32icon:{ico}", f"/out:{out}",
        "/reference:System.Windows.Forms.dll", str(src),
    ]
    subprocess.run(cmd, check=True)
    print(f"launcher: {out} ({out.stat().st_size} bytes)")
    return out


def make_payload() -> Path:
    PAYLOAD.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(PAYLOAD, "w", zipfile.ZIP_DEFLATED) as z:
        for d in INCLUDE_DIRS:
            base = ROOT / d
            for p in base.rglob("*"):
                if p.is_dir() or any(part in SKIP_DIRS for part in p.parts):
                    continue
                if p.suffix in SKIP_SUFFIX:
                    continue
                z.write(p, p.relative_to(ROOT))
                n += 1
        # 可选：随包携带的音色模型（bundled/rvc/<名字>/*.pth + *.index）
        bundle = ROOT / "bundled"
        if bundle.exists():
            for p in bundle.rglob("*"):
                if p.is_file() and not any(part in SKIP_DIRS for part in p.parts):
                    z.write(p, p.relative_to(ROOT))
                    n += 1
        for f in INCLUDE_FILES:
            p = ROOT / f
            if p.exists():
                z.write(p, f)
                n += 1
        exe = make_launcher()
        z.write(exe, exe.name)
        n += 1
    print(f"payload: {PAYLOAD} ({PAYLOAD.stat().st_size / 1024:.0f} KB, {n} files)")
    return PAYLOAD


def main() -> None:
    payload = make_payload()
    for d in (DIST, BUILD):
        shutil.rmtree(d, ignore_errors=True)
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "浮译-安装程序",
        "--icon",
        str(ROOT / "assets" / "fuyi.ico"),
        "--add-data",
        f"{payload}{sep}.",
        "--add-data",
        f"{ROOT / 'assets' / 'fuyi.ico'}{sep}.",
        "--add-data",
        f"{ROOT / 'assets' / 'fuyi.ico'}{sep}.",
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD),
        str(ROOT / "installer" / "setup_app.py"),
    ]
    print(" ".join(cmd))
    subprocess.check_call(cmd, cwd=str(ROOT))
    exe = DIST / "浮译-安装程序.exe"
    print(f"done: {exe}  ({exe.stat().st_size / 1024 / 1024:.1f} MB)" if exe.exists() else "build failed")


if __name__ == "__main__":
    main()
