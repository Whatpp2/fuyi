# 参与贡献 / Contributing

这个项目**随便改、随便用**（MIT）。你可以直接 Fork 后提 PR，也可以把它拆走做自己的产品。

## 提 Issue

- 先说清楚：**Windows 版本 + 游戏/软件名称 + 你按了哪个热键 + 期望 vs 实际**。
- 日志在 `%APPDATA%\Fuyi\fuyi.log`，贴最后 50 行即可（注意里面可能有窗口标题）。
- 截图/录屏更好，但别贴隐私内容。

## 提 PR

1. Fork → 建分支 `feat/xxx` 或 `fix/xxx`。
2. 本地跑通：

   ```bat
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   .venv\Scripts\pythonw run.py
   ```

3. 提交前至少做到：
   - `python -m compileall app` 通过；
   - 改动涉及 UI 的，附一张截图；
   - 改 `voice.py` / `speech.py` 的，说明是否实测过朗读/识别。
4. PR 描述里写清「改了哪个文件、为什么、怎么验证」。

## 硬规则

- **不允许**修改用户的游戏目录、写注册表启动项、静默改用户配置（设置只能用户自己点保存）。
- 不引入需要管理员权限才能运行的功能（管理员重启只作为可选按钮）。
- 新的网络请求必须在 README「隐私」一节说明。

## 代码结构

```
app/main.py          托盘、热键、各链路调度
app/overlay.py       悬浮窗（双语朗读 / 停止 / 语音·截屏按钮）
app/voice.py         朗读：edge 云端 / Piper 本地 / RVC 变声
app/speech.py        录音 + faster-whisper 转写
app/subtitle.py      实时字幕（VAD + 帧差）
app/game*.py         galgame 贴字（Win32 分层窗口）
app/settings_ui.py   设置对话框
```
