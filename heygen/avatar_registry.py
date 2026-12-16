# -*- coding: utf-8 -*-
"""
AvatarRegistry — 照片指纹 → avatar_id 持久缓存
================================================

两个作用：
  1. 同一张形象照在整个项目生命周期内只建档一次（付费版 API 建档 $1/次）
  2. 支持 preset_avatar_id：完全跳过云端建档，直接用 Web UI 免费建好的数字人
     —— 这是免费账号的唯一路径。实测(2026-08-19)：免费版调用
     create_photo_avatar 直接返回 403 forbidden("Avatar creation requires
     a paid plan")，是套餐等级硬性拦截，与 API 钱包余额无关，MCP/REST 皆然。
"""

import os
import json
import time
import hashlib
import threading

from .provider_base import HeyGenError


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class AvatarRegistry:
    """线程安全的照片指纹缓存，落盘为单个 JSON。"""

    def __init__(self, path: str, *, preset_avatar_id: str = "",
                 allow_creation: bool = False):
        self.path = path
        self.preset_avatar_id = (preset_avatar_id or "").strip()
        self.allow_creation = bool(allow_creation)
        self._lock = threading.Lock()
        self._data: dict = self._load()

        if self.allow_creation and self.preset_avatar_id:
            print(f"[HeyGen-Avatar] 🆕 每张照片将各自建档；建档被拒(免费版403)时"
                  f"退回预置形象 {self.preset_avatar_id}")
        elif self.allow_creation:
            print("[HeyGen-Avatar] 🆕 每张照片将各自建档（未配置 preset_avatar_id 兜底，"
                  "免费版建档被拒时 /api/preprocess 会直接失败）")
        elif self.preset_avatar_id:
            print(f"[HeyGen-Avatar] 📌 建档已禁用，统一使用预置形象 {self.preset_avatar_id}")
        else:
            print("[HeyGen-Avatar] ⚠️ 未配置 preset_avatar_id 且建档已禁用 —— "
                  "/api/preprocess 会失败。请在 HeyGen Web UI 免费建档后填写该项")

    # ── 持久化 ──

    def _load(self) -> dict:
        if not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"[HeyGen-Avatar] ⚠️ 缓存读取失败({e})，按空缓存处理")
            return {}

    def _save(self):
        """原子写：先写临时文件再替换，避免进程被杀时留下半个 JSON。"""
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ── 主流程 ──

    def ensure(self, provider, photo_path: str, name: str = "p2v_avatar") -> dict:
        """
        返回可用的数字人形象信息。三条路径，优先级从高到低：
          本地缓存 → 云端建档（每张照片各自建档，需 allow_creation=True）
                   → 建档被拒(403 付费墙)时退回预置形象兜底

        ⚠️ 优先级刻意把"每张照片各自建档"排在预置形象之前：预置形象只是免费
        账号绕不开建档付费墙时的兜底方案，不应该让所有上传的照片都共用同一个
        形象。付费账号下 allow_creation=True 时，每张新照片都会拿到自己独立
        的 avatar_id；免费账号下建档会 403，自动退回 preset_avatar_id（如果
        配置了的话），保证流程不中断，但退回时会在日志里明确提示。

        Returns:
            {"avatar_id", "supported_api_engines", "matting_supported",
             "source": "cache"|"created"|"preset", "avatar_cached": bool}
        """
        if not os.path.isfile(photo_path):
            raise HeyGenError(f"照片文件不存在: {photo_path}",
                              status=400, code="photo_not_found")

        digest = sha256_file(photo_path)

        # ① 本地缓存：这张照片之前已经建过档，或已经退回过预置形象——两种
        # 结果的 "source" 字段（"created"|"preset_fallback"）随记录一起存下来，
        # 命中缓存时原样带出，不会因为读的是缓存就丢失"这到底是不是专属形象"
        # 这个信息（app.py 落库时要看这个字段）。
        with self._lock:
            hit = self._data.get(digest)
        if hit:
            print(f"[HeyGen-Avatar] ♻️ 缓存命中: {hit['avatar_id']} "
                  f"(source={hit.get('source')})（不产生费用/不重试建档）")
            return {**hit, "avatar_cached": True}

        # ② 云端同名查重：本地缓存查不到时，先问云端有没有同名形象。
        # 这是防重复扣费的最后一道闸——2026-09-03 曾因响应解析 bug 导致
        # 缓存不落、同一张照片在 HeyGen 后台建了两个形象（$2 白花）。
        existing = provider.find_avatar_by_name(name)
        if existing:
            record = {
                "avatar_id": existing["id"],
                "supported_api_engines": existing.get("supported_api_engines", []),
                "matting_supported": existing.get("matting_supported", True),
                "name": name,
                "photo": os.path.basename(photo_path),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "source": "cloud_existing",
            }
            with self._lock:
                self._data[digest] = record
                self._save()
            print(f"[HeyGen-Avatar] ♻️ 复用云端已有形象并写入缓存: {record['avatar_id']}")
            return {**record, "avatar_cached": True}

        # ③ 云端建档：每张照片各自建档，需要显式允许（会产生费用/占用槽位）
        attempted_and_failed = False
        if self.allow_creation:
            try:
                print(f"[HeyGen-Avatar] 🆕 云端建档中（API 模式约 $1/次）: "
                      f"{os.path.basename(photo_path)}")
                info = provider.ensure_avatar(photo_path, name)
                record = {
                    "avatar_id": info["avatar_id"],
                    "supported_api_engines": info.get("supported_api_engines", []),
                    "matting_supported": info.get("matting_supported", True),
                    "name": name,
                    "photo": os.path.basename(photo_path),
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "source": "created",
                }
                with self._lock:
                    self._data[digest] = record
                    self._save()
                print(f"[HeyGen-Avatar] ✅ 建档完成并已缓存: {record['avatar_id']}")
                return {**record, "avatar_cached": False}
            except HeyGenError as e:
                # 实测(2026-08-19): 免费版调用 create_photo_avatar 直接返回
                # 403 forbidden("Avatar creation requires a paid plan")，与
                # API 钱包余额无关。只对这个特定错误退回预置形象兜底；其它
                # 错误（网络问题等）应该照常抛出，不能被静默吞掉。
                if e.status == 403 and self.preset_avatar_id:
                    attempted_and_failed = True
                    print(f"[HeyGen-Avatar] ⚠️ 建档被拒({e})，退回预置形象 "
                          f"{self.preset_avatar_id}（此照片未获得专属数字人，"
                          f"结果会被缓存，不会每次都重试建档）")
                else:
                    raise

        # ③ 预置形象兜底：免费版建档被拒时的保底方案，或直接禁用了建档。
        # 结果同样写入缓存——升级到付费套餐后如果想让已缓存过的照片重新
        # 尝试各自建档，需要手动清掉 heygen_avatars.json 里对应的条目。
        if self.preset_avatar_id:
            look = provider.get_avatar_look(self.preset_avatar_id)
            record = {
                "avatar_id": self.preset_avatar_id,
                "supported_api_engines": look.get("supported_api_engines", []),
                "matting_supported": look.get("matting_supported", True),
                "name": name,
                "photo": os.path.basename(photo_path),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "source": "preset_fallback",
            }
            with self._lock:
                self._data[digest] = record
                self._save()
            # 真的发起过建档请求(资产上传+调用)才失败退回的，不算"零成本"；
            # 直接禁用建档、从没尝试过的，才是真正的零成本 fallback。
            return {**record, "avatar_cached": not attempted_and_failed}

        raise HeyGenError(
            "云端建档已禁用且未配置 preset_avatar_id。请在 HeyGen Web UI 免费"
            "创建 Photo Avatar 后，把 avatar_id 填入 "
            "HEYGEN_CONFIG['preset_avatar_id']，或开启 allow_avatar_creation"
            "（需付费套餐，免费版会 403 forbidden）",
            status=403, code="avatar_creation_disabled",
        )

    def resolve_engine(self, requested: str, supported: list[str]) -> tuple[str, str | None]:
        """
        校验引擎可用性，不可用时回落。

        Returns:
            (engine_used, warning_or_None)
        """
        if not supported:
            return requested, None
        if requested in supported:
            return requested, None
        fallback = "avatar_iv" if "avatar_iv" in supported else supported[0]
        warn = (f"{requested} 不受该形象支持，回落 {fallback}"
                + ("（积分消耗约 6.7 倍）" if fallback in ("avatar_iv", "avatar_v") else ""))
        print(f"[HeyGen-Avatar] ⚠️ {warn}")
        return fallback, warn

    def stats(self) -> dict:
        with self._lock:
            return {"cached_avatars": len(self._data),
                    "preset_avatar_id": self.preset_avatar_id or None,
                    "allow_creation": self.allow_creation}
