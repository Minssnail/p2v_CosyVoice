# -*- coding: utf-8 -*-
"""
本地敏感配置模板 — 请复制为 config_local.py 并填写实际值
    cp config_local.example.py config_local.py
"""

# ─── Flask ───
FLASK_SECRET_KEY = "请替换为随机字符串"

# ─── Azure Speech（备选 TTS，不使用可留空） ───
AZURE_SPEECH_KEY = ""
AZURE_SPEECH_REGION = "eastus"

# ─── CosyVoice 服务器集群 ───
COSYVOICE_SERVERS = [
    {"host": "YOUR_GPU_SERVER_IP", "port_range": (9880, 9888)},
    # 可添加更多服务器:
    # {"host": "ANOTHER_SERVER_IP", "port_range": (50050, 50055)},
]

# ─── 幻灯片版式智能识别（可选） ───
# 用本地部署的多模态模型判断哪些页面适合数字人出场（标题页/过渡页等）。
# 不配置则用内置默认值；模型服务不可达时自动回退"首尾页"启发式，不影响生成。
SLIDE_CLASSIFIER_CONFIG = {
    "endpoint": "http://10.255.1.118:8000/v1",  # vLLM OpenAI 兼容接口
    "model": "gemma-4-moe",
    "timeout": 60,        # 单页请求超时（秒）
    "max_workers": 4,     # 并发页数，调高会加重 vLLM 负载
    "max_image_px": 768,  # 缩略图送模型前的长边上限
    "enabled": True,      # 置 False 可整体关闭智能推荐
}
