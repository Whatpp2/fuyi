"""翻译引擎：默认 MyMemory（免费免配置），可选任意 OpenAI 兼容接口（DeepSeek 等）。"""
from __future__ import annotations

import json
import re
import threading

import requests

from . import hotword

_CJK = re.compile(r"[\u3400-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")
_KANA = re.compile(r"[\u3040-\u30ff]")
_HANGUL = re.compile(r"[\uac00-\ud7af]")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_SENT_SPLIT = re.compile(r"(?<=[.!?;。！？；])\s*")

_LANG_NAMES = {
    "en": "English",
    "zh-CN": "Simplified Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}


class TranslateError(Exception):
    pass


_cache: dict[tuple, tuple[str, str]] = {}
_cache_lock = threading.Lock()


def detect_lang(text: str) -> str:
    """按比例判断，避免「中文界面里夹一句英文」被整段当成中文。"""
    cjk = len(_CJK.findall(text))
    latin = len(_LATIN.findall(text))
    if cjk == 0:
        return "en"
    if latin == 0:
        return "zh-CN"
    return "zh-CN" if cjk >= max(2, latin * 0.25) else "en"


def _target_for(src: str) -> str:
    return "en" if src.startswith("zh") else "zh-CN"


def detect_source(text: str) -> str:
    """比 detect_lang 多认日/韩/俄，供游戏模式用（游戏原文通常是英/日文）。"""
    t = text or ""
    kana = len(_KANA.findall(t))
    hangul = len(_HANGUL.findall(t))
    cyr = len(_CYRILLIC.findall(t))
    latin = len(_LATIN.findall(t))
    cjk = len(_CJK.findall(t))
    if kana >= 2 and kana >= latin * 0.2:
        return "ja"
    if hangul >= 2 and hangul >= latin * 0.2:
        return "ko"
    if cyr >= 2 and cyr >= latin * 0.2:
        return "ru"
    if cjk == 0:
        return "en"
    if latin == 0:
        return "zh-CN"
    return "zh-CN" if cjk >= max(2, latin * 0.25) else "en"


def translate_to(text: str, cfg: dict, target: str = "zh-CN") -> tuple[str, str]:
    """把 text 翻译成指定目标语言，返回 (译文, 实际引擎名)。游戏模式用。"""
    text = (text or "").strip()
    if not text:
        return "", ""
    src = detect_source(text)
    if src == target:
        return text, "原文"

    # 游戏模式同样走热词表：先判语言，再做翻译前替换
    text = hotword.apply_hotwords(text, cfg, before_translation=True)

    key = _cache_key(text, f"{src}>{target}", cfg)
    with _cache_lock:
        if key in _cache:
            return _cache[key]

    errors = []
    if cfg.get("engine") == "openai" and cfg.get("openai_key"):
        try:
            out = hotword.apply_hotwords(_openai(text, src, target, cfg), cfg, before_translation=False)
            _remember(key, out, "AI")
            return out, "AI"
        except Exception as e:
            errors.append(f"openai: {e}")

    try:
        out = hotword.apply_hotwords(_mymemory(text, src, target), cfg, before_translation=False)
        _remember(key, out, "MyMemory")
        return out, "MyMemory"
    except Exception as e:
        errors.append(f"mymemory: {e}")

    raise TranslateError("；".join(errors) or "翻译失败")


def _chunks(text: str, limit: int) -> list[str]:
    """按句子切块，保证每块不超过 limit 个字符。"""
    parts, buf = [], ""
    for s in _SENT_SPLIT.split(text):
        if not s:
            continue
        if len(buf) + len(s) + 1 <= limit:
            buf = (buf + " " + s).strip()
        else:
            if buf:
                parts.append(buf)
            buf = s
    if buf:
        parts.append(buf)
    # 单句超长时硬切
    out = []
    for p in parts:
        while len(p) > limit:
            out.append(p[:limit])
            p = p[limit:]
        if p:
            out.append(p)
    return out


def _cache_key(text: str, src: str, cfg: dict) -> tuple:
    """缓存要带上引擎配置：切换 MyMemory/OpenAI 或换 Key 后不能命中旧译文。"""
    engine_name = cfg.get("engine") or "mymemory"
    return (
        src,
        text,
        engine_name,
        cfg.get("openai_base") or "",
        cfg.get("openai_model") or "",
        (cfg.get("openai_key") or "")[:8],
    )


def translate(text: str, cfg: dict) -> str:
    """把 text 翻译成另一种语言（中↔英自动判断）。"""
    return translate_info(text, cfg)[0]


def translate_info(text: str, cfg: dict) -> tuple[str, str]:
    """返回 (译文, 实际使用的引擎名)。"""
    text = (text or "").strip()
    if not text:
        return "", ""
    
    # 先判语言，再做热词替换：热词只用于修正专名，不能影响语言检测
    src = detect_lang(text)
    text = hotword.apply_hotwords(text, cfg, before_translation=True)
    tgt = _target_for(src)
    key = _cache_key(text, src, cfg)
    with _cache_lock:
        if key in _cache:
            return _cache[key]

    errors = []
    if cfg.get("engine") == "openai" and cfg.get("openai_key"):
        try:
            out = _openai(text, src, tgt, cfg)
            out = hotword.apply_hotwords(out, cfg, before_translation=False)
            _remember(key, out, "AI")
            return out, "AI"
        except Exception as e:  # 主引擎失败时退回免费引擎
            errors.append(f"openai: {e}")

    try:
        out = _mymemory(text, src, tgt)
        out = hotword.apply_hotwords(out, cfg, before_translation=False)
        _remember(key, out, "MyMemory")
        return out, "MyMemory"
    except Exception as e:
        errors.append(f"mymemory: {e}")

    raise TranslateError("；".join(errors) or "翻译失败")


def _remember(key, out: str, used: str):
    with _cache_lock:
        if len(_cache) > 300:
            _cache.clear()
        _cache[key] = (out, used)


def _mymemory(text: str, src: str, tgt: str) -> str:
    pieces = _chunks(text, 450)
    out = []
    for p in pieces:
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": p, "langpair": f"{src}|{tgt}"},
            timeout=15,
        )
        r.raise_for_status()
        j = r.json()
        if int(j.get("responseStatus", 0)) != 200:
            raise TranslateError(j.get("responseDetails") or "MyMemory 拒绝请求")
        t = (j.get("responseData") or {}).get("translatedText") or ""
        if "MYMEMORY WARNING" in t.upper():
            raise TranslateError("MyMemory 今日免费额度用尽")
        out.append(t)
    return "".join(out).strip()


def _openai(text: str, src: str, tgt: str, cfg: dict) -> str:
    base = (cfg.get("openai_base") or "").rstrip("/")
    if not base:
        raise TranslateError("未配置接口地址")
    url = base + "/chat/completions"
    lang_name = _LANG_NAMES.get(tgt, tgt)
    system = (
        "You are a translation engine. Translate the user's text into "
        f"{lang_name}. Preserve the original meaning, tone and line breaks. "
        "Output only the translation, with no explanation, quotes or extra notes."
    )
    out = []
    for p in _chunks(text, 3000):
        payload = {
            "model": cfg.get("openai_model") or "deepseek-chat",
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": p},
            ],
        }
        r = requests.post(
            url,
            headers={
                "Authorization": "Bearer " + cfg.get("openai_key", ""),
                "Content-Type": "application/json",
            },
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=40,
        )
        if r.status_code != 200:
            raise TranslateError(f"HTTP {r.status_code}: {r.text[:160]}")
        j = r.json()
        try:
            out.append(j["choices"][0]["message"]["content"].strip())
        except Exception:
            raise TranslateError("接口返回格式不对：" + json.dumps(j)[:160])
    return "".join(out)
