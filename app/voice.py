"""朗读引擎：系统语音（Windows SAPI）/ Edge 云语音 / 自己导入的 Piper 模型。"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("fuyi.voice")

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

try:
    from PySide6.QtTextToSpeech import QTextToSpeech

    _HAS_SYS_TTS = True
except Exception:
    _HAS_SYS_TTS = False

from .config import data_dir

# 内置云端音色（微软 Edge 朗读，需要联网；质量明显好于系统语音）
EDGE_VOICES: list[tuple[str, str, str]] = [
    ("en-US-AriaNeural", "Aria · 女声·美音", "en-US"),
    ("en-US-EmmaNeural", "Emma · 女声·美音（自然）", "en-US"),
    ("en-US-AndrewNeural", "Andrew · 男声·美音", "en-US"),
    ("en-US-GuyNeural", "Guy · 男声·美音", "en-US"),
    ("en-GB-SoniaNeural", "Sonia · 女声·英音", "en-GB"),
    ("en-GB-RyanNeural", "Ryan · 男声·英音", "en-GB"),
    ("zh-CN-XiaoxiaoNeural", "晓晓 · 女声·普通话", "zh-CN"),
    ("zh-CN-XiaoyiNeural", "晓伊 · 女声·普通话（年轻）", "zh-CN"),
    ("zh-CN-YunxiNeural", "云希 · 男声·普通话", "zh-CN"),
    ("zh-CN-YunyangNeural", "云扬 · 男声·普通话（播报）", "zh-CN"),
    ("zh-HK-HiuMaanNeural", "曉曼 · 女声·粤语", "zh-HK"),
    ("ja-JP-NanamiNeural", "Nanami · 女声·日语", "ja-JP"),
    ("ko-KR-SunHiNeural", "SunHi · 女声·韩语", "ko-KR"),
]

AUTO_EDGE = "edge:auto"
_sys_cache: list[VoiceInfo] | None = None


@dataclass
class VoiceInfo:
    vid: str
    name: str
    lang: str
    provider: str  # system / edge / piper
    note: str = ""


def voices_dir() -> Path:
    d = data_dir() / "voices"
    d.mkdir(parents=True, exist_ok=True)
    return d



PIPER_DEFAULT = {"zh": "zh_CN-huayan-x_low", "en": "en_US-lessac-medium"}
PIPER_DOWNLOAD = {
    "zh_CN-huayan-x_low": "zh/zh_CN/huayan/x_low/zh_CN-huayan-x_low",
    "zh_CN-huayan-medium": "zh/zh_CN/huayan/medium/zh_CN-huayan-medium",
    "en_US-lessac-medium": "en/en_US/lessac/medium/en_US-lessac-medium",
}

_PIPER_SYNTH_CACHE: dict[str, object] = {}


def piper_synth(text: str, stem: str, out: Path) -> bool:
    """用本地 Piper 音色把 text 合成到 out（wav）。音色没装则返回 False。"""
    onnx = voices_dir() / f"{stem}.onnx"
    if not onnx.exists():
        return False
    import wave

    from piper_tts import PiperVoice

    key = str(onnx)
    v = _PIPER_SYNTH_CACHE.get(key)
    if v is None:
        cfg = onnx.with_suffix(".onnx.json")
        kwargs = {}
        edir = espeak_data_dir()
        if edir:
            kwargs["espeak_data_dir"] = edir
        v = PiperVoice.load(str(onnx), config_path=str(cfg) if cfg.exists() else None, **kwargs)
        _PIPER_SYNTH_CACHE[key] = v
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as wf:
        v.synthesize_wav(text, wf)
    return True


def _tts_tmp(name: str) -> Path:
    d = data_dir() / "tts"
    d.mkdir(parents=True, exist_ok=True)
    return d / name


_SPLIT_RE = re.compile(r"(?<=[。！？!?；;．\.])\s*")


def split_sentences(text: str) -> list[str]:
    """按句末标点切分，保留顺序；只把「…」「”」这类极短碎片并到上一句。

    之前会按 60 字合并，导致多句被拼成一块、朗读没有停顿。
    """
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in _SPLIT_RE.split(text) if p and p.strip()]
    out: list[str] = []
    for p in parts:
        if out and len(p) <= 3:
            out[-1] += p
        else:
            out.append(p)
    return out or [text]


def list_edge_voices() -> list[VoiceInfo]:
    out = [
        VoiceInfo(AUTO_EDGE, "自动（按语言选：中文晓晓 / 英文 Aria）", "auto", "edge", "内置"),
    ]
    for vid, name, lang in EDGE_VOICES:
        out.append(VoiceInfo(f"edge:{vid}", name, lang, "edge", "内置·需联网"))
    return out


def list_piper_voices() -> list[VoiceInfo]:
    out = []
    for f in sorted(voices_dir().glob("*.onnx")):
        meta = ""
        cfg = f.with_suffix(".onnx.json")
        if cfg.exists():
            try:
                import json

                data = json.loads(cfg.read_text(encoding="utf-8"))
                lang = (data.get("language") or {}).get("code") or ""
                meta = lang
            except Exception:
                meta = ""
        out.append(VoiceInfo(f"piper:{f.stem}", f.stem, meta or "?", "piper", "导入模型"))
    return out


def rvc_models_dir() -> Path:
    d = data_dir() / "rvc"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_rvc_voices() -> list[VoiceInfo]:
    from .rvc_engine import scan_models

    out = []
    for m in scan_models(rvc_models_dir()):
        out.append(
            VoiceInfo(f"rvc:{m['name']}", m["name"], "", "rvc", "RVC 变声·离线·CPU 慢")
        )
    return out


def import_rvc_model(src_pth: Path, src_index: Path | None = None) -> VoiceInfo:
    """把 RVC 的 .pth（可选 .index）复制进声音目录。"""
    from .config import log

    src_pth = Path(src_pth)
    if src_pth.suffix.lower() != ".pth":
        raise ValueError("请选择 RVC 模型文件（*.pth）")
    dst_dir = rvc_models_dir() / src_pth.stem
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_pth, dst_dir / src_pth.name)
    if src_index:
        src_index = Path(src_index)
        shutil.copyfile(src_index, dst_dir / src_index.name)
    else:  # 同目录下同名 .index 一起带过去
        for cand in src_pth.parent.glob("*.index"):
            if src_pth.stem.split("_")[0] in cand.name:
                shutil.copyfile(cand, dst_dir / cand.name)
                break
    log.info("导入 RVC 模型：%s", src_pth.stem)
    return VoiceInfo(f"rvc:{src_pth.stem}", src_pth.stem, "", "rvc", "RVC 变声·离线·CPU 慢")


def list_system_voices() -> list[VoiceInfo]:
    global _sys_cache
    if not _HAS_SYS_TTS:
        return []
    if _sys_cache is not None:
        return list(_sys_cache)
    out = []
    try:
        tts = QTextToSpeech()
        for v in tts.availableVoices():
            try:
                loc = v.locale().name()
            except Exception:
                loc = ""
            out.append(VoiceInfo(f"sys:{v.name()}", v.name(), loc, "system", "系统语音·离线"))
    except Exception:
        pass
    _sys_cache = out
    return list(out)


def all_voices() -> list[VoiceInfo]:
    return (
        list_edge_voices() + list_system_voices() + list_piper_voices() + list_rvc_voices()
    )


def describe(vid: str) -> str:
    if not vid:
        vid = AUTO_EDGE
    for v in all_voices():
        if v.vid == vid:
            return f"{v.name}（{v.note}）"
    return vid


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in text or "")


def text_lang(text: str) -> str:
    """粗判文本语言：edge 音色只能读自己语言的文本，选错会合成失败并回退系统语音。"""
    t = text or ""
    if any("\u3040" <= c <= "\u30ff" for c in t):  # 假名
        return "ja"
    if any("\uac00" <= c <= "\ud7af" for c in t):  # 谚文
        return "ko"
    if has_cjk(t):
        return "zh"
    return "en"


AUTO_BY_LANG = {
    "zh": "zh-CN-XiaoxiaoNeural",
    "ja": "ja-JP-NanamiNeural",
    "ko": "ko-KR-SunHiNeural",
    "en": "en-US-AriaNeural",
}


_SAMPLES = {
    "zh": "这是一段语音试听，你好，我是浮译。",
    "ja": "これは音声の試聴です。こんにちは、浮訳です。",
    "ko": "안녕하세요. 음성 미리듣기입니다.",
    "en": "Hi, this is a voice preview from Fuyi.",
}


def voice_lang(vid: str) -> str:
    if not vid or vid == AUTO_EDGE:
        return "zh"
    for v in all_voices():
        if v.vid == vid:
            return v.lang or ""
    return ""


def sample_text(vid: str) -> str:
    """试听用的样例句：必须和音色语言一致，否则 edge 会合成失败并静默回退系统语音。"""
    lang = (voice_lang(vid) or "").lower()
    if lang.startswith("zh") or not lang:
        return _SAMPLES["zh"]
    if lang.startswith("ja"):
        return _SAMPLES["ja"]
    if lang.startswith("ko"):
        return _SAMPLES["ko"]
    return _SAMPLES["en"]


_espeak_ascii_dir: Path | None = None


def espeak_data_dir() -> str | None:
    """piper 的 espeak-ng 数据目录必须是 ASCII 路径。

    espeak-ng 是 C 库，用 ANSI 路径打开 phontab —— 用户名含中文时
    （如 C:\\Users\\唐\\...）会报 "No such file or directory" 并直接失败。
    遇到非 ASCII 路径就复制一份到 %PROGRAMDATA%\\Fuyi\\espeak-ng-data（只复制一次，18 MB）。
    """
    global _espeak_ascii_dir
    try:
        from piper_tts.voice import ESPEAK_DATA_DIR
    except Exception:
        return None
    src = Path(str(ESPEAK_DATA_DIR))
    if not (src / "phontab").exists():
        return None
    if str(src).isascii():
        return str(src)
    if _espeak_ascii_dir is not None:
        return str(_espeak_ascii_dir)
    base = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Fuyi" / "espeak-ng-data"
    try:
        if not (base / "phontab").exists():
            base.parent.mkdir(parents=True, exist_ok=True)
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            shutil.copytree(src, base)
        _espeak_ascii_dir = base
        return str(base)
    except Exception:
        return None


def import_piper_model(src_onnx: Path) -> VoiceInfo:
    """把用户选的 Piper 语音（.onnx + 同名 .onnx.json）复制到声音目录。"""
    src_onnx = Path(src_onnx)
    if src_onnx.suffix.lower() != ".onnx":
        raise ValueError("请选择 Piper 语音模型文件（*.onnx）")
    cfg = src_onnx.with_suffix(".onnx.json")
    if not cfg.exists():
        raise ValueError(
            "缺少同名配置文件：" + cfg.name + "\nPiper 模型需要 .onnx 和 .onnx.json 两个文件放在一起。"
        )
    stem = src_onnx.stem
    dst = voices_dir() / src_onnx.name
    shutil.copyfile(src_onnx, dst)
    shutil.copyfile(cfg, voices_dir() / cfg.name)
    lang = "?"
    try:
        import json

        data = json.loads(cfg.read_text(encoding="utf-8"))
        lang = (data.get("language") or {}).get("code") or "?"
    except Exception:
        pass
    return VoiceInfo(f"piper:{stem}", stem, lang, "piper", "导入模型")


class TtsEngine(QObject):
    """对外只暴露 speak(text, lang_hint) / stop()。"""

    failed = Signal(str)
    progress = Signal(str)  # 首次自动下载模型时的进度提示（只改状态行）
    _fileReady = Signal(str)
    _sysRequested = Signal(str)

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = dict(cfg or {})
        self._sys = None
        self._player = None
        self._audio = None
        self._piper_cache: dict[str, object] = {}
        self._rvc_engine = None
        self._lock = threading.Lock()
        self._last_file: Path | None = None
        self._last_text = ""
        self._fallback_voice = ""
        # 渐进播放：第 1 句先播，其余句在后台继续合成/变声，播完一句取下一句
        self._queue: list[str] = []
        self._queue_done = True
        self._queue_running = False
        self._queue_temp: list[str] = []
        self._seq = 0
        self._rvc_lock = threading.Lock()
        self._fileReady.connect(self._play, Qt.QueuedConnection)
        self._sysRequested.connect(self._speak_sys_queued, Qt.QueuedConnection)

    # ---------- 对外 ----------
    def update_cfg(self, cfg: dict):
        self.cfg = dict(cfg or {})

    def speak(self, text: str, force_voice: str | None = None):
        text = (text or "").strip()
        if not text:
            self.failed.emit("没有可朗读的文字")
            return
        if not self.cfg.get("tts", True) and force_voice is None:
            # 弹窗按钮显式点击时 overlay 会传 force_voice，不受这个总开关影响
            self.failed.emit("朗读总开关是关闭状态（设置里的「翻译完成后自动朗读」不影响按钮）")
            return
        vid = force_voice if force_voice is not None else (self.cfg.get("voice_id") or AUTO_EDGE)
        log.info("朗读请求：音色=%s 文本=%r", vid, text[:40])
        # 「合成方式」是总开关：cloud 走 edge，local 走本地 Piper（完全离线）。
        # 用户可能切过模式但音色还是旧 provider 的，这里强制归一。
        mode = str(self.cfg.get("tts_mode") or "cloud").lower()
        if force_voice is None:
            if mode == "local" and not vid.startswith(("piper:", "rvc:")):
                stem = self._piper_for(text)
                if not stem:
                    self.failed.emit("本地合成需要先「选择声音 → 导入声音模型」导入 Piper .onnx 模型")
                    return
                vid = f"piper:{stem}"
            elif mode != "local" and vid.startswith("piper:"):
                vid = f"edge:{AUTO_BY_LANG[text_lang(text)]}"
        # 兜底：只写了 provider 前缀（piper: / rvc:）时取第一个可用的，别拿空名去拼路径
        if vid.startswith("piper:") and not vid[6:].strip():
            pis = list_piper_voices()
            if not pis:
                self.failed.emit("还没导入本地 Piper 模型：选择声音 → 导入声音模型（.onnx）")
                return
            vid = f"piper:{self._piper_for(text)}"
        if vid.startswith("rvc:") and not vid[4:].strip():
            rv = list_rvc_voices()
            if not rv:
                self.failed.emit("还没导入 RVC 模型：RVC 变声 → 导入 RVC 模型（.pth）")
                return
            vid = rv[0].vid
        # 「自动」不是真实音色名，试听/朗读前必须先按文本语言换成具体音色，
        # 否则 edge 会报 Invalid voice 'auto' 并静默回退系统语音（听起来「声音没变」）。
        want = text_lang(text)
        if not vid or vid == AUTO_EDGE:
            vid = f"edge:{AUTO_BY_LANG[want]}"
        elif vid.startswith("edge:"):
            # 选的是英文音色却要读中文（或反过来）时，edge 合成必失败，
            # 表现同样是「悄悄换成系统语音」；这里改成自动换成同语言的音色。
            cur = (voice_lang(vid) or "")[:2].lower()
            if cur and cur != want and cur in ("zh", "en", "ja", "ko"):
                vid = f"edge:{AUTO_BY_LANG[want]}"
        # 失败回退系统语音时，若用户本来就选了某个系统音色，就沿用那个
        self._fallback_voice = vid[4:] if vid.startswith("sys:") else ""
        self._last_text = text
        self._reset_queue()
        self.stop()
        try:
            if vid.startswith("edge:"):
                self._speak_edge(text, vid[5:])
            elif vid.startswith("piper:"):
                self._speak_piper(text, vid[6:])
            elif vid.startswith("rvc:"):
                self._speak_rvc(text, vid[4:])
            elif vid.startswith("sys:"):
                self._speak_sys(text, vid[4:])
            else:
                self._speak_sys(text, "")
        except Exception as e:  # 云语音失败回退系统语音
            try:
                self._speak_sys(text, self._fallback_voice)
            except Exception:
                self.failed.emit(f"朗读失败：{e}")

    def stop(self):
        """停止当前朗读：打断播放、丢弃排队音频，并让还在合成中的线程作废。"""
        self._reset_queue()  # 内部 +1，让进行中的合成作废
        try:
            if self._player is not None:
                self._player.stop()
                self._player.setSource(QUrl())  # 释放 Windows 媒体句柄，临时文件才能删
        except Exception:
            pass
        try:
            if self._sys is not None:
                self._sys.stop()
        except Exception:
            pass

    # ---------- 系统语音 ----------
    def _sys_engine(self):
        if self._sys is None:
            if not _HAS_SYS_TTS:
                raise RuntimeError("系统语音模块不可用")
            self._sys = QTextToSpeech()
        return self._sys

    def _speak_sys(self, text: str, voice_name: str):
        from PySide6.QtCore import QLocale

        tts = self._sys_engine()
        want_zh = has_cjk(text)
        voices = tts.availableVoices()
        chosen = None
        for v in voices:
            if voice_name and v.name() == voice_name:
                chosen = v
                break
        if chosen is None:
            for v in voices:
                loc = ""
                try:
                    loc = v.locale().name().lower()
                except Exception:
                    pass
                if want_zh and loc.startswith("zh"):
                    chosen = v
                    break
                if not want_zh and loc.startswith("en"):
                    chosen = v
                    break
        try:
            tts.setLocale(QLocale("zh_CN" if want_zh else "en_US"))
        except Exception:
            pass
        if chosen is not None:
            try:
                tts.setVoice(chosen)
            except Exception:
                pass
        try:
            rate = int(self.cfg.get("speak_rate", 0) or 0)
            # -50~+50 → QTextToSpeech 的 -1.0~1.0
            tts.setRate(max(-1.0, min(1.0, rate / 50.0)))
        except Exception:
            pass
        tts.stop()
        tts.say(text)

    # ---------- 云端语音 ----------
    def _speak_edge(self, text: str, short_name: str):
        """逐句合成：第一句好就先播，后面的排队；句子之间天然有停顿。"""
        rate = int(self.cfg.get("speak_rate", 0) or 0)
        sents = split_sentences(text) or [text]
        my_seq = self._seq

        def synth(sent: str, out):
            import edge_tts

            async def run():
                kwargs = {}
                if rate:
                    kwargs["rate"] = f"{max(-50, min(50, rate)):+d}%"
                await edge_tts.Communicate(sent, short_name, **kwargs).save(str(out))

            asyncio.run(run())

        def work():
            first = True
            for sent in sents:
                if self._seq != my_seq:
                    return
                out = _tts_tmp(f"edge_{uuid.uuid4().hex[:8]}.mp3")
                try:
                    synth(sent, out)
                except Exception as e:
                    out.unlink(missing_ok=True)
                    if self._seq != my_seq:
                        return
                    self.failed.emit(f"云端语音失败（已改用系统语音）：{e}")
                    self._sysRequested.emit(text)
                    return
                if self._seq != my_seq:
                    out.unlink(missing_ok=True)
                    return
                self._queue_temp.append(str(out))
                if first:
                    self._queue_running = True
                    self._queue_done = len(sents) == 1
                    self._fileReady.emit(str(out))
                    first = False
                else:
                    self._queue.append(str(out))
            self._queue_done = True

        threading.Thread(target=work, daemon=True).start()

    # ---------- 导入的 Piper 模型 ----------
    def _piper(self, stem: str):
        with self._lock:
            if stem in self._piper_cache:
                return self._piper_cache[stem]
            from piper_tts import PiperVoice

            onnx = voices_dir() / f"{stem}.onnx"
            cfg = onnx.with_suffix(".onnx.json")
            kwargs = {}
            edir = espeak_data_dir()
            if edir:
                kwargs["espeak_data_dir"] = edir
            v = PiperVoice.load(
                str(onnx), config_path=str(cfg) if cfg.exists() else None, **kwargs
            )
            self._piper_cache[stem] = v
            return v

    def _ensure_piper(self, stem: str):
        """本地 Piper 音色缺失时按语言自动下载（安装版首次用本地合成会走这里）。"""
        voices_dir().mkdir(parents=True, exist_ok=True)
        if (voices_dir() / f"{stem}.onnx").exists() and (voices_dir() / f"{stem}.onnx.json").exists():
            return
        lang = "zh" if ("zh" in stem.lower() or "huayan" in stem.lower()) else "en"
        target = PIPER_DEFAULT.get(lang, "")
        if (voices_dir() / f"{target}.onnx").exists():
            return
        repo_path = PIPER_DOWNLOAD.get(stem) or PIPER_DOWNLOAD.get(target)
        if not repo_path:
            raise RuntimeError(
                f"本地没有 Piper 音色：{stem}；请到「选择声音 → 导入声音模型」导入 .onnx"
            )
        base = f"https://hf-mirror.com/rhasspy/piper-voices/resolve/main/{repo_path}"
        self.progress.emit(f"首次使用本地合成：正在下载音色 {stem}（约 20 MB）…")
        import urllib.request

        for suffix in (".onnx", ".onnx.json"):
            dst = voices_dir() / f"{stem}{suffix}"
            if dst.exists():
                continue
            urllib.request.urlretrieve(base + suffix, dst)
        self.progress.emit("本地音色下载完成，开始合成")

    def _speak_piper(self, text: str, stem: str):
        """本地 Piper 也逐句合成，避免整段一口气读完。"""
        sents = split_sentences(text) or [text]
        my_seq = self._seq

        def synth(sent: str, out):
            voice = self._piper(stem)
            with wave.open(str(out), "wb") as wf:
                voice.synthesize_wav(sent, wf)

        def work():
            first = True
            try:
                self._ensure_piper(stem)
            except Exception as e:
                self.failed.emit(f"模型朗读失败（已改用系统语音）：{e}")
                self._sysRequested.emit(text)
                return
            for sent in sents:
                if self._seq != my_seq:
                    return
                out = _tts_tmp(f"piper_{stem}_{uuid.uuid4().hex[:6]}.wav")
                try:
                    synth(sent, out)
                except Exception as e:
                    out.unlink(missing_ok=True)
                    self.failed.emit(f"模型朗读失败（已改用系统语音）：{e}")
                    self._sysRequested.emit(text)
                    return
                if self._seq != my_seq:
                    out.unlink(missing_ok=True)
                    return
                self._queue_temp.append(str(out))
                if first:
                    self._queue_running = True
                    self._queue_done = len(sents) == 1
                    self._fileReady.emit(str(out))
                    first = False
                else:
                    self._queue.append(str(out))
            self._queue_done = True

        threading.Thread(target=work, daemon=True).start()

    # ---------- RVC 变声（TTS 先生成，再换成目标音色） ----------
    def reset_rvc(self):
        """设备/模型路径变了以后丢掉旧引擎，下一次朗读重建（否则还按旧设备跑）。"""
        self._rvc_engine = None
        self._piper_cache.clear()

    def _rvc(self):
        # 预热线程与首次朗读可能同时进来，必须只建一个（否则重复 load 模型，双份显存）
        with self._rvc_lock:
            if self._rvc_engine is None:
                from .rvc_engine import shared_engine

                self._rvc_engine = shared_engine(self.cfg.get("device", "auto") or "auto")
            return self._rvc_engine

    def _mode(self) -> str:
        """cloud = edge 云端合成；local = 本地 Piper（离线）。"""
        return "local" if str(self.cfg.get("tts_mode") or "cloud").lower() == "local" else "cloud"

    def _first_piper_stem(self) -> str:
        vs = list_piper_voices()
        if not vs:
            return ""
        return vs[0].vid.split(":", 1)[-1]

    def _piper_for(self, text: str) -> str:
        """本地合成按文本语言挑模型：zh→zh_CN，en→en_US，ja→ja_JP，ko→ko_KR。"""
        want = text_lang(text)  # "zh" / "en" / "ja" / "ko"
        vs = list_piper_voices()
        if not vs:
            return ""
        for v in vs:
            stem = v.vid.split(":", 1)[-1].lower()
            if want and stem.startswith(want):
                return v.vid.split(":", 1)[-1]
        return vs[0].vid.split(":", 1)[-1]

    def _rvc_params(self) -> dict:
        return {
            "f0_up_key": int(self.cfg.get("rvc_f0_key", 0) or 0),
            "f0_method": str(self.cfg.get("rvc_f0_method", "harvest") or "harvest"),
            "index_rate": float(self.cfg.get("rvc_index_rate", 0.75) or 0),
            "protect": float(self.cfg.get("rvc_protect", 0.33) or 0),
            "rms_mix_rate": float(self.cfg.get("rvc_rms_mix", 1.0) or 0),
        }

    def _reset_queue(self):
        """开始新朗读时清空上一轮的渐进队列，避免串音。"""
        self._seq += 1
        self._queue.clear()
        self._queue_done = True
        self._queue_running = False
        for p in self._queue_temp:
            try:
                Path(p).unlink(missing_ok=True)
            except Exception:
                pass
        self._queue_temp.clear()

    def _next_chunk(self):
        """当前这句播完，取下一句已变好的音频；还没变好就稍后再试（有超时，避免无限轮询）。"""
        if self._queue:
            self._queue_wait = 0
            self._play(self._queue.pop(0))
        elif self._queue_running and not self._queue_done:
            self._queue_wait = getattr(self, "_queue_wait", 0) + 1
            if self._queue_wait > 40:  # ≈5 秒还没等到下一块 → 结束本轮
                log.warning("RVC 队列等待超时，结束本轮朗读")
                self._queue_running = False
                self._queue_done = True
                self._queue_wait = 0
                return
            QTimer.singleShot(120, self._next_chunk)
        else:
            self._queue_wait = 0
            self._queue_running = False

    def _speak_rvc(self, text: str, model_name: str):
        from .rvc_engine import ensure_contentvec, scan_models

        try:
            ensure_contentvec(progress=lambda m: self.progress.emit(m))
        except Exception as exc:
            self.failed.emit(f"RVC 需要 ContentVec 特征模型，自动下载失败：{exc}")
            self._sysRequested.emit(text)
            return

        models = {m["name"]: m for m in scan_models(rvc_models_dir())}
        model = models.get(model_name)
        if model is None:
            lang0 = text_lang(text)
            self.failed.emit(f"找不到 RVC 模型 {model_name}，已改用云端音色")
            self._speak_edge(text, AUTO_BY_LANG[lang0])
            return
        lang = text_lang(text)
        voice = AUTO_BY_LANG[lang]
        rate = int(self.cfg.get("speak_rate", 0) or 0)
        sents = split_sentences(text) or [text]
        my_seq = self._seq
        first_latency: list[float] = []

        def synth_and_convert(sent: str, base: Path, out: Path):
            t_s = time.time()
            if self._mode() == "local" and self._piper_for(sent):  # 本地 Piper 打底：整条链路离线
                stem = self._piper_for(sent)
                base_kind = "piper"
                piper_voice = self._piper(stem)
                with wave.open(str(base), "wb") as wf:
                    piper_voice.synthesize_wav(sent, wf)
            else:
                base_kind = "edge"
                import edge_tts

                async def run():
                    kwargs = {}
                    if rate:
                        kwargs["rate"] = f"{max(-50, min(50, rate)):+d}%"
                    await edge_tts.Communicate(sent, voice, **kwargs).save(str(base))

                asyncio.run(run())
            t_s = time.time() - t_s
            try:
                import soundfile as _sf

                _frames = _sf.info(str(base)).frames
                if _frames < 1200:  # <0.075s：RVC 会因空数组崩「zero-size array」
                    log.warning("跳过过短分句（%d 帧）：%r", _frames, sent[:20])
                    return False
            except Exception:
                pass
            engine = self._rvc()
            t_l = time.time()
            engine.load(model["pth"], model["index"])
            t_l = time.time() - t_l
            t_c = time.time()
            audio, sr = engine.convert(base, model["index"], self._rvc_params())
            t_c = time.time() - t_c
            import soundfile as sf

            sf.write(str(out), audio, sr)
            log.info(
                "RVC 分句：底音=%s 合成 %.2fs 加载 %.2fs 变声 %.2fs（音频 %.2fs）",
                base_kind, t_s, t_l, t_c, len(audio) / max(1, sr),
            )
            return True

        def work():
            t_start = time.time()
            try:
                for i, sent in enumerate(sents):
                    if self._seq != my_seq:  # 已被新的朗读取代
                        return
                    use_local = self._mode() == "local" and self._piper_for(sent)
                    ext = "wav" if use_local else "mp3"
                    base = _tts_tmp(f"rvc_base_{uuid.uuid4().hex[:8]}.{ext}")
                    out = _tts_tmp(f"rvc_{model_name}_{uuid.uuid4().hex[:6]}.wav")
                    try:
                        if not synth_and_convert(sent, base, out):
                            continue
                    finally:
                        try:
                            base.unlink(missing_ok=True)
                        except Exception:
                            pass
                    if self._seq != my_seq:
                        out.unlink(missing_ok=True)
                        return
                    self._queue_temp.append(str(out))
                    if not first_latency:
                        first_latency.append(time.time() - t_start)
                        self._queue_running = True
                        self._queue_done = len(sents) == 1
                        log.info(
                            "RVC %s：首句 %.2fs（%s），共 %d 句",
                            model_name,
                            first_latency[0],
                            getattr(self._rvc(), "device", "?"),
                            len(sents),
                        )
                        self._fileReady.emit(str(out))
                    else:
                        self._queue.append(str(out))
                self._queue_done = True
            except Exception as e:
                self._queue_running = False
                self._queue_done = True
                self._queue.clear()
                if self._seq != my_seq:  # 用户已点停止，静默收场
                    return
                log.exception("RVC 渐进朗读失败")
                self.failed.emit(f"RVC 变声失败（已改用系统语音）：{e}")
                self._sysRequested.emit(text)

        threading.Thread(target=work, daemon=True).start()

    def _speak_sys_queued(self, text: str):
        try:
            self._speak_sys(text, self._fallback_voice)
        except Exception as e:
            self.failed.emit(f"朗读失败：{e}")

    # ---------- 播放 ----------
    def _on_media_status(self, status):
        try:
            if status == QMediaPlayer.MediaStatus.LoadedMedia:
                player = self._player
                if player is not None:
                    log.info("已加载音频：时长 %d ms", int(player.duration()))
            elif status == QMediaPlayer.MediaStatus.InvalidMedia:
                log.warning("音频无法播放：%s", getattr(self._player, "errorString", lambda: "")())
                self.failed.emit("音频无法播放（格式不支持或文件损坏）")
            elif status == QMediaPlayer.MediaStatus.EndOfMedia:
                if self._queue_running:
                    QTimer.singleShot(0, self._next_chunk)
        except Exception:
            pass

    def _play(self, path: str):
        from PySide6.QtMultimedia import QMediaDevices

        old_file = self._last_file
        if self._player is not None:
            try:
                self._player.stop()
                self._player.setSource(QUrl())
                self._player.deleteLater()
            except Exception:
                pass
        player = QMediaPlayer()
        audio = QAudioOutput()
        player.setAudioOutput(audio)
        audio.setVolume(1.0)

        device = QMediaDevices.defaultAudioOutput()
        want_desc = str(self.cfg.get("output_device", "") or "")
        if want_desc:
            for dev in QMediaDevices.audioOutputs():
                if dev.description() == want_desc:
                    device = dev
                    break
        if device is not None and not device.isNull():
            try:
                audio.setDevice(device)
                log.info("播放设备：%s", device.description())
            except Exception as e:
                log.warning("设置播放设备失败：%s", e)
        else:
            log.warning("没有可用的音频输出设备")

        def on_error(err, text):
            log.warning("播放失败（%s）：%s（文件 %s）", err, text, path)
            # 播放层失败也回退系统语音，保证「点了有声音」
            self.failed.emit(f"播放失败，已改用系统语音：{text or err}")
            if self._last_text:
                self._sysRequested.emit(self._last_text)

        try:
            size = Path(path).stat().st_size
        except OSError:
            log.warning("音频文件不存在（多半是点了停止）：%s", path)
            self.failed.emit("朗读已停止")
            return

        player.errorOccurred.connect(on_error)
        player.mediaStatusChanged.connect(self._on_media_status)
        player.setSource(QUrl.fromLocalFile(str(path)))
        player.play()
        log.info("开始朗读：%s（%d 字节）", Path(path).name, size)
        self._player = player
        self._audio = audio
        self._last_file = Path(path)
        # 上一段合成出来的临时音频在新文件开始播放后就可以删了
        if old_file is not None and old_file != Path(path):
            try:
                old_file.unlink(missing_ok=True)
            except Exception:
                pass
