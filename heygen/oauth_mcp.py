# -*- coding: utf-8 -*-
"""
HeyGen MCP OAuth 客户端
========================

HeyGen MCP (https://mcp.heygen.com/mcp/v1/) 用 OAuth 2.1 + PKCE 鉴权，走的是
用户网页版账号的包月积分，而不是独立计费的 API 钱包。

固定参数取自项目早期原型验证（test/heygen_oauth_claude.py,
test/test_heygen_mcp_phase1.py）—— HeyGen 的 MCP 默认客户端注册了固定的
redirect_uri 白名单，其中 http://127.0.0.1:6274/oauth/callback 已验证可用
（6274 是 MCP Inspector 的默认回调端口，HeyGen 直接复用了这个白名单项）。
这些是 HeyGen 公开的 OAuth 客户端信息，不是账号密钥。

一次性授权（需要真人在浏览器里点击 Authorize，本模块不代为登录）：
    python -m heygen.oauth_mcp

之后 access_token 过期由 provider_mcp.py 通过 refresh_token 自动续期；
仅当 refresh_token 也失效时才需要重新运行本脚本。
"""

import os
import json
import time
import base64
import hashlib
import secrets
import threading
import urllib.parse
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler

import httpx

from .provider_base import HeyGenError

AUTH_ENDPOINT = "https://api2.heygen.com/v1/oauth/authorize"
TOKEN_ENDPOINT = "https://api2.heygen.com/v1/oauth/token"
CLIENT_ID = "an1xhCM552m7m1AuY7hLlwzM"
REDIRECT_URI = "http://127.0.0.1:6274/oauth/callback"
CALLBACK_PORT = 6274
CALLBACK_PATH = "/oauth/callback"
SCOPE = "openid profile email"

_EXPIRY_LEEWAY = 60  # 秒，提前视为过期，避免临界请求刚好撞上真实过期


class OAuthError(RuntimeError):
    pass


# ================= 🔑 PKCE =================

def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


# ================= 💾 Token 持久化 =================

