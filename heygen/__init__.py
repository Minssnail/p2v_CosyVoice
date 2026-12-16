# -*- coding: utf-8 -*-
"""
HeyGen 云端数字人适配包
========================

供 heygen_dh_service.py (端口 9892) 使用，把 HeyGen 云端能力适配成与
本地 EchoMimicV2 (9890) / V3 (9891) 完全一致的 HTTP 契约。

模块：
  provider_base   Provider 抽象接口与异常定义
  provider_mock   本地伪造产物（0 配额，免费账号 / CI 回归）
  provider_mcp    MCP over Streamable HTTP + OAuth   [待实现]
  provider_rest   v3 REST + x-api-key                [待实现]
  media_adapter   webm(alpha) / 绿幕 → avatar_video.mp4 + alpha_matte.mp4
"""

import sys

# 强制将标准输出设为 utf-8，解决 Windows 下 GBK 控制台打印 emoji 报错
# （与 digital_human_service.py 的处理保持一致）
for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None and getattr(_stream, "encoding", "") != "utf-8":
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

from .provider_base import HeyGenError, HeyGenProvider
from .provider_mock import MockProvider

__all__ = ["HeyGenError", "HeyGenProvider", "MockProvider", "build_provider"]


def build_provider(config: dict) -> HeyGenProvider:
    """
    根据配置构造 Provider 实例。

    config["provider"]:
      "mock" — 本地伪造，零配额（免费账号 / 开发联调）
      "mcp"  — MCP + OAuth，走网页版包月积分
      "rest" — v3 REST + API Key，走独立 API 钱包
      "auto" — MCP 优先，401 时回落 REST

    Raises:
        HeyGenError: 未知 provider，或所需模块尚未实现
    """
    name = (config.get("provider") or "mock").lower()

    if name == "mock":
        return MockProvider(config)

    if name in ("mcp", "auto"):
        try:
            from .provider_mcp import McpProvider
        except ImportError as e:
            raise HeyGenError(
                f"provider={name} 需要 heygen/provider_mcp.py（尚未实现）: {e}",
                status=501, code="provider_not_implemented",
            )
        return McpProvider(config)

    if name == "rest":
        try:
            from .provider_rest import RestProvider
        except ImportError as e:
            raise HeyGenError(
                f"provider=rest 需要 heygen/provider_rest.py（尚未实现）: {e}",
                status=501, code="provider_not_implemented",
            )
        return RestProvider(config)

    raise HeyGenError(f"未知 provider: {name}", status=400, code="bad_provider")
