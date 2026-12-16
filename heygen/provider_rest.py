# -*- coding: utf-8 -*-
"""
RestProvider — 通过 HeyGen v3 REST API（API Key，走独立 API 钱包）驱动云端数字人
================================================================================

与 McpProvider 的区别只在传输层，对外接口完全一致，9892 服务可以在两者之间热切换。

选它的理由：**API Key 账号能建档**。实测(2026-08-19)网页版免费账号走 MCP 调
create_photo_avatar 会被套餐网关 403 拒绝；而开通了 API 服务的账号走 REST 用的
是钱包余额（$1/次建档），不受网页版套餐等级限制。

端点路径全部经过实测确认 (2026-09-03, 账号 elibwudi@gmail.com)：

    GET  /v3/users/me                       账号信息 + 钱包余额
    POST /v3/assets                         资产上传（multipart，字段名必须是 file）
    POST /v3/avatars                        建档（type=photo）
    GET  /v3/avatars?ownership=private      形象分组列表
    GET  /v3/avatars/looks?group_id=X       某分组下的 look 列表
    GET  /v3/avatars/looks/{lookId}         单个 look 详情（含 supported_api_engines）
    POST /v3/videos                         提交生成
    GET  /v3/videos/{videoId}               查询生成状态
    POST /v3/voices/clone                   声音克隆
    GET  /v3/voices/{voiceId}               查询克隆状态

⚠️ 踩过的坑（已在代码里规避）：
  - `POST /v3/assets` 必须用 multipart/form-data 且字段名为 `file`，直接 PUT
    裸字节会返回 400 invalid_parameter。
  - look 详情路径是 `/v3/avatars/looks/{id}`，不是 `/v3/avatar-looks/{id}`
    也不是 `/v3/avatars/{id}/looks`（这两个都 404）。
  - 一个 photo avatar 的 group_id 和 look id 可能相同，但传给生成接口的必须
    是 **look id**。
"""

import os
import time
import threading

import httpx

from .provider_base import HeyGenProvider, HeyGenError

_DEFAULT_BASE = "https://api.heygen.com"

_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
    ".webm": "video/webm", ".mp4": "video/mp4",
}


def _content_type(path: str) -> str:
    return _CONTENT_TYPES.get(os.path.splitext(path)[1].lower(),
                              "application/octet-stream")


