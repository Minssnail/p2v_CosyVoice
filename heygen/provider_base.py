# -*- coding: utf-8 -*-
"""
HeyGen Provider 抽象接口
=========================

三种实现共享同一套契约，使 9892 服务可以在
  mock（本地伪造，0 配额） / mcp（包月积分） / rest（API 钱包）
之间热切换而无需改动上层代码。

调用顺序（由 heygen_dh_service.py 编排）：
    ensure_avatar()  →  upload_asset(audio)  →  create_video()
                     →  poll_video()          →  download_video()
"""

import abc


# ================= ❗ 异常 =================

class HeyGenError(RuntimeError):
    """
    统一异常。status 直接作为 9892 对上游返回的 HTTP 状态码，
    code 为机器可读标识，便于 digital_human.py 决定是否降级本地引擎。

    常用组合：
      400 audio_too_long / missing_purpose   参数问题，未消耗配额
      401 token_expired                      OAuth 失效
      402 free_quota_exhausted / credits_exhausted / watermark_rejected
      409 too_many_concurrent
      501 provider_not_implemented
      502 cloud_error                        云端返回失败
      504 poll_timeout                       轮询超时
    """

    def __init__(self, message: str, *, status: int = 502,
                 code: str = "cloud_error", detail: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.detail = detail or {}

    def to_dict(self) -> dict:
        payload = {"error": self.code, "message": str(self)}
        if self.detail:
            payload["detail"] = self.detail
        return payload


# ================= 🔌 Provider 接口 =================

class HeyGenProvider(abc.ABC):
    """所有 Provider 的基类。实现方必须保证返回值结构一致。"""

    name: str = "base"

    # ── 状态 ──

    @abc.abstractmethod
    def health(self) -> dict:
        """
        Returns:
            {"status": "ok"|"degraded", "provider": str,
             "cloud_reachable": bool, "plan_tier": str, ...}
        """

    @abc.abstractmethod
    def get_balance(self) -> dict:
        """
        Returns:
            {"unit": "credits"|"usd", "remaining": float, "plan_tier": str}
        """

    # ── 形象 ──

    @abc.abstractmethod
    def ensure_avatar(self, photo_path: str, name: str) -> dict:
        """
        确保云端存在可用的数字人形象。命中 preset_avatar_id 或本地缓存时不产生费用。

        Returns:
            {"avatar_id": str, "supported_api_engines": list[str],
             "matting_supported": bool, "source": "preset"|"cache"|"created"}
        """

    @abc.abstractmethod
    def get_avatar_look(self, avatar_id: str) -> dict:
        """
        Returns:
            {"id": str, "status": str, "supported_api_engines": list[str], ...}
        """

    def find_avatar_by_name(self, name: str) -> dict | None:
        """
        按名称在云端账号里查找已存在的形象（防重复建档的最后一道闸）。

        本地 sha256 缓存丢失/被清时，仅靠缓存查重会导致同一照片在 HeyGen
        后台重复建档重复扣费（2026-09-03 实际发生过）。建档前先按名称问一次
        云端，能挡住这类事故。默认返回 None（Mock 等实现无需支持）。
        """
        return None

    # ── 声音 ──

    @abc.abstractmethod
    def clone_voice(self, audio_path: str, name: str) -> str:
        """
        提交声音克隆并阻塞轮询至完成，返回 voice_id。

        克隆是异步任务（云端返回 voice_clone_id，需轮询 get_voice 直到
        status="complete"），但对调用方（VoiceRegistry）呈现为同步调用，
        与 ensure_avatar() 对建档轮询的处理方式一致。
        """

    # ── 资产 ──

    @abc.abstractmethod
    def upload_asset(self, path: str, content_type: str) -> str:
        """上传本地文件，返回 asset_id。"""

    # ── 生成 ──

    @abc.abstractmethod
    def create_video(self, avatar_id: str, audio_asset_id: str | None, **opts) -> str:
        """
        提交生成任务，立即返回 video_id（不阻塞）。

        两种互斥的驱动方式（与 HeyGen API 语义一致）：
          A) audio_asset_id 传实际 asset_id —— 用上传的音频驱动口型（现有链路，
             CosyVoice 已渲染好的 WAV，只做口型同步，音色不变）
          B) audio_asset_id=None，opts 里带 script + voice_id —— 用 HeyGen 自己的
             TTS（配合克隆声音）直接从文本生成语音 + 口型（脚本驱动模式）

        opts 常用键：
            output_format  "webm"(带 alpha) | "mp4"
            engine         "avatar_iii" | "avatar_iv" | "avatar_v"
            resolution     "720p" | "1080p"
            aspect_ratio   "9:16" | "16:9" ...
            motion_prompt  str | None（仅 Avatar IV）
            background     dict | None（webm 时必须为 None）
            title          str
            script         str | None（模式 B）
            voice_id       str | None（模式 B）
        """

    @abc.abstractmethod
    def poll_video(self, video_id: str, timeout: int = 900,
                   poll_interval: int = 5) -> dict:
        """
        阻塞轮询直到完成/失败/超时。

        Returns:
            {"status": "completed", "video_url": str, "duration": float,
             "watermarked": bool, "output_format": "webm"|"mp4"}

        Raises:
            HeyGenError(504) 超时；HeyGenError(502) 云端失败
        """

    @abc.abstractmethod
    def download_video(self, video_url: str, out_path: str) -> str:
        """把生成结果落到本地 out_path，返回该路径。"""

    # ── 生命周期 ──

    def close(self):
        """释放连接等资源。默认无操作。"""
        return None
