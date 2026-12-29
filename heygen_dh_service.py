# -*- coding: utf-8 -*-
"""
HeyGen 云端数字人适配服务 — 端口 9892
======================================

对上游暴露与 EchoMimicV2(9890) / V3(9891) 字段级同构的 HTTP 契约
(/api/health, /api/preprocess, /api/generate, /api/poses, /api/unload)，
内部把请求转发到 HeyGen 云端（Mock / MCP / REST 三选一），
使 digital_human.py / ppt2video_engine.py 无需任何改动即可切换引擎。

支持 HeyGen 免费版账号测试：见 config_local.py 的 HEYGEN_CONFIG 与
《HeyGen数字人服务_9892_技术方案.md》 §十。

运行方式：
  python heygen_dh_service.py --port 9892
"""

import argparse
import os
import sys
import time
import uuid

# 强制将标准输出设为 utf-8，解决 Windows 下 GBK 控制台打印 emoji 报错
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr.encoding != "utf-8":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from flask import Flask, request, jsonify, send_from_directory

try:
    import cv2
except ImportError:
    cv2 = None
    print("[HeyGen-DH] ⚠️ 未安装 opencv-python，/api/preprocess 将跳过人脸检测"
          "（不影响生成主链路；9892 本就设计为无需 GPU 重依赖）")

from heygen import build_provider, HeyGenError
from heygen import media_adapter as media
from heygen import pose_map
from heygen.avatar_registry import AvatarRegistry
from heygen.voice_registry import VoiceRegistry
from heygen.credit_guard import CreditGuard
from heygen.task_manager import TaskManager
from heygen.pending_ledger import PendingLedger

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ================= ⚙️ 配置加载 =================

_DEFAULT_HEYGEN_CONFIG = {
    "plan_tier": "free",
    "provider": "mock",

    "mcp_endpoint": "https://mcp.heygen.com/mcp/v1/",
    "oauth_token_path": "test/heygen_token.json",
    "api_key": "",

    "mock_latency": 8,
    "mock_fail_rate": 0.0,
    "mock_force_401": False,
    "mock_force_quota_exhausted": False,

    "preset_avatar_id": "",
    "allow_avatar_creation": False,

    "preset_voice_id": "",
    "allow_voice_cloning": False,

    "default_engine": "avatar_iii",
    "resolution": "720p",
    "aspect_ratio": "9:16",
    "output_format": "webm",
    "fit": "contain",

    "matte_mode": "split",

    "max_concurrent": 3,
    "poll_interval": 5,
    "timeout": 900,
    "max_retries": 2,

    "max_video_seconds": 55,
    "free_video_limit": 3,
    "quota_ledger_path": "heygen_quota.json",
    "require_purpose": True,
    "watermark_policy": "keep",
    "watermark_crop_px": 0,

    "credit_warn_threshold": 50,
    "credit_hard_stop": 5,

    "fallback_engine": "v2",

    "avatar_registry_path": "heygen_avatars.json",
    "voice_registry_path": "heygen_voices.json",
    "pending_ledger_path": "heygen_pending.json",
    "work_dir": "heygen_work",
    "keep_raw_webm": False,
}


