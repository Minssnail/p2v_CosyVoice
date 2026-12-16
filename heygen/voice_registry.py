# -*- coding: utf-8 -*-
"""
VoiceRegistry — 音频指纹 → voice_id 持久缓存
==============================================

与 avatar_registry.py 同构：同一段样本音频只克隆一次；支持 preset_voice_id
跳过克隆，直接用已经克隆好的声音（人工在 Web UI 克隆，或此前 API 克隆过）。

⚠️ 未实测，但强烈怀疑与 Photo Avatar 建档同规律：免费版大概率也会被
   套餐网关拒绝（clone_voice 是比建档更"高级"的能力）。因此默认
   allow_creation=False，与 AvatarRegistry 的安全默认一致。
"""

import os
import json
import time
import threading

from .avatar_registry import sha256_file
from .provider_base import HeyGenError


class VoiceRegistry:
    def __init__(self, path: str, *, preset_voice_id: str = "",
                allow_creation: bool = False):
        self.path = path
        self.preset_voice_id = (preset_voice_id or "").strip()
        self.allow_creation = bool(allow_creation)
        self._lock = threading.Lock()
        self._data: dict = self._load()

        if self.preset_voice_id:
            print(f"[HeyGen-Voice] 📌 使用预置声音 {self.preset_voice_id}，跳过克隆")
        elif not self.allow_creation:
            print("[HeyGen-Voice] ⚠️ 未配置 preset_voice_id 且克隆已禁用 —— "
                  "/api/voice/clone 会失败")

    def _load(self) -> dict:
        if not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"[HeyGen-Voice] ⚠️ 缓存读取失败({e})，按空缓存处理")
            return {}

    def _save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def ensure(self, provider, audio_path: str, name: str = "p2v_voice") -> dict:
        """
        返回可用的声音信息。优先级：preset → 本地缓存 → 云端克隆（需 allow_creation）。

        Returns:
            {"voice_id", "source": "preset"|"cache"|"created", "voice_cached": bool}
        """
        if not os.path.isfile(audio_path):
            raise HeyGenError(f"音频文件不存在: {audio_path}",
                              status=400, code="audio_not_found")

        if self.preset_voice_id:
            return {"voice_id": self.preset_voice_id, "source": "preset",
                   "voice_cached": True}

        digest = sha256_file(audio_path)
        with self._lock:
            hit = self._data.get(digest)
        if hit:
            print(f"[HeyGen-Voice] ♻️ 缓存命中: {hit['voice_id']}（不重复克隆）")
            return {**hit, "source": "cache", "voice_cached": True}

        if not self.allow_creation:
            raise HeyGenError(
                "声音克隆已禁用。请在 HeyGen Web UI 克隆声音后，把 voice_id "
                "填入 HEYGEN_CONFIG['preset_voice_id']，或将 "
                "allow_voice_cloning 设为 True（需付费套餐）",
                status=403, code="voice_cloning_disabled",
            )

        print(f"[HeyGen-Voice] 🆕 克隆中: {name} ({os.path.basename(audio_path)})")
        voice_id = provider.clone_voice(audio_path, name)
        record = {"voice_id": voice_id, "name": name,
                  "sample": os.path.basename(audio_path),
                  "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        with self._lock:
            self._data[digest] = record
            self._save()
        print(f"[HeyGen-Voice] ✅ 克隆完成并已缓存: {voice_id}")
        return {**record, "source": "created", "voice_cached": False}

    def stats(self) -> dict:
        with self._lock:
            return {"cached_voices": len(self._data),
                   "preset_voice_id": self.preset_voice_id or None,
                   "allow_voice_cloning": self.allow_creation}