class TokenStore:
    """原子写的本地 token 缓存，格式与项目里其它 *.json 状态文件一致。"""

    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict | None:
        if not os.path.isfile(self.path):
            return None
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def save(self, token: dict):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(token, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


def is_expired(token: dict, *, leeway: int = _EXPIRY_LEEWAY) -> bool:
    obtained_at = token.get("obtained_at", 0)
    expires_in = token.get("expires_in", 0)
    return time.time() >= (obtained_at + expires_in - leeway)


# ================= 🌐 本地回调服务器 =================

class _CallbackHandler(BaseHTTPRequestHandler):
    result = {"code": None, "state": None, "error": None, "done": False}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path != CALLBACK_PATH:
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(200 if "code" in query else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        if "code" in query:
            _CallbackHandler.result["code"] = query["code"][0]
            _CallbackHandler.result["state"] = query.get("state", [None])[0]
            self.wfile.write(
                "<h1>HeyGen 授权成功</h1><p>可以关闭此页面，返回终端。</p>"
                .encode("utf-8"))
        else:
            err = query.get("error_description", query.get("error", ["未知错误"]))
            _CallbackHandler.result["error"] = err[0]
            self.wfile.write(f"<h1>授权失败</h1><p>{err[0]}</p>".encode("utf-8"))
        _CallbackHandler.result["done"] = True

    def log_message(self, *args):
        pass


def _wait_for_callback(timeout: int = 300) -> dict:
    _CallbackHandler.result = {"code": None, "state": None, "error": None, "done": False}
    try:
        server = HTTPServer(("127.0.0.1", CALLBACK_PORT), _CallbackHandler)
    except OSError as e:
        raise OAuthError(
            f"本地回调端口 {CALLBACK_PORT} 被占用: {e}。"
            f"HeyGen 的 redirect_uri 白名单固定为此端口，请先释放它再重试。")

    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    try:
        server.server_close()
    except OSError:
        pass
    return dict(_CallbackHandler.result)


# ================= 🔁 Token 交换 / 刷新 =================

def _exchange_code(code: str, verifier: str) -> dict:
    with httpx.Client(timeout=httpx.Timeout(60, connect=30)) as client:
        resp = client.post(
            TOKEN_ENDPOINT,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "code_verifier": verifier,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code != 200:
        raise OAuthError(f"授权码换取 token 失败 (HTTP {resp.status_code}): {resp.text[:300]}")
    token = resp.json()
    token["obtained_at"] = time.time()
    return token


def refresh_token(refresh_tok: str) -> dict:
    """
    Raises:
        OAuthError: 刷新失败（refresh_token 本身也过期/被撤销），需要重新交互授权
    """
    with httpx.Client(timeout=httpx.Timeout(60, connect=30)) as client:
        resp = client.post(
            TOKEN_ENDPOINT,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
                "client_id": CLIENT_ID,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code != 200:
        raise OAuthError(f"刷新 token 失败 (HTTP {resp.status_code}): {resp.text[:300]}")
    token = resp.json()
    token["obtained_at"] = time.time()
    token.setdefault("refresh_token", refresh_tok)  # 部分实现不回传新的 refresh_token
    return token


def interactive_authorize(*, open_browser: bool = True, timeout: int = 300) -> dict:
    """
    一次性交互授权：本地起回调服务器，打印/尝试打开授权 URL，等待用户在浏览器里
    完成 HeyGen 登录并点击 Authorize，然后用 code 换 token。

    这一步必须由真人在浏览器里完成登录与点击 Authorize —— 自动化工具不应代为
    输入账号密码或代点授权按钮，除非用户在当前会话里明确许可。

    Raises:
        OAuthError: 端口占用、超时、用户拒绝授权、code 换 token 失败
    """
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(32)
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": SCOPE,
    }
    auth_url = f"{AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"

    print("=" * 62)
    print("  HeyGen MCP 授权")
    print("=" * 62)
    print(f"请在浏览器中打开以下 URL，登录 HeyGen 账号并点击 Authorize：\n")
    print(auth_url)
    print(f"\n等待回调 (最长 {timeout}s，本地监听 127.0.0.1:{CALLBACK_PORT})...")

    if open_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:
            pass  # 打不开就靠用户手动复制 URL，不算致命错误

    result = _wait_for_callback(timeout=timeout)

    if result.get("error"):
        raise OAuthError(f"授权被拒绝或出错: {result['error']}")
    if not result.get("code"):
        raise OAuthError(f"等待授权回调超时 (>{timeout}s)")
    if result.get("state") != state:
        raise OAuthError("state 不匹配，可能存在跨站请求伪造风险，已中止")

    print("已收到授权码，正在换取 access_token ...")
    token = _exchange_code(result["code"], verifier)
    print(f"授权成功：token_type={token.get('token_type')}, "
          f"expires_in={token.get('expires_in')}s, "
          f"has_refresh_token={'refresh_token' in token}")
    return token


# ================= 🚪 统一入口 =================

class OAuthClient:
    """
    provider_mcp.py 使用的门面：调用方只需要 access_token()，
    过期自动刷新，刷新失败且不允许交互时抛出可分类的 HeyGenError。
    """

    def __init__(self, token_path: str):
        self.store = TokenStore(token_path)
        self._token = self.store.load()
        self._lock = threading.Lock()

    def access_token(self, *, allow_interactive: bool = False) -> str:
        with self._lock:
            if self._token and not is_expired(self._token):
                return self._token["access_token"]

            if self._token and self._token.get("refresh_token"):
                try:
                    self._token = refresh_token(self._token["refresh_token"])
                    self.store.save(self._token)
                    print("[HeyGen-OAuth] 🔁 access_token 已自动刷新")
                    return self._token["access_token"]
                except OAuthError as e:
                    print(f"[HeyGen-OAuth] ⚠️ 刷新失败，需要重新交互授权: {e}")

            if allow_interactive:
                self._token = interactive_authorize()
                self.store.save(self._token)
                return self._token["access_token"]

            raise HeyGenError(
                "HeyGen MCP 未授权或 token 已失效。请运行一次 "
                "`python -m heygen.oauth_mcp` 完成浏览器授权",
                status=401, code="token_expired",
            )

    def invalidate(self):
        """在收到 401 后调用，强制下次 access_token() 走刷新/交互路径。"""
        with self._lock:
            if self._token:
                self._token["expires_in"] = 0


# ================= 🖥️ 命令行入口：一次性授权 =================

if __name__ == "__main__":
    import sys
    import argparse

    parser = argparse.ArgumentParser(description="HeyGen MCP 一次性 OAuth 授权")
    parser.add_argument("--token-path", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "test", "heygen_token.json"))
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器，只打印 URL")
    args = parser.parse_args()

    try:
        token = interactive_authorize(open_browser=not args.no_browser)
    except OAuthError as e:
        print(f"\n[FAIL] {e}")
        sys.exit(1)

    TokenStore(args.token_path).save(token)
    print(f"\nToken 已保存: {args.token_path}")
    print("现在可以把 config_local.py 里 HEYGEN_CONFIG['provider'] 改为 \"mcp\"（或 \"auto\"）了。")