def _abspath(p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(BASE_DIR, p)


def load_config() -> tuple[dict, dict]:
    """
    读取 config_local.py 的 HEYGEN_SERVER / HEYGEN_CONFIG，缺失时回落默认值，
    行为与 digital_human.py 读取 ECHOMIMIC_SERVER 时一致。
    """
    try:
        from config_local import HEYGEN_SERVER
    except ImportError:
        HEYGEN_SERVER = {"host": "127.0.0.1", "port": 9892}
        print("[HeyGen-DH] ⚠️ 未找到 config_local.py 中的 HEYGEN_SERVER，使用默认值 127.0.0.1:9892")

    try:
        from config_local import HEYGEN_CONFIG as _user_cfg
        cfg = {**_DEFAULT_HEYGEN_CONFIG, **_user_cfg}
    except ImportError:
        cfg = dict(_DEFAULT_HEYGEN_CONFIG)
        print("[HeyGen-DH] ⚠️ 未找到 config_local.py 中的 HEYGEN_CONFIG，使用默认值（plan_tier=free, provider=mock）")

    # 允许通过环境变量覆盖（便于隔离端口做零费用 mock 压测，不修改 config_local.py）
    if os.environ.get("HEYGEN_PROVIDER_OVERRIDE"):
        cfg["provider"] = os.environ["HEYGEN_PROVIDER_OVERRIDE"].strip()
    if os.environ.get("HEYGEN_MAX_CONCURRENT_OVERRIDE"):
        cfg["max_concurrent"] = max(1, int(os.environ["HEYGEN_MAX_CONCURRENT_OVERRIDE"]))
    if os.environ.get("HEYGEN_MOCK_LATENCY_OVERRIDE"):
        cfg["mock_latency"] = float(os.environ["HEYGEN_MOCK_LATENCY_OVERRIDE"])
    if os.environ.get("HEYGEN_WORK_DIR_OVERRIDE"):
        wd = os.environ["HEYGEN_WORK_DIR_OVERRIDE"].strip()
        cfg["work_dir"] = wd
        cfg["avatar_registry_path"] = os.path.join(wd, "mock_avatars.json")
        cfg["voice_registry_path"] = os.path.join(wd, "mock_voices.json")
        cfg["pending_ledger_path"] = os.path.join(wd, "mock_pending.json")
        cfg["quota_ledger_path"] = os.path.join(wd, "mock_quota.json")
    if os.environ.get("HEYGEN_PLAN_TIER_OVERRIDE"):
        cfg["plan_tier"] = os.environ["HEYGEN_PLAN_TIER_OVERRIDE"].strip()

    # 相对路径统一锚定到项目根目录，服务从任意 cwd 启动都不会跑偏
    cfg["work_dir"] = _abspath(cfg["work_dir"])
    cfg["avatar_registry_path"] = _abspath(cfg["avatar_registry_path"])
    cfg["voice_registry_path"] = _abspath(cfg.get("voice_registry_path", "heygen_voices.json"))
    cfg["pending_ledger_path"] = _abspath(cfg.get("pending_ledger_path", "heygen_pending.json"))
    cfg["quota_ledger_path"] = _abspath(cfg["quota_ledger_path"])
    cfg["oauth_token_path"] = _abspath(cfg["oauth_token_path"])
    return HEYGEN_SERVER, cfg


HEYGEN_SERVER, CFG = load_config()
WORK_DIR = CFG["work_dir"]
UPLOAD_DIR = os.path.join(WORK_DIR, "uploads")
GENERATED_DIR = os.path.join(WORK_DIR, "generated")
for _d in (UPLOAD_DIR, GENERATED_DIR):
    os.makedirs(_d, exist_ok=True)

# ================= 🔌 组件装配 =================

provider = build_provider(CFG)
avatar_registry = AvatarRegistry(
    CFG["avatar_registry_path"],
    preset_avatar_id=CFG.get("preset_avatar_id", ""),
    allow_creation=bool(CFG.get("allow_avatar_creation", False)),
)
voice_registry = VoiceRegistry(
    CFG["voice_registry_path"],
    preset_voice_id=CFG.get("preset_voice_id", ""),
    allow_creation=bool(CFG.get("allow_voice_cloning", False)),
)
credit_guard = CreditGuard(CFG, provider=provider)
task_manager = TaskManager(max_concurrent=CFG.get("max_concurrent", 1))
pending_ledger = PendingLedger(CFG["pending_ledger_path"])

import threading
_MATTING_LOCK = threading.Lock()
_start_time = time.time()

_CONTENT_TYPES = {
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
}


def _content_type(path: str) -> str:
    return _CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def _check_free_tier_safety():
    """
    R13 防护：免费账号的 API 钱包为 $0，若 provider=mcp/rest 又允许建档，
    首次 /api/preprocess 会因真实扣费请求失败（或更糟，命中隐藏的小额度）。
    Mock 模式建档零成本，不受此限制。
    """
    if CFG["plan_tier"] != "free" or CFG["provider"] == "mock":
        return
    if CFG.get("allow_avatar_creation") and not CFG.get("preset_avatar_id"):
        print("[HeyGen-DH] 🛑 危险配置: plan_tier=free 且 provider="
              f"{CFG['provider']} 时不应开启 allow_avatar_creation。"
              "实测(2026-08-19): HeyGen 免费版调用 create_photo_avatar 直接返回 "
              "403 forbidden('Avatar creation requires a paid plan')，与 API "
              "钱包余额无关，MCP/REST 皆然。请在 Web UI 免费建档后填写 "
              "preset_avatar_id，并将 allow_avatar_creation 改回 False。")
    if CFG.get("allow_voice_cloning") and not CFG.get("preset_voice_id"):
        print("[HeyGen-DH] 🛑 危险配置: plan_tier=free 且 provider="
              f"{CFG['provider']} 时不应开启 allow_voice_cloning。"
              "声音克隆大概率与照片建档同规律，会被免费版套餐网关拒绝。"
              "请在 Web UI 克隆声音后填写 preset_voice_id，并将 "
              "allow_voice_cloning 改回 False。")


def _print_startup_banner():
    if CFG["plan_tier"] != "free":
        return
    snap = credit_guard.status().get("free_quota", {})
    print("+" + "=" * 62 + "+")
    print("|  FREE TIER - 测试模式" + " " * 39 + "|")
    print("|  * 成片带 HeyGen 水印，禁止用于交付" + " " * 25 + "|")
    line = f"|  * 剩余配额 {snap.get('limit', 0) - snap.get('used', 0)}/{snap.get('limit', 0)} 条，单条上限 {snap.get('max_seconds', 0):.0f} 秒"
    print(line + " " * max(0, 63 - len(line)) + "|")
    preset = CFG.get("preset_avatar_id") or "(未配置)"
    line2 = f"|  * 建档 {'已禁用' if not CFG.get('allow_avatar_creation') else '已启用'}, preset_avatar_id = {preset}"
    print(line2 + " " * max(0, 63 - len(line2)) + "|")
    print("+" + "=" * 62 + "+")


def _error_response(context: str, e: HeyGenError):
    """
    HeyGenError → JSON 响应，并在服务端日志留痕。

    此前错误只回给了 HTTP 客户端、9892 自己的日志里什么都不留——2026-09-03
    那次建档响应解析失败(502)因此完全无迹可循，还连带重复扣费 $2。
    """
    print(f"[HeyGen-DH] ❌ {context} 失败: HTTP {e.status} "
          f"code={e.code} msg={e}"
          + (f" detail={e.detail}" if e.detail else ""))
    return jsonify(e.to_dict()), e.status


# ================= 🌐 Flask 应用 =================

app = Flask(__name__)


# ─── 健康检查 ───

@app.route("/api/health", methods=["GET"])
def api_health():
    h = provider.health()
    balance = credit_guard.status()
    payload = {
        "status": h.get("status", "ok"),
        "service": "HeyGen Cloud Digital Human Service",
        "version": "1.0.0",
        "uptime": time.time() - _start_time,
        "model_loaded": True,
        "provider": CFG["provider"],
        "engine": CFG["default_engine"],
        "cloud_reachable": h.get("cloud_reachable", True),
        "active_tasks": task_manager.active_count(),
        "gpu_memory": {"total_mb": 0, "used_mb": 0, "free_mb": 0,
                      "note": "cloud service, no local GPU"},
        "pending_recoverable": pending_ledger.count(),  # 已扣费未取回的任务数
        **avatar_registry.stats(),
        **voice_registry.stats(),
        **balance,
    }
    return jsonify(payload)


# ─── 照片预处理 / 形象建档 ───

@app.route("/api/preprocess", methods=["POST"])
def api_preprocess():
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400
    photo = request.files["photo"]
    if photo.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(UPLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    save_path = os.path.join(task_dir, photo.filename)
    photo.save(save_path)
    print(f"[HeyGen-DH] 📷 照片已保存: {save_path}")

    face_detected = True  # cv2 缺失时默认放行，不阻塞流程
    if cv2 is not None:
        try:
            img = cv2.imread(save_path)
            if img is not None:
                cascade = cv2.CascadeClassifier(
                    cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                faces = cascade.detectMultiScale(gray, 1.1, 4)
                face_detected = len(faces) > 0
        except Exception as e:
            print(f"[HeyGen-DH] ⚠️ 人脸检测异常: {e}")

    t0 = time.time()
    try:
        info = avatar_registry.ensure(provider, save_path,
                                      name=os.path.splitext(photo.filename)[0])
    except HeyGenError as e:
        return _error_response("preprocess", e)

    return jsonify({
        "task_id": task_id,
        "processed_path": save_path,
        "thumbnail_path": save_path,
        "face_detected": face_detected,
        "original_filename": photo.filename,
        "avatar_id": info["avatar_id"],
        "avatar_cached": info.get("avatar_cached", False),
        "source": info.get("source"),  # cache | created | preset
        "supported_api_engines": info.get("supported_api_engines", []),
        "elapsed": round(time.time() - t0, 2),
    })


# ─── 数字人视频生成（同步） ───

def _generate_pipeline(task_id: str, update, *, photo_path: str, audio_path: str,
                       pose: str, engine_override: str | None,
                       resolution_override: str | None, text_prompt: str,
                       purpose: str, expressiveness: str | None = None) -> dict:
    """
    真正的生成流程，供同步 /api/generate 与异步 /api/generate_async 共用。
    update(stage) 用于刷新 TaskManager 里的任务状态。
    """
    out_dir = os.path.join(GENERATED_DIR, task_id)
    os.makedirs(out_dir, exist_ok=True)

    # ① 形象就绪（命中缓存/预置形象时零费用）
    update("uploading")
    # 名称必须与 /api/preprocess 的取法一致（照片文件名去扩展名），
    # 否则云端同名查重失效，同一照片会以不同名字重复建档（发生过，$2 学费）
    avatar_info = avatar_registry.ensure(
        provider, photo_path,
        name=os.path.splitext(os.path.basename(photo_path))[0])
    engine_requested = engine_override or CFG["default_engine"]
    engine_used, engine_warning = avatar_registry.resolve_engine(
        engine_requested, avatar_info.get("supported_api_engines", []))

    # ② 成本护栏（时长超限 / 配额耗尽会在此处直接拒绝，不发起云端请求）
    duration = media.probe_duration(audio_path)
    if duration <= 0:
        raise HeyGenError(f"无法解析音频时长: {audio_path}", status=400, code="bad_audio")
    estimate = credit_guard.check(duration, engine_used, purpose=purpose)

    # ③ 上传音频资产
    audio_asset_id = provider.upload_asset(audio_path, _content_type(audio_path))

    # ④ 提交云端生成任务（默认 webm 极速拆轨；若云端 webm 异常则自动兜底 mp4 + 本地 RVM）
    update("submitted")
    matte_mode = CFG["matte_mode"]
    motion = pose_map.motion_prompt(pose, engine_used, text_prompt)

    def _submit_and_finalize(use_matte_mode: str) -> dict:
        if use_matte_mode in ("chromakey", "rvm"):
            fmt, bg = "mp4", {"type": "color", "value": "#00FF00"}
        else:  # split | passthrough 都需要 webm 带 alpha
            fmt, bg = "webm", None

        vid = provider.create_video(
            avatar_info["avatar_id"], audio_asset_id,
            output_format=fmt, engine=engine_used,
            resolution=resolution_override or pose_map.default_resolution(engine_used, CFG["resolution"]),
            aspect_ratio=CFG["aspect_ratio"], fit=CFG["fit"],
            motion_prompt=motion, background=bg,
            expressiveness=expressiveness,
            title=f"p2v_{task_id}",
        )
        # ⚠️ 一拿到 video_id 立刻落盘登记：从这一刻起云端已开始扣费。
        # 若后续轮询/下载中断，凭这条记录仍能把已付费的产物取回（/api/recover）。
        pending_ledger.add(vid, task_id=task_id, out_dir=out_dir,
                           purpose=purpose, engine=engine_used,
                           output_format=fmt, matte_mode=use_matte_mode,
                           pose=pose, audio_path=audio_path)

        return _finalize_generation(
            task_id, update, out_dir, vid, output_format=fmt,
            estimate=estimate, purpose=purpose, pose=pose, engine_used=engine_used,
            engine_warning=engine_warning, credit_duration_seconds=duration,
            matte_mode_override=use_matte_mode,
        )

    try:
        return _submit_and_finalize(matte_mode)
    except HeyGenError as e:
        if matte_mode == "split" and e.status >= 500:
            from heygen.rvm_matte import is_rvm_available
            if is_rvm_available():
                print(f"[HeyGen-DH] ⚠️ 云端 webm 生成失败 ({e})，自动降级为 mp4 + 本地 RVM 重试...")
                return _submit_and_finalize("rvm")
        raise


def _generate_pipeline_from_script(task_id: str, update, *, photo_path: str,
                                   audio_sample_path: str | None, voice_id: str | None,
                                   script: str, pose: str, engine_override: str | None,
                                   resolution_override: str | None, text_prompt: str,
                                   purpose: str) -> dict:
    """
    脚本驱动的生成流程：不上传预渲染音频，直接把讲稿文本 + 克隆声音交给 HeyGen
    自己的 TTS + 口型同步一次性完成。与 _generate_pipeline（音频驱动）共享
    _finalize_generation 尾段（轮询/下载/拆分/记账/组装响应）。
    """
    out_dir = os.path.join(GENERATED_DIR, task_id)
    os.makedirs(out_dir, exist_ok=True)

    # ① 形象就绪
    update("uploading")
    # 名称必须与 /api/preprocess 的取法一致（照片文件名去扩展名），
    # 否则云端同名查重失效，同一照片会以不同名字重复建档（发生过，$2 学费）
    avatar_info = avatar_registry.ensure(
        provider, photo_path,
        name=os.path.splitext(os.path.basename(photo_path))[0])
    engine_requested = engine_override or CFG["default_engine"]
    engine_used, engine_warning = avatar_registry.resolve_engine(
        engine_requested, avatar_info.get("supported_api_engines", []))

    # ② 声音就绪：显式传 voice_id 则直接用，否则要求提供样本音频现场克隆
    if not voice_id:
        if not audio_sample_path:
            raise HeyGenError("script 模式需要 voice_id 或声音样本 audio 二选一",
                              status=400, code="missing_voice_source")
        voice_info = voice_registry.ensure(provider, audio_sample_path, name="p2v_voice")
        voice_id = voice_info["voice_id"]

    # ③ 成本护栏 —— 脚本模式没有真实时长，先用字数粗估兜底校验；
    #    真实记账在 _finalize_generation 里用云端返回的实际 duration
    estimated_seconds = media.estimate_speech_seconds(script)
    estimate = credit_guard.check(estimated_seconds, engine_used, purpose=purpose)

    # ④ 提交云端生成任务
    update("submitted")
    matte_mode = CFG["matte_mode"]
    if matte_mode in ("chromakey", "rvm"):
        output_format, background = "mp4", {"type": "color", "value": "#00FF00"}
    else:
        output_format, background = "webm", None

    # avatar_iii（"三代模型"）不支持 motionPrompt，与音频驱动模式同规则
    motion = pose_map.motion_prompt(pose, engine_used, text_prompt)
    video_id = provider.create_video(
        avatar_info["avatar_id"], None,
        script=script, voice_id=voice_id,
        output_format=output_format, engine=engine_used,
        resolution=resolution_override or pose_map.default_resolution(engine_used, CFG["resolution"]),
        aspect_ratio=CFG["aspect_ratio"], fit=CFG["fit"],
        motion_prompt=motion, background=background,
        title=f"p2v_{task_id}",
    )
    # 同音频驱动模式：拿到 video_id 即刻登记，防止中断后已扣费的产物找不回
    pending_ledger.add(video_id, task_id=task_id, out_dir=out_dir,
                       purpose=purpose, engine=engine_used,
                       output_format=output_format, matte_mode=matte_mode,
                       pose=pose, script_mode=True, voice_id=voice_id)

    result = _finalize_generation(
        task_id, update, out_dir, video_id, output_format=output_format,
        estimate=estimate, purpose=purpose, pose=pose, engine_used=engine_used,
        engine_warning=engine_warning, credit_duration_seconds=None,  # 用真实时长记账
    )
    result["voice_id"] = voice_id
    result["script_mode"] = True
    return result


def _finalize_generation(task_id: str, update, out_dir: str, video_id: str, *,
                         output_format: str, estimate: dict, purpose: str,
                         pose: str, engine_used: str, engine_warning: str | None,
                         credit_duration_seconds: float | None,
                         matte_mode_override: str | None = None) -> dict:
    """
    生成任务提交之后的公共尾段：轮询 → 下载 → 拆分 alpha/绿幕 → 水印处理 →
    记账 → 组装响应。音频驱动与脚本驱动两条流程共用。

    credit_duration_seconds: 音频驱动模式已知精确时长时传入；脚本驱动模式传
    None，改用云端轮询返回的真实 duration 记账（字数估算只用于事前粗筛）。
    """
    update("polling_cloud", heygen_video_id=video_id)
    result = provider.poll_video(video_id, timeout=CFG["timeout"],
                                 poll_interval=CFG["poll_interval"])

    update("downloading")
    ext = ".webm" if result.get("output_format", output_format) == "webm" else ".mp4"
    raw_path = os.path.join(out_dir, f"raw{ext}")
    provider.download_video(result["video_url"], raw_path)

    update("transcoding")
    watermarked = bool(result.get("watermarked", estimate.get("watermarked", False)))
    watermark_policy = CFG["watermark_policy"]
    if watermarked and watermark_policy == "reject":
        raise HeyGenError("免费版水印视频被拒绝（watermark_policy=reject），"
                          "请升级套餐或改用 watermark_policy=keep 仅做测试",
                          status=402, code="watermark_rejected")

    matte_mode = matte_mode_override or CFG["matte_mode"]
    crop_bottom = int(CFG.get("watermark_crop_px", 0)) if watermark_policy == "crop" else 0
    with _MATTING_LOCK:
        pair = media.to_matted_pair(raw_path, out_dir, mode=matte_mode,
                                    crop_bottom=crop_bottom)

    if not CFG.get("keep_raw_webm", False) and os.path.isfile(raw_path):
        try:
            os.remove(raw_path)
        except OSError:
            pass

    video_path, matte_path = pair["avatar_video"], pair["alpha_matte"]
    if watermarked and watermark_policy == "keep":
        video_path = _mark_watermarked(video_path)

    # 记账（免费版写入配额账本；付费版函数体是 no-op）
    final_duration = (credit_duration_seconds if credit_duration_seconds is not None
                      else (result.get("duration") or pair["duration_seconds"]))
    credit_guard.record(video_id=video_id, duration_seconds=final_duration,
                        engine=engine_used, purpose=purpose)

    matte_check = pair.get("matte_check", {})
    if not matte_check.get("ok", True):
        print(f"[HeyGen-DH] ⚠️ 蒙版自检未通过: {matte_check.get('reason')}（见方案 R1/R12）")

    # 产物已完整落地，销账——留在台账里的都是"已扣费但没取回"的孤儿任务
    pending_ledger.resolve(video_id)

    return {
        "task_id": task_id,
        "avatar_video": video_path,
        "alpha_matte": matte_path,
        "avatar_video_url": f"/files/{task_id}/{os.path.basename(video_path)}",
        "alpha_matte_url": (f"/files/{task_id}/{os.path.basename(matte_path)}"
                            if matte_path else None),
        "duration_seconds": pair["duration_seconds"],
        "pose": pose,
        "engine_used": engine_used,
        "engine_warning": engine_warning,
        "heygen_video_id": video_id,
        "credits_estimated": estimate.get("credits_estimated"),
        "watermarked": watermarked,
        "matte_mode": pair["mode"],
        "matte_check": matte_check,
    }


def _mark_watermarked(path: str) -> str:
    base, ext = os.path.splitext(path)
    new_path = f"{base}_WATERMARKED{ext}"
    os.replace(path, new_path)
    return new_path


@app.route("/api/generate", methods=["POST"])
def api_generate():
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400
    if "audio" not in request.files:
        return jsonify({"error": "缺少 audio 文件字段"}), 400

    pose = pose_map.normalize(request.form.get("pose"))
    engine_override = request.form.get("engine") or None
    resolution_override = request.form.get("resolution") or None
    text_prompt = request.form.get("text_prompt", "")
    purpose = request.form.get("purpose", "")
    # 动作表现力 high|medium|low（仅 Avatar IV 生效，其它引擎会被忽略）
    expressiveness = request.form.get("expressiveness", "").strip() or None
    if expressiveness not in ("high", "medium", "low", None):
        expressiveness = None

    if CFG["plan_tier"] == "free" and CFG.get("require_purpose", True) and not purpose.strip():
        return jsonify(HeyGenError(
            "免费版模式下 purpose 字段必填", status=400, code="missing_purpose",
        ).to_dict()), 400

    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(UPLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    photo = request.files["photo"]
    audio = request.files["audio"]
    photo_path = os.path.join(task_dir, photo.filename or "photo.png")
    audio_path = os.path.join(task_dir, audio.filename or "audio.wav")
    photo.save(photo_path)
    audio.save(audio_path)

    t0 = time.time()
    try:
        task_manager.submit(
            _generate_pipeline, photo_path=photo_path, audio_path=audio_path,
            pose=pose, engine_override=engine_override,
            resolution_override=resolution_override, text_prompt=text_prompt,
            purpose=purpose, expressiveness=expressiveness, task_id=task_id,
        )
        status = task_manager.wait(task_id, timeout=CFG["timeout"] + 60)
    except HeyGenError as e:
        return _error_response("generate", e)

    if status["status"] == "failed":
        err = status.get("error") or {"error": "unknown", "message": "生成失败"}
        print(f"[HeyGen-DH] ❌ generate 任务失败 (task={task_id}): {err}")
        return jsonify(err), status.get("error_status", 502)

    result = status["result"]
    result["elapsed"] = round(time.time() - t0, 2)
    print(f"[HeyGen-DH] ✅ 生成完成: {task_id} | {result['duration_seconds']:.1f}s "
          f"| {result['engine_used']} | 耗时 {result['elapsed']:.1f}s")
    return jsonify(result)


# ─── 数字人视频生成（异步，供未来批量并行改造使用） ───

@app.route("/api/generate_async", methods=["POST"])
def api_generate_async():
    if "photo" not in request.files or "audio" not in request.files:
        return jsonify({"error": "缺少 photo 或 audio 文件字段"}), 400

    pose = pose_map.normalize(request.form.get("pose"))
    purpose = request.form.get("purpose", "")
    if CFG["plan_tier"] == "free" and CFG.get("require_purpose", True) and not purpose.strip():
        return jsonify(HeyGenError(
            "免费版模式下 purpose 字段必填", status=400, code="missing_purpose",
        ).to_dict()), 400

    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(UPLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    photo, audio = request.files["photo"], request.files["audio"]
    photo_path = os.path.join(task_dir, photo.filename or "photo.png")
    audio_path = os.path.join(task_dir, audio.filename or "audio.wav")
    photo.save(photo_path)
    audio.save(audio_path)

    task_manager.submit(
        _generate_pipeline, photo_path=photo_path, audio_path=audio_path,
        pose=pose, engine_override=request.form.get("engine") or None,
        resolution_override=request.form.get("resolution") or None,
        text_prompt=request.form.get("text_prompt", ""), purpose=purpose,
        task_id=task_id,
    )
    return jsonify({"task_id": task_id, "status": "queued",
                    "poll_url": f"/api/task/{task_id}"}), 202


# ─── 孤儿任务取回（已扣费但产物没落地的，凭 video_id 回云端取） ───

def _recover_one(rec: dict) -> dict:
    """
    取回单条待处理任务：查云端状态 → 已完成则下载 + 拆分 alpha。

    Returns:
        {"video_id", "purpose", "status", ...产物路径}
        status: recovered(已取回) | pending(云端仍在生成) | failed(云端失败) | error
    """
    video_id = rec["video_id"]
    out_dir = rec.get("out_dir") or os.path.join(GENERATED_DIR, rec.get("task_id", video_id))
    base = {"video_id": video_id, "purpose": rec.get("purpose"),
            "task_id": rec.get("task_id")}
    try:
        # timeout 给小值：这里只是"查一下有没有"，不是真的等它生成完
        info = provider.poll_video(video_id, timeout=20, poll_interval=5)
    except HeyGenError as e:
        if e.code == "poll_timeout":
            return {**base, "status": "pending", "message": "云端仍在生成中"}
        pending_ledger.mark_failed(video_id, e)
        return {**base, "status": "failed", "message": str(e)}

    try:
        os.makedirs(out_dir, exist_ok=True)
        ext = ".webm" if info.get("output_format") == "webm" else ".mp4"
        raw_path = os.path.join(out_dir, f"raw{ext}")
        provider.download_video(info["video_url"], raw_path)

        matte_mode = rec.get("matte_mode", CFG["matte_mode"])
        crop_bottom = (int(CFG.get("watermark_crop_px", 0))
                       if CFG["watermark_policy"] == "crop" else 0)
        pair = media.to_matted_pair(raw_path, out_dir, mode=matte_mode,
                                    crop_bottom=crop_bottom)
        if not CFG.get("keep_raw_webm", False) and os.path.isfile(raw_path):
            try:
                os.remove(raw_path)
            except OSError:
                pass

        pending_ledger.resolve(video_id)
        print(f"[HeyGen-DH] 🔧 已取回孤儿任务 {video_id} "
              f"(purpose={rec.get('purpose')})")
        return {
            **base, "status": "recovered",
            "avatar_video": pair["avatar_video"],
            "alpha_matte": pair["alpha_matte"],
            "duration_seconds": pair["duration_seconds"],
            "matte_mode": pair["mode"],
            "matte_check": pair.get("matte_check", {}),
        }
    except (HeyGenError, media.MediaError) as e:
        pending_ledger.mark_failed(video_id, e)
        return {**base, "status": "error", "message": str(e)}


@app.route("/api/recover", methods=["POST", "GET"])
def api_recover():
    """
    取回「已提交并扣费、但产物没落地」的孤儿任务。

    典型场景：视频已在 HeyGen 云端生成成功，但本地在轮询/下载阶段遇网络中断，
    上游据此认为数字人生成失败、成片退化为无数字人。此接口凭台账里的
    video_id 回云端把已付费的产物取回，供上游重新合成。

    参数（query 或 form 均可）：
      purpose_prefix  只取回 purpose 以此开头的任务（按会话/页面精确过滤）
      dry_run         仅列出待取回项，不实际下载

    响应：{"pending_total", "attempted", "recovered": [...], "results": [...]}
    """
    prefix = (request.values.get("purpose_prefix") or "").strip()
    dry_run = request.values.get("dry_run", "").lower() in ("1", "true", "yes")

    # 先从磁盘重载：只信内存副本会漏掉其它进程/人工补录的已扣费任务
    pending_ledger.reload()
    items = pending_ledger.list_pending(purpose_prefix=prefix)
    if dry_run:
        return jsonify({"pending_total": pending_ledger.count(),
                        "matched": len(items), "items": items, "dry_run": True})

    results = [_recover_one(rec) for rec in items]
    recovered = [r for r in results if r["status"] == "recovered"]
    if items:
        print(f"[HeyGen-DH] 🔧 取回完成: {len(recovered)}/{len(items)} 成功"
              + (f" (过滤 purpose_prefix={prefix})" if prefix else ""))
    return jsonify({
        "pending_total": pending_ledger.count(),
        "attempted": len(items),
        "recovered": recovered,
        "results": results,
    })


@app.route("/api/task/<task_id>", methods=["GET"])
def api_task(task_id):
    task = task_manager.get(task_id)
    if task is None:
        return jsonify({"error": "task_not_found"}), 404
    return jsonify(task)


# ─── 声音克隆 ───

@app.route("/api/voice/clone", methods=["POST"])
def api_voice_clone():
    """
    POST /api/voice/clone
    上传一段声音样本，克隆成 HeyGen 声音，返回 voice_id（同一段样本以后
    命中本地缓存，不重复克隆）。

    请求：multipart/form-data
      - audio: 声音样本文件
      - name:  声音名称（可选，默认取文件名）
    """
    if "audio" not in request.files:
        return jsonify({"error": "缺少 audio 文件字段"}), 400
    audio = request.files["audio"]
    if audio.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(UPLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    save_path = os.path.join(task_dir, audio.filename)
    audio.save(save_path)
    print(f"[HeyGen-DH] 🎙️ 声音样本已保存: {save_path}")

    name = request.form.get("name") or os.path.splitext(audio.filename)[0]
    t0 = time.time()
    try:
        info = voice_registry.ensure(provider, save_path, name=name)
    except HeyGenError as e:
        return _error_response("voice_clone", e)

    return jsonify({
        "task_id": task_id,
        "voice_id": info["voice_id"],
        "voice_cached": info.get("voice_cached", False),
        "source": info.get("source"),
        "elapsed": round(time.time() - t0, 2),
    })


# ─── 数字人视频生成（脚本驱动：讲稿文本 + 克隆声音，HeyGen 自己做 TTS） ───

@app.route("/api/generate_from_script", methods=["POST"])
def api_generate_from_script():
    """
    POST /api/generate_from_script
    用 PPT 讲稿文本直接生成数字人视频：HeyGen 自己做 TTS（配合克隆声音）+
    口型同步，不需要预先用 CosyVoice 渲染音频再上传。

    请求：multipart/form-data
      - photo:     形象照片（用于命中/建立 avatar 缓存）
      - script:    讲稿文本（必填）
      - voice_id:  已克隆好的声音 ID（与 audio 二选一）
      - audio:     声音样本文件，voice_id 缺省时现场克隆（与 voice_id 二选一）
      - pose / engine / resolution / text_prompt / purpose: 同 /api/generate
    """
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400
    script = request.form.get("script", "").strip()
    if not script:
        return jsonify({"error": "缺少 script 文本字段"}), 400

    voice_id = request.form.get("voice_id") or None
    if not voice_id and "audio" not in request.files:
        return jsonify({"error": "缺少 voice_id 或 audio（声音样本），二选一必填"}), 400

    pose = pose_map.normalize(request.form.get("pose"))
    purpose = request.form.get("purpose", "")
    if CFG["plan_tier"] == "free" and CFG.get("require_purpose", True) and not purpose.strip():
        return jsonify(HeyGenError(
            "免费版模式下 purpose 字段必填", status=400, code="missing_purpose",
        ).to_dict()), 400

    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(UPLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    photo = request.files["photo"]
    photo_path = os.path.join(task_dir, photo.filename or "photo.png")
    photo.save(photo_path)

    audio_sample_path = None
    if not voice_id and "audio" in request.files and request.files["audio"].filename:
        audio = request.files["audio"]
        audio_sample_path = os.path.join(task_dir, audio.filename)
        audio.save(audio_sample_path)

    t0 = time.time()
    try:
        task_manager.submit(
            _generate_pipeline_from_script, photo_path=photo_path,
            audio_sample_path=audio_sample_path, voice_id=voice_id, script=script,
            pose=pose, engine_override=request.form.get("engine") or None,
            resolution_override=request.form.get("resolution") or None,
            text_prompt=request.form.get("text_prompt", ""), purpose=purpose,
            task_id=task_id,
        )
        status = task_manager.wait(task_id, timeout=CFG["timeout"] + 60)
    except HeyGenError as e:
        return _error_response("generate_from_script", e)

    if status["status"] == "failed":
        err = status.get("error") or {"error": "unknown", "message": "生成失败"}
        print(f"[HeyGen-DH] ❌ generate_from_script 任务失败 (task={task_id}): {err}")
        return jsonify(err), status.get("error_status", 502)

    result = status["result"]
    result["elapsed"] = round(time.time() - t0, 2)
    print(f"[HeyGen-DH] ✅ 脚本驱动生成完成: {task_id} | {result['duration_seconds']:.1f}s "
          f"| {result['engine_used']} | voice={result.get('voice_id')} "
          f"| 耗时 {result['elapsed']:.1f}s")
    return jsonify(result)


# ─── 姿态列表 ───

@app.route("/api/poses", methods=["GET"])
def api_poses():
    return jsonify({
        "poses": pose_map.describe(CFG["default_engine"]),
        "default": pose_map.DEFAULT_POSE,
        "engine": CFG["default_engine"],
    })


# ─── 手动卸载（云端服务无模型可卸载，保持契约一致） ───

@app.route("/api/unload", methods=["POST"])
def api_unload():
    return jsonify({"unloaded": False, "message": "云端服务，无需卸载模型"})


# ─── 静态产物下发（跨机部署时供 digital_human.py 下载） ───

@app.route("/files/<task_id>/<path:filename>", methods=["GET"])
def files(task_id, filename):
    directory = os.path.join(GENERATED_DIR, task_id)
    return send_from_directory(directory, filename)


# ================= 🚀 启动入口 =================

def main():
    parser = argparse.ArgumentParser(
        description="HeyGen 云端数字人适配服务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python heygen_dh_service.py                  # 默认端口 9892
  python heygen_dh_service.py --port 9892
        """,
    )
    parser.add_argument("--port", type=int,
                       default=HEYGEN_SERVER.get("port", 9892),
                       help="服务端口号 (默认 9892)")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="监听地址")
    args = parser.parse_args()

    print("=" * 56)
    print("  HeyGen Cloud Digital Human Service")
    print(f"  Port:        {args.port}")
    print(f"  Provider:    {CFG['provider']}")
    print(f"  Plan Tier:   {CFG['plan_tier']}")
    print(f"  Engine:      {CFG['default_engine']}")
    print(f"  Matte Mode:  {CFG['matte_mode']}")
    print(f"  Work Dir:    {WORK_DIR}")
    print("=" * 56)
    _check_free_tier_safety()
    _print_startup_banner()

    try:
        from waitress import serve as waitress_serve
        print(f"[HeyGen-DH] 🚀 Waitress 服务器启动: http://{args.host}:{args.port} (max_concurrent={CFG['max_concurrent']}, threads=12)")
        waitress_serve(app, host=args.host, port=args.port, threads=12)
    except ImportError:
        print("[HeyGen-DH] ⚠️ waitress 未安装，回退至 Flask 开发服务器")
        app.run(host=args.host, port=args.port, debug=False)
    finally:
        task_manager.shutdown()


if __name__ == "__main__":
    main()
