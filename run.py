"""浮译：任何窗口上的截图/剪贴板英中互译。"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
os.environ.setdefault("PYTHONUTF8", "1")
# CUDA 显存碎片：8 GB 及以下显卡上避免 RVC/Whisper 反复切换时 OOM
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "max_split_size_mb:256")
# 避免 huggingface 连不上的卡顿（模型只在首次下载用）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
