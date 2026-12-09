"""配置读写：设置保存在 %APPDATA%\\Fuyi\\settings.json。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

APP_NAME = "Fuyi"
log = logging.getLogger("fuyi.config")

DEFAULTS = {
    # 翻译引擎：mymemory（免费、免配置）| openai（任意 OpenAI 兼容接口，如 DeepSeek）
    "engine": "mymemory",
    "openai_base": "https://api.deepseek.com/v1",
    "openai_key": "",
    "openai_model": "deepseek-chat",
    # 界面
    "overlay_opacity": 0.95,
    "font_size": 14,
    "auto_hide_seconds": 0,      # 0 = 一直显示，直到点关闭
    # 热键
    "hotkey_capture": "ctrl+f",
    "hotkey_clipboard": "ctrl+h",
    "hotkey_show_hide": "ctrl+g",
    "hotkey_speech": "ctrl+.",
    "hotkey_subtitle": "ctrl+alt+d",
    "hotkey_talk": "ctrl+alt+t",
    "talk_output_device": "",
    "talk_voice_id": "",
    "talk_show_subtitle": True,
    "talk_whisper": "",
    "talk_translate": True,
    "talk_target_lang": "auto",
    "talk_denoise": "light",
    "talk_vad_rms": 0.012,
    "talk_silence_ms": 700,
    "talk_min_ms": 600,
    "talk_mode": "translate",        # translate=对讲变声（翻译后变声） / direct=直通变声（低延迟，只改音色）
    # 直通变声器（独立设置）
    "dc_window_ms": 900,
    "dc_hop_ms": 450,
    # 热词表与「译后替换」：缺省空表，老配置里的 hotwords_before/after 仍然兼容
    "hotwords": {},
    "hotwords_before": {},
    "hotwords_after": {},
    "talk_mic_device": "",          # 直通变声用的麦克风（空=系统默认）
    "direct_source": "mic",          # 直通变声声音来源：mic / system / both
    "dc_f0_key": 0,                  # 变声器独立变调（半音）
    "dc_f0_method": "harvest",       # 变声器独立音高算法
    "dc_index_rate": 0.75,           # 变声器独立检索比例
    "dc_protect": 0.33,              # 变声器独立音色保护
    "dc_rms_mix": 1.0,               # 变声器独立响度混合
    "direct_window_ms": 900,         # 直通变声：每次送进 RVC 的窗口长度
    "direct_hop_ms": 450,            # 直通变声：窗口前进步长（越小越连贯、推理越频繁）
    # 朗读
    "tts": True,
    "voice_id": "rvc:ys_funingna3",  # 默认用它调好的 RVC 声线；没有模型时自动回退云端
    "tts_mode": "local",         # local=本地 Piper 合成（离线）；cloud=云端 edge
    "auto_speak": False,         # 翻译完自动朗读译文
    "output_device": "",         # 朗读输出设备；空 = 跟随系统默认
    "speak_rate": 0,             # 附加语速偏移（-50 ~ +50）
    # RVC 变声（选 rvc:xxx 声线时生效）
    "rvc_f0_key": 4,             # 变调，半音
    "rvc_f0_method": "crepe",  # harvest 稳 / crepe 准（慢）
    "rvc_index_rate": 0.65,      # 检索比例 0~1
    "rvc_protect": 0.41,         # 音色保护 0~0.5
    "rvc_rms_mix": 0.93,          # 响度混合 0~1
    # 语音识别
    "whisper_model": "small",  # tiny / base / small / medium
    "audio_source": "mic",       # mic / system / both
    "subtitle_history_max": 10,  # 实时字幕历史记录最大句数
    # 硬件加速：auto（有 NVIDIA 就用 GPU）/ cpu / cuda
    "device": "auto",
    # 截屏
    "mask_opacity": 0.04,        # 框选时屏幕变暗程度 0~0.9（4% 几乎不变暗）
    # 游戏实时翻译（galgame / 单机 3A；不注入，需无边框窗口化）
    "game_enabled": False,
    "game_hotkey": "f8",         # 开/关游戏贴字
    "game_roi": [0, 0, 0, 0],    # 游戏文字区域（逻辑坐标）
    "game_roi_rel": [],          # 同上的归一化坐标（相对所在屏幕 0~1），换分辨率/全屏后仍能对齐
    "game_out_roi": [0, 0, 0, 0],  # 译文显示区域（用户自己框选；为空则在原文区域附近贴）
    "game_font_px": 0,           # 译文字号（像素）；0 = 按文字区域高度自动
    "game_anchor": "below",      # below / above / left / right / cover
    "game_size_ratio": 0.08,     # 字号系数（按区域高度的 8%×0.3 估算）
    "game_text_color": "#FFFFFF",
    "game_bg_alpha": 0.55,       # 译文背景黑底不透明度 0~1
    "game_opacity": 0.95,        # 译文整体不透明度
    "game_outline": True,        # 文字描边
    "game_font_family": "Microsoft YaHei UI",
    "game_bold": False,
    "game_fps": 2,               # 抓帧频率 1~10
    "game_only_foreground": False,
    "game_window_title": "",
    "game_auto_borderless": False,     # 仅作兼容保留：浮译不再自动按键改动游戏显示
    "game_target_lang": "zh-CN",
    "game_tts": False,          # 游戏模式出现新译文时自动朗读
    "game_voice_id": "rvc:ys_funingna3",  # 游戏朗读专用声音；空 = 跟朗读声音
}


def data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path() -> Path:
    return data_dir() / "settings.json"


def log_path() -> Path:
    return data_dir() / "fuyi.log"


def setup_logging() -> None:
    """把异常写进 %APPDATA%\\Fuyi\\fuyi.log；pythonw 启动时没有控制台，日志是唯一线索。"""
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        fh = logging.FileHandler(log_path(), encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception:
        pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)


def _coerce(data: dict) -> dict:
    """把用户手改/旧版本写坏的类型拉回合法范围；坏值一律回默认，别让启动/设置崩。"""
    def num(key, lo, hi, cast=int):
        try:
            data[key] = max(lo, min(hi, cast(data.get(key, DEFAULTS.get(key)))))
        except (TypeError, ValueError):
            data[key] = DEFAULTS.get(key)

    num("mask_opacity", 0.03, 0.9, float)
    num("font_size", 10, 48)
    num("subtitle_history_max", 10, 1000)
    num("game_fps", 1, 10)
    num("game_font_px", 0, 120)
    num("game_size_ratio", 0.02, 2.0, float)
    if data.get("device") not in ("auto", "cpu", "cuda"):
        data["device"] = "auto"
    if data.get("tts_mode") not in ("cloud", "local"):
        data["tts_mode"] = "cloud"
    if data.get("whisper_model") not in ("tiny", "base", "small"):
        data["whisper_model"] = "base"
    if data.get("game_anchor") not in ("below", "cover", "custom"):
        data["game_anchor"] = "below"
    for key in ("game_roi", "game_out_roi", "game_roi_rel"):
        v = data.get(key)
        if isinstance(v, (list, tuple)) and len(v) >= 4:
            try:
                data[key] = [int(float(x)) for x in v[:4]]
            except (TypeError, ValueError):
                data[key] = DEFAULTS.get(key)
        elif v is not None:
            data[key] = DEFAULTS.get(key)
    for key in DEFAULTS:
        if key.startswith("hotkey_") or key == "game_hotkey":
            if not isinstance(data.get(key), str):
                data[key] = DEFAULTS.get(key)
    return data


def load_settings() -> dict:
    data = dict(DEFAULTS)
    try:
        with open(settings_path(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            data.update(saved)
            # 老配置迁移：没写过 tts_mode 时按当前音色推断（piper: 即本地合成）
            if not saved.get("tts_mode"):
                vid = str(saved.get("voice_id") or "")
                data["tts_mode"] = "local" if vid.startswith("piper:") else "cloud"
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("读取设置失败，使用默认值：%s", e)
    return _coerce(data)


def save_settings(data: dict) -> bool:
    """写入设置；失败返回 False 并写日志（调用方要提示用户）。"""
    try:
        tmp = settings_path().with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, settings_path())
        return True
    except Exception as e:
        log.error("保存设置失败：%s", e)
        return False
