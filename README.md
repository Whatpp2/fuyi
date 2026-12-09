# 浮译 · Fuyi

**任意窗口上出现的翻译悬浮窗**：框选截图翻译、剪贴板整段翻译、语音输入（麦克风 + 系统声音回环）、双语朗读（云端音色 / 本地 Piper / RVC 变声）、galgame 实时贴字、直通变声（1–1.5 s 实时换声）。

Windows 10/11 · Python 3.11+ · 离线可用的语音识别


## 功能

- **截图翻译**：按热键拖一个框，OCR + 翻译，结果贴在悬浮窗里（Esc / 右键取消）。
- **剪贴板翻译**：复制一段话按热键，整段翻译，可一键复制 / 朗读。
- **语音翻译**：`shift+t` 开始听、再按结束（按住 0.3 秒触发，避免打字误触）；可选麦克风、系统声音或两者混合，适合开会。
- **双语朗读**：弹窗里 `🔊原文` / `🔊译文` 分别朗读，`⏹停止` 立即停。
- **多种声音**：edge 云端 13 种音色（默认）、本地 Piper（离线、毫秒级）、RVC 变声（导入自己的 `.pth`，可调变调 / 检索比例 / 音色保护）。
- **游戏贴字**：托盘「框选游戏文字区域」→ `F8` 开关；支持无边框全屏 galgame，译文直接贴在原文下方，不注入、不读内存。
- **防抓自己**：贴字层 / 悬浮窗对屏幕捕捉不可见，截图翻译不会把译文再翻译一遍。

> **下载**：<https://github.com/Whatpp2/fuyi/releases/latest>（Windows 安装包）

## 安装

1. 下载 `Fuyi-Setup-v0.2.exe`（Release 页，约 105 MB）。
2. 双击安装，默认装到 `D:\Fuyi`（可改）。
3. 勾选「创建 Python 环境」时，安装程序会用 `python -m venv` 建独立环境并装依赖（需要联网，5–10 分钟）；不勾选则依赖系统 Python。
4. 双击桌面「浮译」启动。托盘图标右键是全部入口。
   - 安装目录里也有 `浮译.exe`（无控制台启动器），双击它或 `启动浮译.bat` 都行；找不到图标就重启一下资源管理器。

> GPU 加速（可选）：先按 [pytorch.org](https://pytorch.org) 的 CUDA 12.6 安装命令装 torch，再装 `requirements.txt` 其余依赖。CPU 也能用，只是 RVC 每句 5–10 秒、Whisper 稍慢。

> **安装包约 105 MB，已内置一个 RVC 音色（`ys_funingna3`）**；首次使用时还会按需自动下载：
> - 语音识别：`faster-whisper small`（约 484 MB，可换 tiny/base）
> - 本地合成（Piper）：第一次选「本地合成」时自动下 `zh_CN-huayan-x_low`（约 20 MB）
> - RVC 特征模型：第一次用变声时自动下 `ContentVec`（约 361 MB，2 分钟左右）
> - 虚拟声卡：设置 → 下载设置区 → 安装 VB-CABLE（带进度与驱动检测）
>
> 都走 `hf-mirror.com`，只下一次；更多音色 / Piper 模型仍可在设置里手动导入（个人文件不随包分发）。

## 默认热键（设置里都能改，最多 2 键）

| 功能 | 热键 |
|---|---|
| 截图翻译 | `Ctrl+F` |
| 翻译剪贴板 | `Ctrl+H` |
| 显示 / 隐藏悬浮窗 | `Ctrl+G` |
| 语音翻译开始 / 结束（点开再点关） | `Ctrl+.` |
| 实时字幕开始 / 结束 | `Ctrl+Alt+D` |
| 游戏贴字开关 | `F8` |
| 变声器直通开关 | `Ctrl+Alt+T` |

## 截图

实机演示（作者提供）：

| 截图翻译：框选出英文评价，悬浮窗直接给中文 | 语音翻译：系统声音 / 麦克风，原文译文都可朗读 |
|---|---|
| ![](docs/screenshots/translate-result.jpg) | ![](docs/screenshots/overlay-voice.jpg) |

| 框选区域 | 托盘菜单（所有功能入口） |
|---|---|
| ![](docs/screenshots/capture-select.jpg) | ![](docs/screenshots/tray-menu.jpg) |

| 设置 · 合成方式与 RVC 变声 | 设置 · 语音识别与实时字幕 | 设置 · 游戏贴字与热词表 |
|---|---|---|
| ![](docs/screenshots/settings-tts.jpg) | ![](docs/screenshots/settings-voice.jpg) | ![](docs/screenshots/settings-game.jpg) |

## 隐私

- 翻译走你选择的引擎：MyMemory（免费）/ 你自己的 DeepSeek API Key；不经过本项目任何服务器。
- 语音识别（faster-whisper small）**完全本地**，模型首用自动从 hf-mirror 下载。
- 朗读默认使用 edge 云端音色（会联网）；可选本地 Piper 离线合成。
- 配置与日志在 `%APPDATA%\Fuyi`；导入的音色 / RVC 模型也在那里，卸载时可一并删除。

## 已知限制

- **下载设置区**：设置最下面一键补装缺失组件——VB-CABLE 虚拟声卡、ContentVec、Whisper、本地音色；检测 → 下载 → 自动配置，装完即可用。
- **真独占全屏**（DirectDraw 独占）无法贴字，这是系统限制：请在游戏里改成「窗口 / 无边框全屏」，或右键 exe → 兼容性 → 勾选「禁用全屏优化」。
- RVC 单句转换 1–3 秒（GPU）/ 5–10 秒（CPU），「停止」在句间生效。
- 截图翻译依赖 OCR，艺术字 / 深色渐变背景识别率会下降。

## 从源码运行

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pythonw run.py
```

## 自己打安装包

```bat
python scripts/build_installer.py     :: 生成 dist\浮译-安装程序.exe
python scripts/make_icon.py           :: 重新生成 assets\fuyi.ico
```

## 目录

```
app/            主程序（overlay / voice / speech / subtitle / game / settings_ui …）
scripts/        图标生成、打安装包
installer/      安装程序源码
docs/           架构说明与截图
assets/         fuyi.ico
```

## 许可

MIT License，见 [LICENSE](LICENSE)。

## 参与

- 发现 bug、想加功能：先看 [KNOWN-ISSUES.md](KNOWN-ISSUES.md)，再开 Issue。
- 欢迎直接改：[CONTRIBUTING.md](CONTRIBUTING.md)。MIT，随便用、随便改、随便商用，署名随意。