class RestProvider(HeyGenProvider):
    name = "rest"

    def __init__(self, config: dict | None = None):
        cfg = config or {}
        self.cfg = cfg
        self.base = (cfg.get("rest_endpoint") or _DEFAULT_BASE).rstrip("/")
        self.plan_tier = cfg.get("plan_tier", "api")

        self.api_key = (cfg.get("api_key") or "").strip()
        if not self.api_key:
            raise HeyGenError(
                "provider=rest 需要在 HEYGEN_CONFIG['api_key'] 里配置 API Key",
                status=401, code="missing_api_key",
            )

        self._http = httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self._lock = threading.Lock()
        print(f"[HeyGen-REST] 🔌 RestProvider 就绪 | endpoint={self.base} "
              f"key={self.api_key[:10]}...")

    # ================= 🔧 底层请求 =================

    def _headers(self, *, json_body: bool = True) -> dict:
        h = {"X-Api-Key": self.api_key, "Accept": "application/json"}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method: str, path_or_url: str, *, retries: int = 4,
                 **kwargs) -> httpx.Response:
        """
        带瞬时网络异常重试的请求包装，避免裸 httpx 异常冒到 Flask 变成 500 HTML。

        retries 默认 4 次、指数退避（0.5/1/2/4s，累计约 7.5s）。
        ⚠️ 不要调回 1 次：实测到 HeyGen 会间歇性抛
        `SSL: UNEXPECTED_EOF_WHILE_READING`，2026-09-04 一天内出现三次，其中一次
        发生在**视频已提交、正在轮询**的阶段——重试次数不够直接放弃，等于云端
        已扣费($0.32)但产物没拿到，钱白花。轮询阶段的请求尤其要扛住抖动。
        """
        url = (path_or_url if path_or_url.startswith("http")
               else f"{self.base}{path_or_url}")
        last_exc = None
        delay = 0.5
        for attempt in range(retries + 1):
            try:
                return self._http.request(method, url, **kwargs)
            except httpx.TransportError as e:
                last_exc = e
                if attempt < retries:
                    print(f"[HeyGen-REST] ⚠️ 网络瞬时异常({e})，"
                          f"{delay:.1f}s 后重试 ({attempt + 1}/{retries})")
                    time.sleep(delay)
                    delay = min(delay * 2, 4.0)
        raise HeyGenError(f"网络请求失败(已重试{retries}次): {last_exc}",
                          status=502, code="network_error")

    def _call(self, method: str, path: str, **kwargs) -> dict:
        """
        调用 REST 接口并解包 {"data": ...} 信封。

        认证头在这里统一注入：调用方不传 headers 时自动补上 X-Api-Key，传了则
        以调用方的为准（multipart 上传要省掉 Content-Type 交给 httpx 生成
        boundary）。不这样做的话，任何忘记传 headers 的调用点都会静默变成
        匿名请求并被接口以 401 Unauthorized 拒绝。
        """
        if "headers" not in kwargs:
            # 带 json= 的请求交给 httpx 自动设 Content-Type，这里只补认证
            kwargs["headers"] = {"X-Api-Key": self.api_key,
                                 "Accept": "application/json"}
        resp = self._request(method, path, **kwargs)

        try:
            payload = resp.json()
        except ValueError:
            if resp.status_code >= 400:
                raise HeyGenError(
                    f"{method} {path} 失败 (HTTP {resp.status_code}): {resp.text[:200]}",
                    status=resp.status_code, code="cloud_error")
            return {}

        err = payload.get("error")
        if resp.status_code >= 400 or err:
            if isinstance(err, dict):
                code = err.get("code") or "cloud_error"
                msg = err.get("message") or str(err)
            else:
                code = "cloud_error"
                msg = str(err or payload)[:300]
            raise HeyGenError(f"{msg}", status=resp.status_code, code=code,
                              detail=payload)

        data = payload.get("data")
        return data if data is not None else payload

    # ================= 📊 状态 =================

    def health(self) -> dict:
        try:
            me = self._call("GET", "/v3/users/me")
            wallet = me.get("wallet") or {}
            return {"status": "ok", "provider": "rest", "cloud_reachable": True,
                    "plan_tier": me.get("billing_type", self.plan_tier),
                    "email": me.get("email"),
                    "wallet_balance": wallet.get("remaining_balance")}
        except HeyGenError as e:
            return {"status": "degraded", "provider": "rest",
                    "cloud_reachable": False, "plan_tier": self.plan_tier,
                    "error": e.to_dict()}

    def get_balance(self) -> dict:
        me = self._call("GET", "/v3/users/me")
        wallet = me.get("wallet") or {}
        return {
            "unit": wallet.get("currency", "usd"),
            "remaining": wallet.get("remaining_balance"),
            "plan_tier": me.get("billing_type", self.plan_tier),
        }

    # ================= 📦 资产 =================

    def upload_asset(self, path: str, content_type: str) -> str:
        """
        上传本地文件，返回 asset_id。

        ⚠️ 必须用 multipart/form-data 且字段名为 `file`——直接 PUT 裸字节会被
        接口以 400 invalid_parameter 拒绝（实测踩过）。
        """
        if not os.path.isfile(path):
            raise HeyGenError(f"待上传文件不存在: {path}",
                              status=400, code="asset_not_found")

        filename = os.path.basename(path)
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = self._call(
                "POST", "/v3/assets",
                headers={"X-Api-Key": self.api_key, "Accept": "application/json"},
                files={"file": (filename, f, content_type or _content_type(path))},
            )

        asset_id = data.get("asset_id") or data.get("id")
        if not asset_id:
            raise HeyGenError(f"资产上传响应缺少 asset_id: {data}",
                              status=502, code="bad_response")
        print(f"[HeyGen-REST] 📦 资产上传完成: {filename} "
              f"({size/1024:.0f}KB) → {asset_id}")
        return asset_id

    # ================= 🧍 形象 =================

    def ensure_avatar(self, photo_path: str, name: str) -> dict:
        """上传照片并建档（消耗钱包余额，约 $1/次），阻塞轮询至 ready。"""
        if not os.path.isfile(photo_path):
            raise HeyGenError(f"照片文件不存在: {photo_path}",
                              status=400, code="photo_not_found")

        asset_id = self.upload_asset(photo_path, _content_type(photo_path))
        print(f"[HeyGen-REST] 🆕 建档中（约 $1/次）: {name} (asset={asset_id})")

        created = self._call("POST", "/v3/avatars", headers=self._headers(), json={
            "type": "photo",
            "name": name,
            "file": {"type": "asset_id", "asset_id": asset_id},
        })

        # 实测+官方 OpenAPI 确认 (2026-09-03)：响应形状是
        #   {"data": {"avatar_item": {...}, "avatar_group": {...}}}
        # look id 在 avatar_item.id（这才是传给 /v3/videos 的 avatar_id），
        # group id 在 avatar_group.id。此前猜的 id/avatar_id/group_id 平铺字段
        # 全都不存在——曾导致建档已扣费成功但本地解析 502、缓存不落、
        # 下一次调用又重复建档重复扣费。保留平铺字段作兜底以防接口再变。
        avatar_item = created.get("avatar_item") or {}
        avatar_group = created.get("avatar_group") or {}
        avatar_id = (avatar_item.get("id") or avatar_group.get("id")
                     or created.get("id") or created.get("avatar_id")
                     or created.get("group_id"))
        if not avatar_id:
            raise HeyGenError(f"建档响应缺少 avatar id: {created}",
                              status=502, code="bad_response")

        look = self._poll_avatar_ready(avatar_id, timeout=300)
        return {
            "avatar_id": look["id"],
            "supported_api_engines": look.get("supported_api_engines", []),
            "matting_supported": look.get("matting_supported", True),
            "source": "created",
        }

    def _poll_avatar_ready(self, avatar_id: str, *, timeout: int,
                           interval: int = 5) -> dict:
        """
        轮询直到形象训练完成。传入的 id 可能是 group id，因此先按 look 查，
        查不到再按 group 展开取第一个 look。
        """
        deadline = time.time() + timeout
        while True:
            look = self._resolve_look(avatar_id)
            status = (look.get("status") or "").lower()
            if status in ("completed", "ready"):
                print(f"[HeyGen-REST] ✅ 建档完成: {look['id']} "
                      f"engines={look.get('supported_api_engines')}")
                return look
            if status in ("failed", "error"):
                raise HeyGenError(f"建档失败: {look.get('error') or status}",
                                  status=502, code="avatar_training_failed")
            if time.time() > deadline:
                raise HeyGenError(f"建档轮询超时 (>{timeout}s): {avatar_id}",
                                  status=504, code="avatar_training_timeout")
            time.sleep(interval)

    def _resolve_look(self, avatar_id: str) -> dict:
        """把 group id 或 look id 统一解析成一条 look 记录。"""
        try:
            return self._call("GET", f"/v3/avatars/looks/{avatar_id}",
                              headers=self._headers())
        except HeyGenError as e:
            if e.status != 404:
                raise
        looks = self._call("GET", "/v3/avatars/looks",
                           headers=self._headers(),
                           params={"group_id": avatar_id, "limit": 1})
        items = looks if isinstance(looks, list) else looks.get("data", [])
        if not items:
            raise HeyGenError(f"未找到 avatar 对应的 look: {avatar_id}",
                              status=404, code="avatar_not_found")
        return items[0]

    def get_avatar_look(self, avatar_id: str) -> dict:
        return self._resolve_look(avatar_id)

    def find_avatar_by_name(self, name: str) -> dict | None:
        """
        遍历账号私有形象按名称精确匹配，命中则返回其 look 记录。

        防重复建档的云端兜底：本地缓存失效时（清缓存/换机器/解析 bug），
        没有这层检查会直接再建一个 $1 的重复形象。
        """
        token = None
        for _ in range(10):  # 最多翻 10 页，防御性上限
            params = {"ownership": "private", "limit": 50}
            if token:
                params["token"] = token
            page = self._call("GET", "/v3/avatars", params=params)
            items = page if isinstance(page, list) else page.get("data", [])
            for a in (items or []):
                if a.get("name") == name:
                    print(f"[HeyGen-REST] ♻️ 云端已有同名形象: {name} → "
                          f"{a.get('id')}（复用，不再建档）")
                    return self._resolve_look(a["id"])
            token = None if isinstance(page, list) else page.get("next_token")
            if not token:
                break
        return None

    # ================= 🎙️ 声音克隆 =================

    def clone_voice(self, audio_path: str, name: str) -> str:
        if not os.path.isfile(audio_path):
            raise HeyGenError(f"音频文件不存在: {audio_path}",
                              status=400, code="audio_not_found")

        asset_id = self.upload_asset(audio_path, _content_type(audio_path))
        print(f"[HeyGen-REST] 🎙️ 声音克隆中: {name} (asset={asset_id})")

        created = self._call("POST", "/v3/voices/clone", headers=self._headers(),
                             json={"voice_name": name,
                                   "audio": {"type": "asset_id", "asset_id": asset_id}})
        voice_id = (created.get("voice_clone_id") or created.get("voice_id")
                    or created.get("id"))
        if not voice_id:
            raise HeyGenError(f"克隆响应缺少 voice id: {created}",
                              status=502, code="bad_response")

        deadline = time.time() + 300
        while True:
            info = self._call("GET", f"/v3/voices/{voice_id}",
                              headers=self._headers())
            status = (info.get("status") or info.get("clone_status") or "").lower()
            if status in ("complete", "completed", "ready"):
                print(f"[HeyGen-REST] ✅ 声音克隆完成: {voice_id}")
                return info.get("voice_id", voice_id)
            if status in ("failed", "error"):
                raise HeyGenError(f"声音克隆失败: {info.get('error') or status}",
                                  status=502, code="voice_cloning_failed")
            if time.time() > deadline:
                raise HeyGenError(f"声音克隆轮询超时: {voice_id}",
                                  status=504, code="voice_cloning_timeout")
            time.sleep(5)

    # ================= 🎬 生成 =================

    def create_video(self, avatar_id: str, audio_asset_id: str | None, **opts) -> str:
        payload: dict = {"type": "avatar", "avatar_id": avatar_id}

        # 二选一驱动方式：上传音频口型同步 vs 脚本+克隆声音（HeyGen 自己 TTS）
        script = opts.get("script")
        voice_id = opts.get("voice_id")
        if audio_asset_id:
            payload["audio_asset_id"] = audio_asset_id
        elif script and voice_id:
            payload["script"] = script
            payload["voice_id"] = voice_id
        else:
            raise HeyGenError(
                "create_video 需要 audio_asset_id，或同时提供 script + voice_id",
                status=400, code="missing_audio_source")

        if opts.get("output_format"):
            payload["output_format"] = opts["output_format"]
        if opts.get("engine"):
            payload["engine"] = {"type": opts["engine"]}
        if opts.get("resolution"):
            payload["resolution"] = opts["resolution"]
        if opts.get("aspect_ratio"):
            payload["aspect_ratio"] = opts["aspect_ratio"]
        if opts.get("fit"):
            payload["fit"] = opts["fit"]
        if opts.get("motion_prompt"):
            payload["motion_prompt"] = opts["motion_prompt"]
        # expressiveness: high|medium|low，仅照片数字人 + Avatar IV 支持。
        # 省略时云端按 low 处理——这正是此前 IV 实测动作幅度反而低于 III 的原因。
        # avatar_v 会直接拒绝该参数（不是忽略，是报错），故必须限定只在 IV 下发送。
        if opts.get("expressiveness") and opts.get("engine") == "avatar_iv":
            payload["expressiveness"] = opts["expressiveness"]
        if opts.get("background"):
            payload["background"] = opts["background"]
        if opts.get("title"):
            payload["title"] = opts["title"]

        result = self._call("POST", "/v3/videos", headers=self._headers(),
                            json=payload)
        video_id = result.get("video_id") or result.get("id")
        if not video_id:
            raise HeyGenError(f"生成响应缺少 video id: {result}",
                              status=502, code="bad_response")
        print(f"[HeyGen-REST] 🎬 任务已提交: {video_id} "
              f"({opts.get('output_format')}, {opts.get('engine')}, "
              f"{opts.get('resolution')})")
        return video_id

    def poll_video(self, video_id: str, timeout: int = 900,
                   poll_interval: int = 5) -> dict:
        deadline = time.time() + timeout
        consecutive_errors = 0
        while True:
            # 轮询阶段的网络失败不能直接放弃：视频此时已提交并开始扣费，
            # 放弃 = 钱花了但产物没拿到（2026-09-04 实际发生过，损失 $0.32）。
            # 单次查询失败就继续等下一轮，只有连续失败很多次才认定真的断了。
            try:
                info = self._call("GET", f"/v3/videos/{video_id}",
                                  headers=self._headers())
                consecutive_errors = 0
            except HeyGenError as e:
                if e.code not in ("network_error", "cloud_error") or e.status >= 500:
                    consecutive_errors += 1
                    if consecutive_errors >= 5:
                        raise HeyGenError(
                            f"轮询连续 {consecutive_errors} 次失败，放弃: {e}",
                            status=502, code="poll_failed")
                    print(f"[HeyGen-REST] ⚠️ 轮询第 {consecutive_errors} 次失败"
                          f"（视频 {video_id} 仍在云端生成中），"
                          f"{poll_interval}s 后重试: {e}")
                    if time.time() > deadline:
                        raise HeyGenError(f"轮询超时 (>{timeout}s): {video_id}",
                                          status=504, code="poll_timeout")
                    time.sleep(poll_interval)
                    continue
                raise
            status = (info.get("status") or "").lower()

            if status in ("completed", "complete", "success"):
                url = info.get("video_url") or info.get("url")
                return {
                    "status": "completed",
                    "video_url": url,
                    "duration": info.get("duration"),
                    "output_format": "webm" if str(url or "").split("?")[0]
                                     .endswith(".webm") else "mp4",
                    "watermarked": bool(info.get("watermarked", False)),
                }
            if status in ("failed", "error"):
                raise HeyGenError(f"HeyGen 生成失败: {info.get('error') or info}",
                                  status=502, code="cloud_error", detail=info)
            if time.time() > deadline:
                raise HeyGenError(f"轮询超时 (>{timeout}s): {video_id}",
                                  status=504, code="poll_timeout")
            time.sleep(poll_interval)

    def download_video(self, video_url: str, out_path: str, *,
                       _retried: bool = False) -> str:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        try:
            with self._http.stream("GET", video_url,
                                   timeout=httpx.Timeout(120, connect=30)) as resp:
                if resp.status_code != 200:
                    raise HeyGenError(f"下载失败 (HTTP {resp.status_code})",
                                      status=502, code="download_failed")
                with open(out_path, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1 << 16):
                        f.write(chunk)
        except httpx.TransportError as e:
            if not _retried:
                print(f"[HeyGen-REST] ⚠️ 下载网络异常({e})，重试一次")
                return self.download_video(video_url, out_path, _retried=True)
            raise HeyGenError(f"下载失败(已重试): {e}",
                              status=502, code="network_error")

        print(f"[HeyGen-REST] ⬇️ 下载完成: {out_path} "
              f"({os.path.getsize(out_path)/1024/1024:.1f}MB)")
        return out_path

    def close(self):
        self._http.close()
