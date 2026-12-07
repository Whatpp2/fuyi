import sys, os
sys.path.insert(0, r"D:\ai555\06_项目\翻译工具-浮译")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
from app import config
from app.settings_ui import SettingsDialog
import app.subtitle as subtitle_mod

app = QApplication([])
cfg = config.load_settings()
dlg = SettingsDialog(engine=None)          # 只验证控件与 result_cfg
dlg.subtitle_history.setValue(30)
out = dlg.result_cfg()
assert out["subtitle_history_max"] == 30, out["subtitle_history_max"]
for k in ("hotkey_subtitle", "hotwords_after", "game_target_lang"):
    assert k in out, k
print("result_cfg ok")

# 对 SubtitleRecorder 的 update_cfg 做独立单元测试（绕开 Recorder() 构造）
from collections import deque
from threading import Lock

class FakeRecorder:
    pass

class FakeWin:
    def append_text(self, *a, **k): pass

# 手动构建实例（跳过 __init__ 中有问题的 speech.Recorder 调用）
r = subtitle_mod.SubtitleRecorder.__new__(subtitle_mod.SubtitleRecorder)
r.cfg = cfg
r.subtitle_window = FakeWin()
r._buffer_lock = Lock()
r.history_max = 10
r.history = deque(maxlen=10)

r.update_cfg({**cfg, "subtitle_history_max": 30})
assert r.history.maxlen == 30, r.history.maxlen
print("update_cfg ok")
