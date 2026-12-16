# -*- coding: utf-8 -*-
"""
McpProvider — 通过 HeyGen MCP（OAuth，走网页版包月积分）驱动云端数字人
==========================================================================

直接用 JSON-RPC over HTTP 说 MCP Streamable-HTTP 协议（不依赖 `mcp` SDK），
协议细节取自项目早期原型验证（test/test_heygen_mcp_phase1.py 曾用同样的
initialize → notifications/initialized → tools/call 序列成功拿到过工具列表）。

调用的 MCP 工具名与参数（均为 camelCase，与 HeyGen 官方 schema 一致）：
    get_current_user()
    create_asset_upload(filename, contentType, sizeBytes) -> asset_id + 预签名 URL
    complete_asset_upload(assetId)
    create_photo_avatar(name, file={type:"asset_id", asset_id})
    get_avatar_look(lookId)
    list_avatar_looks(ownership, avatarType, groupId, limit, token)
    create_video_from_avatar(avatarId, audioAssetId, outputFormat, engine, ...)
    get_video(videoId)

⚠️ 实测结论 (2026-08-19, 见方案文档附录B)：免费版调用 create_photo_avatar 直接
   403 forbidden("Avatar creation requires a paid plan")，与 API 钱包余额无关。
   本 Provider 假定运行在包月订阅账号（Creator/Pro/Business）下。

⚠️ 实测结论 (2026-08-19)：HeyGen 的 MCP 端点用 Streamable-HTTP 传输，响应
   content-type 是 text/event-stream（SSE 包了一层：`event: message\r\n
   data: {...json...}\r\n\r\n`），不是纯 JSON；直接 resp.json() 会抛
   JSONDecodeError。同时这个部署没有下发 mcp-session-id 响应头（大概率是无
   状态实现），因此不能用"是否拿到过 session_id"来判断是否已完成握手，改用
   独立的 self._initialized 标记。
"""

import json
import os
import time
import threading

import httpx

from .provider_base import HeyGenProvider, HeyGenError
from .oauth_mcp import OAuthClient
from . import media_adapter as media

_ACCEPT = "application/json, text/event-stream"


