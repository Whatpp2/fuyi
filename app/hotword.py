"""热词表：用户自定义专业术语映射（游戏专有名词、人名等）。

用法：
    cfg = {"hotwords": {"HP": "生命值", "NPC": "非玩家角色"}}
    text = apply_hotwords("HP is low, talk to NPC", cfg)
    # → "生命值 is low, talk to 非玩家角色"
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("fuyi.hotword")


def apply_hotwords(text: str, cfg: dict, before_translation: bool = True) -> str:
    """应用热词替换。
    
    Args:
        text: 原文本
        cfg: 配置字典（hotwords 字段）
        before_translation: True=翻译前替换原文，False=翻译后替换译文
        
    Returns:
        替换后的文本
    """
    text = (text or "").strip()
    if not text:
        return text
    
    # 兼容两种配置格式：
    # 1. {"hotwords": {"原词": "替换词"}}
    # 2. {"hotwords_before": {...}, "hotwords_after": {...}}
    if before_translation:
        mapping = cfg.get("hotwords_before") or cfg.get("hotwords") or {}
    else:
        mapping = cfg.get("hotwords_after") or {}
    
    if not mapping or not isinstance(mapping, dict):
        return text
    
    # 按长度降序排序：先替换长词，避免短词误匹配
    # 例如："HP bar" → 应该先匹配 "HP bar" 而不是单独 "HP"
    items = sorted(mapping.items(), key=lambda x: len(x[0]), reverse=True)
    
    for original, replacement in items:
        if not original or not replacement:
            continue
        
        # 转义正则特殊字符
        pattern = re.escape(original)
        
        # 忽略大小写匹配，保留边界词匹配（避免误替部分词）
        # \b 在中文中无效，所以只在纯英文词时加边界
        if original.isascii() and original.replace("_", "").replace("-", "").isalnum():
            pattern = r"\b" + pattern + r"\b"
        
        try:
            text = re.sub(pattern, lambda m: replacement, text, flags=re.IGNORECASE)
        except Exception as e:
            log.debug("热词替换失败：%s → %s：%s", original, replacement, e)
    
    return text


def parse_hotwords_text(text: str) -> dict[str, str]:
    """解析热词表文本（每行一对：原词=替换词）。
    
    格式支持：
        原词=替换词
        原词 = 替换词
        # 注释行
        空行忽略
        
    Returns:
        热词字典
    """
    result = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        
        if "=" not in line:
            log.debug("跳过无效热词行：%s", line)
            continue
        
        parts = line.split("=", 1)
        if len(parts) != 2:
            continue
        
        original = parts[0].strip()
        replacement = parts[1].strip()
        
        if original and replacement:
            result[original] = replacement
    
    return result


def hotwords_to_text(mapping: dict[str, str]) -> str:
    """热词字典转文本（供UI编辑）。"""
    if not mapping:
        return ""
    
    lines = []
    for original, replacement in sorted(mapping.items()):
        lines.append(f"{original}={replacement}")
    
    return "\n".join(lines)
