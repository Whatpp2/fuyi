"""VC 辅助：用 transformers 加载 ContentVec（RVC v2 的 768 维内容特征）。"""

import os

import torch


def get_index_path_from_model(sid):
    root = os.getenv("index_root") or ""
    for dirpath, _, files in os.walk(root, topdown=False):
        for name in files:
            if name.endswith(".index") and "trained" not in name:
                if sid.split(".")[0] in os.path.join(dirpath, name):
                    return os.path.join(dirpath, name)
    return ""


class ContentVecModel(torch.nn.Module):
    """给 RVC 的 pipeline 用的 ContentVec 包装。

    pipeline 只需要 model.extract_features(source=..., padding_mask=..., output_layer=12)
    返回一个 tuple，[0] 是 (B, T, 768) 的特征。
    """

    def __init__(self, model_dir: str, device: str = "cpu"):
        super().__init__()
        from transformers import HubertModel

        self.net = HubertModel.from_pretrained(model_dir)
        self.net.eval()
        self.device = device

    def forward(self, *args, **kwargs):
        return self.extract_features(*args, **kwargs)

    def final_proj(self, feats):
        return feats

    def extract_features(self, source, padding_mask=None, output_layer=12, **kwargs):
        with torch.no_grad():
            src = source.to(self.device)
            # 半精度推理时输入是 fp16、模型是 fp32 会报 "Input type ... should be the same"
            dtype = next(self.net.parameters()).dtype
            if src.dtype != dtype:
                src = src.to(dtype)
            out = self.net(src, output_hidden_states=True)
            hidden = out.hidden_states[output_layer]
        return (hidden, None)


def _contentvec_dir(lib_dir):
    env = os.environ.get("FUYI_CONTENTVEC")
    if env and os.path.isdir(env):
        return env
    local = os.path.join(str(lib_dir), "base_model", "contentvec")
    if os.path.isdir(local):
        return local
    root = os.path.abspath(os.path.join(str(lib_dir), "..", ".."))
    return os.path.join(root, "models", "contentvec")


def load_hubert(config, lib_dir):
    model_dir = _contentvec_dir(lib_dir)
    device = getattr(config, "device", "cpu")
    model = ContentVecModel(model_dir, device=str(device))
    model = model.to(device).eval()
    if getattr(config, "is_half", False):
        # 与 pipeline 的 feats.half() 保持一致
        model = model.half()
    return model