class McpProvider(HeyGenProvider):
    name = "mcp"

    def __init__(self, config: dict | None = None):
        cfg = config or {}
        self.cfg = cfg
        self.endpoint = cfg.get("mcp_endpoint", "https://mcp.heygen.com/mcp/v1/")
        self.plan_tier = cfg.get("plan_tier", "creator")

        token_path = cfg.get("oauth_token_path", "test/heygen_token.json")
        self.oauth = OAuthClient(token_path)

        self._http = httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self._session_id: str | None = None
        self._initialized = False  # 独立于 session_id：这个部署不下发 session_id
        self._rpc_id = 0
        self._lock = threading.Lock()

        print(f"[HeyGen-MCP] 🔌 McpProvider 就绪 | endpoint={self.endpoint}")

    # ================= 🔧 JSON-RPC 底层 =================

    def _next_id(self) -> int:
        with self._lock:
            self._rpc_id += 1
            return self._rpc_id

    def _request(self, method: str, url: str, *, retries: int = 1, **kwargs) -> httpx.Response:
        """
        统一的 HTTP 请求包装：捕获瞬时网络异常（连接被重置、SSL EOF 等），
        重试一次后仍失败才转成 HeyGenError(502)。不这样包一层的话，裸露的
        httpx 异常会一路冒到 Flask，变成一个不带 JSON 的 500 HTML 错误页。

        实测(2026-08-19)：真实调用中遇到过一次
        `httpx.ConnectError: [SSL: UNEXPECTED_EOF_WHILE_READING]`，
        紧接着的下一次请求就恢复正常——确认是瞬时网络抖动，不是逻辑错误。
        """
        last_exc = None
        for attempt in range(retries + 1):
            try:
                return self._http.request(method, url, **kwargs)
            except httpx.TransportError as e:
                last_exc = e
                if attempt < retries:
                    print(f"[HeyGen-MCP] ⚠️ 网络瞬时异常({e})，0.5s 后重试")
                    time.sleep(0.5)
        raise HeyGenError(f"网络请求失败(已重试{retries}次): {last_exc}",
                          status=502, code="network_error")

    def _headers(self, access_token: str) -> dict:
        h = {"Authorization": f"Bearer {access_token}",
             "Content-Type": "application/json", "Accept": _ACCEPT}
        if self._session_id:
            h["mcp-session-id"] = self._session_id
        return h

    def _initialize(self, access_token: str):
        resp = self._request("POST", self.endpoint, json={
            "jsonrpc": "2.0", "id": self._next_id(), "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "p2v-cosyvoice-heygen-dh", "version": "1.0"},
            },
        }, headers=self._headers(access_token))

        if resp.status_code != 200:
            raise HeyGenError(f"MCP 初始化失败 (HTTP {resp.status_code}): {resp.text[:300]}",
                              status=502, code="mcp_init_failed")

        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid

        self._request("POST", self.endpoint,
                      json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                      headers=self._headers(access_token))

        rpc = _decode_rpc_response(resp)
        info = rpc.get("result", {}).get("serverInfo", {})
        self._initialized = True
        print(f"[HeyGen-MCP] ✅ 会话已建立: {info.get('name')} v{info.get('version')} "
              f"session={self._session_id or '(无状态/未下发)'}")

    def _call(self, tool: str, arguments: dict, *, _retried: bool = False) -> dict | list | str:
        """
        调用一个 MCP 工具，返回解析后的结果（JSON 优先，退化为原始文本）。

        Raises:
            HeyGenError: 网络/协议错误(502)，或工具返回的业务错误（状态码透传自
                         HeyGen，如 403 forbidden、402 余额不足等）
        """
        access_token = self.oauth.access_token(allow_interactive=False)
        if not self._initialized:
            self._initialize(access_token)

        resp = self._request("POST", self.endpoint, json={
            "jsonrpc": "2.0", "id": self._next_id(), "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }, headers=self._headers(access_token))

        if resp.status_code == 401 and not _retried:
            print("[HeyGen-MCP] ⚠️ 收到 401，尝试刷新 token 后重试一次")
            self.oauth.invalidate()
            self._session_id, self._initialized = None, False
            return self._call(tool, arguments, _retried=True)

        if resp.status_code in (400, 404, 409) and not _retried:
            print(f"[HeyGen-MCP] ⚠️ HTTP {resp.status_code}（会话可能已失效），重建会话后重试一次")
            self._session_id, self._initialized = None, False
            return self._call(tool, arguments, _retried=True)

        if resp.status_code != 200:
            raise HeyGenError(f"MCP 调用 {tool} 失败 (HTTP {resp.status_code}): {resp.text[:300]}",
                              status=502, code="mcp_call_failed")

        rpc = _decode_rpc_response(resp)
        if "error" in rpc:
            err = rpc["error"]
            raise HeyGenError(f"MCP 协议错误: {err.get('message', err)}",
                              status=502, code="mcp_protocol_error", detail=err)

        result = rpc.get("result", {})
        parsed = _parse_content(result.get("content", []))

        if result.get("isError"):
            raise _to_heygen_error(tool, parsed)

        return parsed

    # ================= 📊 状态 =================

    def health(self) -> dict:
        try:
            user = self._call("get_current_user", {})
            plan = (user or {}).get("subscription", {}).get("plan", self.plan_tier)
            return {"status": "ok", "provider": "mcp", "cloud_reachable": True,
                   "plan_tier": plan, "email": user.get("email")}
        except HeyGenError as e:
            return {"status": "degraded", "provider": "mcp",
                   "cloud_reachable": False, "plan_tier": self.plan_tier,
                   "error": e.to_dict()}

    def get_balance(self) -> dict:
        user = self._call("get_current_user", {})
        sub = (user or {}).get("subscription") or {}
        credits = (sub.get("credits") or {}).get("premium_credits") or {}
        remaining = credits.get("remaining")
        if remaining is not None:
            return {"unit": "credits", "remaining": remaining,
                   "plan_tier": sub.get("plan", self.plan_tier)}
        wallet = (user or {}).get("wallet")
        if isinstance(wallet, dict):
            return {"unit": "usd", "remaining": wallet.get("balance"),
                   "plan_tier": sub.get("plan", self.plan_tier)}
        return {"unit": "credits", "remaining": None,
               "plan_tier": sub.get("plan", self.plan_tier)}

    # ================= 🧍 形象 =================

    def ensure_avatar(self, photo_path: str, name: str) -> dict:
        if not os.path.isfile(photo_path):
            raise HeyGenError(f"照片文件不存在: {photo_path}",
                              status=400, code="photo_not_found")

        asset_id = self.upload_asset(photo_path, _content_type(photo_path))
        print(f"[HeyGen-MCP] 🆕 建档中: {name} (asset={asset_id})")

        created = self._call("create_photo_avatar", {
            "name": name, "file": {"type": "asset_id", "asset_id": asset_id},
        })
        avatar_id = (created or {}).get("id") or (created or {}).get("group_id")
        if not avatar_id:
            raise HeyGenError(f"建档响应缺少 avatar id: {created}",
                              status=502, code="mcp_bad_response")

        look = self._poll_avatar_ready(avatar_id, timeout=300)
        return {
            "avatar_id": look.get("id", avatar_id),
            "supported_api_engines": look.get("supported_api_engines", []),
            "matting_supported": look.get("matting_supported", True),
            "source": "created",
        }

    def _poll_avatar_ready(self, avatar_id: str, *, timeout: int,
                           interval: int = 5) -> dict:
        deadline = time.time() + timeout
        while True:
            look = self.get_avatar_look(avatar_id)
            status = (look.get("status") or "").lower()
            if status in ("completed", "ready"):
                print(f"[HeyGen-MCP] ✅ 建档完成: {avatar_id} "
                      f"engines={look.get('supported_api_engines')}")
                return look
            if status in ("failed", "error"):
                raise HeyGenError(f"建档失败: {look.get('error') or status}",
                                  status=502, code="avatar_training_failed")
            if time.time() > deadline:
                raise HeyGenError(f"建档轮询超时 (>{timeout}s): {avatar_id}",
                                  status=504, code="avatar_training_timeout")
            time.sleep(interval)

    def get_avatar_look(self, avatar_id: str) -> dict:
        return self._call("get_avatar_look", {"lookId": avatar_id}) or {}

    # ================= 🎙️ 声音克隆 =================

    def clone_voice(self, audio_path: str, name: str) -> str:
        if not os.path.isfile(audio_path):
            raise HeyGenError(f"音频文件不存在: {audio_path}",
                              status=400, code="audio_not_found")

        asset_id = self.upload_asset(audio_path, _content_type(audio_path))
        print(f"[HeyGen-MCP] 🎙️ 声音克隆中: {name} (asset={asset_id})")

        created = self._call("clone_voice", {
            "audio": {"type": "asset_id", "asset_id": asset_id},
            "voiceName": name,
        })
        voice_id = (created or {}).get("voice_id") or (created or {}).get("id")
        if not voice_id:
            raise HeyGenError(f"克隆响应缺少 voice id: {created}",
                              status=502, code="mcp_bad_response")

        voice_id = self._poll_voice_ready(voice_id, timeout=300)
        print(f"[HeyGen-MCP] ✅ 声音克隆完成: {voice_id}")
        return voice_id

    def _poll_voice_ready(self, voice_id: str, *, timeout: int,
                          interval: int = 5) -> str:
        deadline = time.time() + timeout
        while True:
            info = self._call("get_voice", {"voiceId": voice_id}) or {}
            status = (info.get("status") or info.get("clone_status") or "").lower()
            if status in ("complete", "completed", "ready"):
                return info.get("voice_id", voice_id)
            if status in ("failed", "error"):
                raise HeyGenError(f"声音克隆失败: {info.get('error') or status}",
                                  status=502, code="voice_cloning_failed")
            if time.time() > deadline:
                raise HeyGenError(f"声音克隆轮询超时 (>{timeout}s): {voice_id}",
                                  status=504, code="voice_cloning_timeout")
            time.sleep(interval)

    # ================= 📦 资产 =================

    def upload_asset(self, path: str, content_type: str) -> str:
        if not os.path.isfile(path):
            raise HeyGenError(f"待上传文件不存在: {path}",
                              status=400, code="asset_not_found")
        size = os.path.getsize(path)
        filename = os.path.basename(path)

        created = self._call("create_asset_upload", {
            "filename": filename, "contentType": content_type, "sizeBytes": size,
        })
        asset_id = created["asset_id"]
        upload_url = created["upload_url"]
        upload_headers = created.get("upload_headers", {"content-type": content_type})

        with open(path, "rb") as f:
            data = f.read()
        put_resp = self._request("PUT", upload_url, content=data, headers=upload_headers,
                                 timeout=httpx.Timeout(180, connect=30))
        if put_resp.status_code not in (200, 201):
            raise HeyGenError(f"资产上传到 S3 失败 (HTTP {put_resp.status_code})",
                              status=502, code="asset_upload_failed")

        self._call("complete_asset_upload", {"assetId": asset_id})
        print(f"[HeyGen-MCP] 📦 资产上传完成: {filename} ({size/1024:.0f}KB) → {asset_id}")
        return asset_id

    # ================= 🎬 生成 =================

    def create_video(self, avatar_id: str, audio_asset_id: str | None, **opts) -> str:
        payload = {"avatarId": avatar_id}

        # 二选一驱动方式：上传音频口型同步 vs 脚本+克隆声音（HeyGen 自己 TTS）
        script = opts.get("script")
        voice_id = opts.get("voice_id")
        if audio_asset_id:
            payload["audioAssetId"] = audio_asset_id
        elif script and voice_id:
            payload["script"] = script
            payload["voiceId"] = voice_id
        else:
            raise HeyGenError(
                "create_video 需要 audio_asset_id，或同时提供 script + voice_id",
                status=400, code="missing_audio_source",
            )

        output_format = opts.get("output_format")
        if output_format:
            payload["outputFormat"] = output_format
        engine = opts.get("engine")
        if engine:
            payload["engine"] = {"type": engine}
        resolution = opts.get("resolution")
        if resolution:
            payload["resolution"] = resolution
        aspect_ratio = opts.get("aspect_ratio")
        if aspect_ratio:
            payload["aspectRatio"] = aspect_ratio
        fit = opts.get("fit")
        if fit:
            payload["fit"] = fit
        motion_prompt = opts.get("motion_prompt")
        if motion_prompt:
            payload["motionPrompt"] = motion_prompt
        background = opts.get("background")
        if background:
            payload["background"] = background
        title = opts.get("title")
        if title:
            payload["title"] = title

        result = self._call("create_video_from_avatar", payload)
        video_id = (result or {}).get("video_id") or (result or {}).get("id")
        if not video_id:
            raise HeyGenError(f"生成响应缺少 video id: {result}",
                              status=502, code="mcp_bad_response")
        print(f"[HeyGen-MCP] 🎬 任务已提交: {video_id} "
              f"({output_format}, {engine}, {resolution})")
        return video_id

    def poll_video(self, video_id: str, timeout: int = 900,
                   poll_interval: int = 5) -> dict:
        deadline = time.time() + timeout
        while True:
            info = self._call("get_video", {"videoId": video_id}) or {}
            status = (info.get("status") or "").lower()

            if status == "completed":
                return {
                    "status": "completed",
                    "video_url": info.get("video_url"),
                    "duration": info.get("duration"),
                    "output_format": ("webm" if str(info.get("video_url", ""))
                                      .endswith(".webm") else "mp4"),
                    "watermarked": bool(info.get("watermarked", False)),
                }
            if status in ("failed", "error"):
                raise HeyGenError(f"HeyGen 生成失败: {info.get('error') or info}",
                                  status=502, code="cloud_error", detail=info)
            if time.time() > deadline:
                raise HeyGenError(f"轮询超时 (>{timeout}s): {video_id}",
                                  status=504, code="poll_timeout")
            time.sleep(poll_interval)

    def download_video(self, video_url: str, out_path: str, *, _retried: bool = False) -> str:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        try:
            with self._http.stream("GET", video_url,
                                   timeout=httpx.Timeout(120, connect=30)) as resp:
                if resp.status_code != 200:
                    raise HeyGenError(f"下载失败 (HTTP {resp.status_code}): {video_url}",
                                      status=502, code="download_failed")
                with open(out_path, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1 << 16):
                        f.write(chunk)
        except httpx.TransportError as e:
            if not _retried:
                print(f"[HeyGen-MCP] ⚠️ 下载遇到网络瞬时异常({e})，重试一次")
                return self.download_video(video_url, out_path, _retried=True)
            raise HeyGenError(f"下载失败(已重试): {e}", status=502, code="network_error")

        print(f"[HeyGen-MCP] ⬇️ 下载完成: {out_path} "
              f"({os.path.getsize(out_path)/1024/1024:.1f}MB)")
        return out_path

    def close(self):
        self._http.close()


# ================= 🧩 小工具 =================

_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
    ".webm": "video/webm", ".mp4": "video/mp4",
}


def _content_type(path: str) -> str:
    return _CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def _decode_sse_json(text: str) -> dict | None:
    """
    从 `event: message\\r\\ndata: {...}\\r\\n\\r\\n` 格式的 SSE 响应体里取出 JSON。

    一次响应可能包含多个 data 行（理论上），取最后一个能解析成功的——对
    HeyGen 当前这种"一次请求一次即时应答"的用法，实际上永远只有一行。
    """
    last = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            last = json.loads(payload)
        except (ValueError, TypeError):
            continue
    return last


def _decode_rpc_response(resp: httpx.Response) -> dict:
    """
    解析 MCP JSON-RPC 响应体。HeyGen 的 Streamable-HTTP 端点用
    text/event-stream 返回（SSE 包了一层），不是纯 JSON——直接 resp.json()
    会抛 JSONDecodeError，这里先按 content-type 分流，两条路径都失败再报错。
    """
    if "text/event-stream" in resp.headers.get("content-type", ""):
        data = _decode_sse_json(resp.text)
        if data is not None:
            return data
        raise HeyGenError(f"无法解析 SSE 响应: {resp.text[:300]}",
                          status=502, code="mcp_bad_response")
    try:
        return resp.json()
    except ValueError:
        data = _decode_sse_json(resp.text)  # 少数实现 content-type 报得不准
        if data is not None:
            return data
        raise HeyGenError(f"MCP 响应不是合法 JSON: {resp.text[:300]}",
                          status=502, code="mcp_bad_response")


def _parse_content(content: list) -> dict | list | str | None:
    """MCP 工具结果的 content 是 [{"type":"text","text":"..."}] 形式，text 通常是 JSON。"""
    texts = [c.get("text", "") for c in (content or []) if c.get("type") == "text"]
    if not texts:
        return None
    joined = "\n".join(texts)
    try:
        return json.loads(joined)
    except (ValueError, TypeError):
        return joined


def _to_heygen_error(tool: str, parsed) -> HeyGenError:
    """
    把 MCP 工具的业务错误（isError=true）转成 HeyGenError，尽量透传 HeyGen
    原始的 status_code / error_code，这样上层（CreditGuard/AvatarRegistry）
    能按语义分支处理，而不是一律当成 502。

    实测样例 (2026-08-19, create_photo_avatar on Free plan):
        {"error": true, "message": "Avatar creation requires a paid plan.",
         "status_code": 403, "error_code": "forbidden", "retryable": false}
    """
    if isinstance(parsed, dict):
        status = parsed.get("status_code") or 502
        code = parsed.get("error_code") or "cloud_error"
        message = parsed.get("message") or f"{tool} 调用失败"
        return HeyGenError(message, status=status, code=code, detail=parsed)
    return HeyGenError(f"{tool} 调用失败: {parsed}", status=502, code="cloud_error")
