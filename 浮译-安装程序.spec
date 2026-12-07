# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['D:/ai555/06_项目/翻译工具-浮译/installer/setup_app.py'],
    pathex=[],
    binaries=[],
    datas=[('D:/ai555/06_项目/翻译工具-浮译/installer/payload.zip', '.'), ('D:/ai555/06_项目/翻译工具-浮译/assets/fuyi.ico', '.'), ('D:/ai555/06_项目/翻译工具-浮译/assets/fuyi-256.png', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='浮译-安装程序',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['D:/ai555/06_项目/翻译工具-浮译/assets/fuyi.ico'],
)
