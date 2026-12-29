# -*- coding: utf-8 -*-
"""
数字人客户端模块 — 与 EchoMimicV2 GPU 服务通信 & 视频合成
===========================================================

本模块由 Flask 主应用 (app.py) 调用，负责：
  1. 发现并连接 EchoMimicV2 远程/本地 GPU 服务
  2. 上传照片 & 音频，获取带 alpha 通道的数字人视频
  3. 利用 FFmpeg 将数字人视频以画中画方式合成到 PPT 画面上

依赖：
  - requests        HTTP 客户端
  - subprocess      调用 FFmpeg
  - config_local    读取服务地址 & 布局参数（可选）
"""

import os
import re
import time
import requests
import subprocess

# ─── 从 config_local 读取配置，找不到则使用默认值 ───
try:
    from config_local import ECHOMIMIC_SERVER
except ImportError:
    ECHOMIMIC_SERVER = {"host": "127.0.0.1", "port": 9890}
    print("[DigitalHuman] ⚠️ 未找到 config_local.py 中的 ECHOMIMIC_SERVER，使用默认值 127.0.0.1:9890")

try:
    from config_local import ECHOMIMIC_V3_SERVER
except ImportError:
    ECHOMIMIC_V3_SERVER = {"host": "127.0.0.1", "port": 9891}

try:
    from config_local import HEYGEN_SERVER
except ImportError:
    HEYGEN_SERVER = {"host": "127.0.0.1", "port": 9892}

try:
    from config_local import ECHOMIMIC_ENGINE
except ImportError:
    ECHOMIMIC_ENGINE = "v2"  # 默认使用 V2

try:
    from config_local import DH_PIP_LAYOUT
except ImportError:
    DH_PIP_LAYOUT = {
        "avatar_width": 480,
        "avatar_height": 1080,
        "position": "right_bottom",
        "padding_x": 20,
        "vertical_align": "bottom",   # bottom=人物贴底边(不悬浮) | center=垂直居中
        "padding_y": 0,               # 贴底时距底边留白，0=完全贴底
        "shadow": True,
        "shadow_opacity": 0.15,
        "shadow_blur": 6,
        "shadow_offset": 3,
    }
    print("[DigitalHuman] ⚠️ 未找到 config_local.py 中的 DH_PIP_LAYOUT，使用默认布局")


# ================= 🧍 姿态预设系统 =================

POSE_PRESETS = {
    "neutral":    {"desc": "中性站姿", "emoji": "🧍", "use_for": "一般内容"},
    "presenting": {"desc": "展示姿态", "emoji": "👉", "use_for": "介绍新概念"},
    "explaining": {"desc": "讲解姿态", "emoji": "🤲", "use_for": "详细解释"},
    "thinking":   {"desc": "思考姿态", "emoji": "🤔", "use_for": "分析讨论"},
    "pointing":   {"desc": "指示姿态", "emoji": "📌", "use_for": "强调要点"},
    "greeting":   {"desc": "迎宾姿态", "emoji": "👋", "use_for": "开场/结束"},
}

# 循环分配用的中间姿态序列（去掉首尾专用的 greeting / neutral）
_MIDDLE_POSES = ["presenting", "explaining", "thinking", "pointing"]

# 默认姿态。集中定义，避免"neutral"字面量散落各处导致改默认值时漏改
# （曾散落在函数默认参数、未知姿态回退、批量分配等 5 处）。
# 需与前端姿态卡片的默认选中项、heygen/pose_map.DEFAULT_POSE 保持一致。
DEFAULT_POSE = "explaining"


def _service_url(path: str) -> str:
    """拼接数字人服务完整 URL，根据引擎版本选择端口"""
    if ECHOMIMIC_ENGINE == "heygen":
        server = HEYGEN_SERVER
    elif ECHOMIMIC_ENGINE == "v3":
        server = ECHOMIMIC_V3_SERVER
    else:
        server = ECHOMIMIC_SERVER
    host = server.get("host", "127.0.0.1")
    port = server.get("port", 9890)
    return f"http://{host}:{port}{path}"


# ================= 🔍 服务发现 =================

def discover_dh_service() -> dict | None:
    """
    检查 EchoMimicV2 GPU 服务是否在线。

    Returns:
        dict  — 包含 status / gpu_memory / model_loaded 等信息
        None  — 服务不可达
    """
    url = _service_url("/api/health")
    if ECHOMIMIC_ENGINE == "heygen":
        engine_label = f"HeyGen(:{HEYGEN_SERVER.get('port', 9892)})"
    elif ECHOMIMIC_ENGINE == "v3":
        engine_label = f"V3(:{ECHOMIMIC_V3_SERVER.get('port', 9891)})"
    else:
        engine_label = f"V2(:{ECHOMIMIC_SERVER.get('port', 9890)})"
    try:
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        info = resp.json()
        print(f"[DigitalHuman] ✅ GPU 服务在线 [{engine_label}]: {url}  模型状态={info.get('model_loaded')}")
        return info
    except requests.ConnectionError:
        print(f"[DigitalHuman] ❌ GPU 服务不可达: {url}")
        return None
    except Exception as e:
        print(f"[DigitalHuman] ❌ 检查 GPU 服务失败: {e}")
        return None


# ================= 📷 照片预处理 =================

def preprocess_photo(photo_path: str) -> dict:
    """
    将照片发送至 GPU 服务进行预处理（人脸检测、裁剪对齐等）。

    Args:
        photo_path: 本地照片文件路径

    Returns:
        dict 包含:
          - processed_path  预处理后的照片路径（服务端）
          - thumbnail_path  缩略图路径
          - face_detected   是否检测到人脸 (bool)

    Raises:
        FileNotFoundError: 照片文件不存在
        RuntimeError:      服务调用失败
    """
    if not os.path.isfile(photo_path):
        raise FileNotFoundError(f"照片文件不存在: {photo_path}")

    url = _service_url("/api/preprocess")
    print(f"[DigitalHuman] 📷 预处理照片: {photo_path}")

    try:
        with open(photo_path, "rb") as f:
            files = {"photo": (os.path.basename(photo_path), f)}
            # HeyGen 引擎的 preprocess 会同步等云端建档训练完成（可达数分钟），
            # 30s 会在服务端还在正常工作时就掐断连接；本地引擎命中不了这么久
            timeout = 360 if ECHOMIMIC_ENGINE == "heygen" else 30
            resp = requests.post(url, files=files, timeout=timeout)
            resp.raise_for_status()

        result = resp.json()
        face_ok = result.get("face_detected", False)
        status_icon = "✅" if face_ok else "⚠️"
        print(f"[DigitalHuman] {status_icon} 预处理完成, 人脸检测={'是' if face_ok else '否'}")
        return result
    except requests.RequestException as e:
        raise RuntimeError(f"照片预处理请求失败: {e}")


# ================= 🎬 数字人视频生成 =================

def generate_matted_video(
    photo_path: str,
    audio_path: str,
    output_dir: str,
    pose: str = DEFAULT_POSE,
    text_prompt: str = "",
    purpose: str = "",
    engine: str = "",
    expressiveness: str = "",
) -> dict:
    """
    调用 GPU 服务生成数字人视频 + alpha 抠像蒙版。

    流程：
      1. 上传照片 + 音频 + 姿态名称到 /api/generate
      2. 服务端执行 EchoMimicV2 推理 → 得到 avatar_video
      3. 服务端执行 RobustVideoMatting → 得到 alpha_matte
      4. 客户端下载两个文件到 output_dir

    Args:
        photo_path:  形象照片路径
        audio_path:  语音音频路径
        output_dir:  输出目录
        pose:        姿态名称，见 POSE_PRESETS
        purpose:     仅 HeyGen 引擎 + 免费版账号用到——生成用途说明，用于
                     配额账本留痕；留空时自动按 output_dir 生成一个可追溯的
                     默认值，其它引擎忽略此参数

    Returns:
        dict: {"video_path": str, "matte_path": str}

    Raises:
        FileNotFoundError: 输入文件不存在
        RuntimeError:      服务调用失败
    """
    # ── 参数校验 ──
    for label, fpath in [("照片", photo_path), ("音频", audio_path)]:
        if not os.path.isfile(fpath):
            raise FileNotFoundError(f"{label}文件不存在: {fpath}")

    if pose not in POSE_PRESETS:
        print(f"[DigitalHuman] ⚠️ 未知姿态 '{pose}'，回退至 '{DEFAULT_POSE}'")
        pose = DEFAULT_POSE

    os.makedirs(output_dir, exist_ok=True)
    url = _service_url("/api/generate")

    if ECHOMIMIC_ENGINE == "v3":
        print(f"[DigitalHuman] 🎬 开始生成 [V3 引擎]")
    elif ECHOMIMIC_ENGINE == "heygen":
        pose_info = POSE_PRESETS.get(pose, POSE_PRESETS["neutral"])
        print(f"[DigitalHuman] 🎬 开始生成 [HeyGen 引擎]: 姿态={pose_info['emoji']} {pose_info['desc']}")
    else:
        pose_info = POSE_PRESETS.get(pose, POSE_PRESETS["neutral"])
        print(f"[DigitalHuman] 🎬 开始生成 [V2 引擎]: 姿态={pose_info['emoji']} {pose_info['desc']}")
    t0 = time.time()

    try:
        with open(photo_path, "rb") as pf, open(audio_path, "rb") as af:
            files = {
                "photo": (os.path.basename(photo_path), pf),
                "audio": (os.path.basename(audio_path), af),
            }
            data = {}
            if ECHOMIMIC_ENGINE == "v3":
                # V3 不需要 pose，支持 text_prompt
                if text_prompt:
                    data["text_prompt"] = text_prompt
            else:
                # V2 / HeyGen 都吃 pose；HeyGen 额外支持 text_prompt 追加进
                # motionPrompt（仅 Avatar IV 生效，Avatar III 会被服务端丢弃），
                # 以及 purpose（免费版强制要求，留空时自动生成可追溯默认值）
                data["pose"] = pose
                if ECHOMIMIC_ENGINE == "heygen":
                    if text_prompt:
                        data["text_prompt"] = text_prompt
                    data["purpose"] = purpose or (
                        f"ppt2video:{os.path.basename(output_dir.rstrip(os.sep))}")
                    # 用户在前端选的数字人模型（avatar_iii/iv/v）；留空则用
                    # 9892 配置里的 default_engine
                    if engine:
                        data["engine"] = engine
                    # 动作表现力 high|medium|low；仅 Avatar IV 生效，
                    # 服务端会按引擎过滤，这里照传即可
                    if expressiveness:
                        data["expressiveness"] = expressiveness
            resp = requests.post(url, files=files, data=data, timeout=1800)
            resp.raise_for_status()

        result = resp.json()
        elapsed = time.time() - t0
        print(f"[DigitalHuman] ✅ 生成完成, 耗时 {elapsed:.1f}s")

        # ── 下载生成的视频和蒙版文件 ──
        video_path = os.path.join(output_dir, "avatar_video.mp4")
        matte_path = os.path.join(output_dir, "alpha_matte.mp4")

        # 优先信任本地路径字段（同机部署，EchoMimicV2/V3/HeyGen 皆如此），
        # 只有当它不是本机可读文件时才退化为按 URL 下载。
        # ⚠️ 不能像以前那样优先取 *_url 字段——HeyGen 服务返回的 avatar_video_url
        # 是形如 "/files/<task_id>/xxx.mp4" 的相对路径，既不以 http 开头也不是
        # 真实本地路径，若被当作最终路径直接使用，后续合成阶段会报"文件不存在"。
        remote_video = result.get("avatar_video") or result.get("avatar_video_url")
        remote_matte = result.get("alpha_matte") or result.get("alpha_matte_url")

        if remote_video and os.path.isfile(remote_video):
            video_path = remote_video
            print(f"[DigitalHuman] 📂 视频路径 (本地): {video_path}")
        elif remote_video and remote_video.startswith("http"):
            _download_file(remote_video, video_path)
        elif remote_video:
            _download_file(_service_url(remote_video), video_path)

        if remote_matte and os.path.isfile(remote_matte):
            matte_path = remote_matte
            print(f"[DigitalHuman] 📂 蒙版路径 (本地): {matte_path}")
        elif remote_matte and remote_matte.startswith("http"):
            _download_file(remote_matte, matte_path)
        elif remote_matte:
            _download_file(_service_url(remote_matte), matte_path)

        return {"video_path": video_path, "matte_path": matte_path}

    except requests.RequestException as e:
        raise RuntimeError(f"数字人视频生成请求失败: {e}")


def recover_pending(purpose_prefix: str = "", timeout: int = 600) -> dict:
    """
    取回「已提交并扣费、但产物没落地」的孤儿任务（仅 HeyGen 引擎有意义）。

    用于这种情况：云端其实已经把数字人视频生成好了，但本地在轮询/下载阶段
    遇到网络中断，于是该页退化成"无数字人"。此函数让服务端凭 video_id 回
    云端把已付费的产物取回，调用方据此重新合成，避免"钱花了、片子没有人"。

    Args:
        purpose_prefix: 只取回 purpose 以此开头的任务；传本次会话的前缀可
                        避免误取其它任务的产物
    Returns:
        {purpose: {"video_path", "matte_path", "duration_seconds"}}
        取不到任何东西时返回空 dict（不抛异常，调用方按"没有"处理即可）
    """
    if ECHOMIMIC_ENGINE != "heygen":
        return {}
    url = _service_url("/api/recover")
    try:
        resp = requests.post(url, data={"purpose_prefix": purpose_prefix},
                             timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"[DigitalHuman] ⚠️ 取回孤儿任务失败: {e}")
        return {}

    out = {}
    for item in data.get("recovered", []):
        p = item.get("purpose")
        if p and item.get("avatar_video") and item.get("alpha_matte"):
            out[p] = {"video_path": item["avatar_video"],
                      "matte_path": item["alpha_matte"],
                      "duration_seconds": item.get("duration_seconds")}
    if out:
        print(f"[DigitalHuman] 🔧 已从云端取回 {len(out)} 个已付费的数字人产物")
    elif data.get("attempted"):
        states = [r.get("status") for r in data.get("results", [])]
        print(f"[DigitalHuman] ℹ️ 有 {data['attempted']} 个待取回任务但均未成功: {states}")
    return out


def _probe_video_height(path: str) -> int | None:
    """取视频高度，失败返回 None。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=height", "-of", "csv=p=0", path],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30,
        )
        return int((r.stdout or "").strip().splitlines()[0])
    except (ValueError, IndexError, subprocess.TimeoutExpired, FileNotFoundError):
        return None


def detect_person_bbox(alpha_matte: str, sample_frames: int = 60) -> tuple[int, int, int, int] | None:
    """
    在 alpha 蒙版上求「人物」的完整包围盒，返回 (x, y, w, h)。
    用 cropdetect reset=0 对多帧取并集，避免人物移动时被裁到。
    """
    if not alpha_matte or not os.path.isfile(alpha_matte):
        return None
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-i", alpha_matte,
             "-vf", "cropdetect=limit=16:round=2:reset=0",
             "-frames:v", str(sample_frames), "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"[DigitalHuman] ⚠️ 人物包围盒检测失败({e})，按不裁剪处理")
        return None

    matches = re.findall(r"crop=(\d+):(\d+):(-?\d+):(-?\d+)", proc.stderr or "")
    if not matches:
        return None
    w, h, x, y = (int(v) for v in matches[-1])
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        return None
    return x, y, w, h


def detect_person_vertical_bounds(alpha_matte: str, sample_frames: int = 60) -> tuple[int, int] | None:
    """
    在 alpha 蒙版上求「人物」的垂直范围，返回 (top_y, height)。
    """
    bbox = detect_person_bbox(alpha_matte, sample_frames=sample_frames)
    if not bbox:
        return None
    _, y, _, h = bbox
    return y, h


def _probe_video_size(video_path: str) -> tuple[int, int] | None:
    """用 ffprobe 读取首个视频流的 (width, height)。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0",
             video_path],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        parts = (r.stdout or "").strip().splitlines()[0].split(",")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError, subprocess.TimeoutExpired, FileNotFoundError):
        return None


# ================= ⭕ 圆形头像模式配置与素材 =================

CIRCLE_POSITIONS = {
    "bottom_right": "右下角",
    "bottom_left":  "左下角",
    "top_right":    "右上角",
    "top_left":     "左上角",
}

CIRCLE_BG_PRESETS = {
    "soft_blue":  {"label": "淡灰蓝", "inner": (238, 243, 249), "outer": (210, 222, 236), "swatch": "#DCE6F2", "ring": (255, 255, 255, 238)},
    "warm_ivory": {"label": "暖米白", "inner": (250, 246, 238), "outer": (234, 224, 206), "swatch": "#EFE7D8", "ring": (255, 255, 255, 238)},
    "pure_white": {"label": "纯净白", "inner": (255, 255, 255), "outer": (239, 243, 248), "swatch": "#F8FAFC", "ring": (226, 232, 240, 240)},
    "deep_navy":  {"label": "深藏青", "inner": (37, 59, 94),    "outer": (20, 34, 56),    "swatch": "#1E3250", "ring": (255, 255, 255, 220)},
    "tech_cyan":  {"label": "科技青", "inner": (27, 66, 84),    "outer": (14, 37, 51),    "swatch": "#163848", "ring": (125, 211, 252, 215)},
}


def _prepare_circle_assets(diameter: int, bg_key: str) -> tuple[str, str, str]:
    """生成并缓存圆形抗锯齿遮罩、径向渐变圆底与精致外圈描边环。"""
    import numpy as np
    from PIL import Image, ImageDraw

    bg_key = bg_key if bg_key in CIRCLE_BG_PRESETS else "soft_blue"
    preset = CIRCLE_BG_PRESETS[bg_key]
    cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "outputs", "_circle_cache")
    os.makedirs(cache_dir, exist_ok=True)

    mask_path = os.path.join(cache_dir, f"mask_{diameter}.png")
    bg_path   = os.path.join(cache_dir, f"bg_{diameter}_{bg_key}.png")
    ring_path = os.path.join(cache_dir, f"ring_{diameter}_{bg_key}.png")

    S = 4
    DS = diameter * S

    if not os.path.isfile(mask_path):
        mask_hi = Image.new("L", (DS, DS), 0)
        ImageDraw.Draw(mask_hi).ellipse((S * 2, S * 2, DS - S * 2, DS - S * 2), fill=255)
        mask_hi.resize((diameter, diameter), Image.LANCZOS).save(mask_path)

    if not os.path.isfile(bg_path):
        yy, xx = np.mgrid[0:diameter, 0:diameter]
        dist = np.sqrt((xx - diameter / 2.0) ** 2 + (yy - diameter * 0.42) ** 2) / (diameter * 0.65)
        dist = np.clip(dist, 0.0, 1.0)
        c_in = np.array(preset["inner"], dtype=np.float32)
        c_out = np.array(preset["outer"], dtype=np.float32)
        grad = (c_in * (1.0 - dist[..., None]) + c_out * dist[..., None]).astype(np.uint8)
        Image.fromarray(grad, mode="RGB").save(bg_path)

    if not os.path.isfile(ring_path):
        ring_hi = Image.new("RGBA", (DS, DS), (0, 0, 0, 0))
        border_w = max(2, int(round(diameter * 0.015))) * S
        ImageDraw.Draw(ring_hi).ellipse(
            (S * 2, S * 2, DS - S * 2, DS - S * 2),
            outline=preset["ring"],
            width=border_w,
        )
        ring_hi.resize((diameter, diameter), Image.LANCZOS).save(ring_path)

    return mask_path, bg_path, ring_path


def _composite_circle_pip(
    bg_input: str,
    avatar_video: str,
    alpha_matte: str,
    audio_path: str,
    output_path: str,
    cfg: dict,
    is_base_video: bool,
    slide_pause: float = 0.0,
) -> str:
    """
    圆形头像模式合成：将数字人以头肩近景居中嵌入抗锯齿圆形画框，
    叠加到全屏 PPT 的四个角落之一（支持多配色圆底与自适应尺寸）。
    """
    t0 = time.time()
    canvas_size = _probe_video_size(bg_input) or (1920, 1080)
    canvas_w, canvas_h = canvas_size

    circle_ratio = float(cfg.get("circle_ratio") or 0.24)
    circle_ratio = max(0.14, min(0.40, circle_ratio))
    D = max(120, int(canvas_h * circle_ratio) // 2 * 2)

    position = cfg.get("circle_position", "bottom_right")
    if position not in CIRCLE_POSITIONS:
        position = "bottom_right"
    bg_key = cfg.get("circle_bg", "soft_blue")
    if bg_key not in CIRCLE_BG_PRESETS:
        bg_key = "soft_blue"

    margin_x = max(16, int(canvas_w * 0.022))
    margin_y = max(16, int(canvas_h * 0.028))

    if position == "bottom_right":
        ox, oy = f"W-w-{margin_x}", f"H-h-{margin_y}"
    elif position == "bottom_left":
        ox, oy = f"{margin_x}", f"H-h-{margin_y}"
    elif position == "top_right":
        ox, oy = f"W-w-{margin_x}", f"{margin_y}"
    else:  # top_left
        ox, oy = f"{margin_x}", f"{margin_y}"

    # 自适应头肩正方形裁切（兼容远景半身与近景头肩）
    src_size = _probe_video_size(avatar_video) or (720, 1280)
    src_w, src_h = src_size
    bbox = detect_person_bbox(alpha_matte)
    if bbox:
        bx, by, bw, bh = bbox
        side = min(src_w, src_h, max(int(bw * 0.94), int(bh * 0.62)))
        side = max(120, side // 2 * 2)
        cx = bx + bw // 2
        crop_x = max(0, min(src_w - side, cx - side // 2))
        crop_y = max(0, min(src_h - side, by - int(side * 0.10)))
    else:
        side = min(src_w, src_h) // 2 * 2
        crop_x = (src_w - side) // 2
        crop_y = max(0, int(src_h * 0.18))

    mask_path, cbg_path, ring_path = _prepare_circle_assets(D, bg_key)

    print(f"[DigitalHuman] ⭕ 圆形头像合成开始: D={D}px ({circle_ratio:.0%}), "
          f"位置={CIRCLE_POSITIONS[position]}, 底色={CIRCLE_BG_PRESETS[bg_key]['label']}, "
          f"头肩裁切={side}x{side}@{crop_x},{crop_y}")

    pause = max(0.0, min(3.0, float(slide_pause or 0.0)))
    tpad_expr = f",tpad=stop_mode=clone:stop_duration={pause + 0.5:.3f}" if pause > 0.01 else ""
    audio_pad = f";[6:a]apad=pad_dur={pause:.3f}[outa]" if pause > 0.01 else ""
    audio_map = "[outa]" if pause > 0.01 else "6:a"

    fc = (
        f"[2:v][3:v]alphamerge,crop={side}:{side}:{crop_x}:{crop_y},"
        f"scale={D}:{D}:flags=lanczos[person];"
        f"[1:v][person]overlay=0:0:shortest=1,format=rgba[boxed];"
        f"[boxed][4:v]alphamerge{tpad_expr}[circled];"
        f"[0:v][circled]overlay={ox}:{oy}:shortest=1[with_dh];"
        f"[with_dh][5:v]overlay={ox}:{oy}[vout]"
        f"{audio_pad}"
    )

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if is_base_video:
        cmd.extend(["-i", bg_input])
    else:
        cmd.extend(["-loop", "1", "-i", bg_input])
    cmd.extend([
        "-loop", "1", "-i", cbg_path,     # 1: 圆内渐变底色
        "-i", avatar_video,               # 2: 数字人彩色轨
        "-i", alpha_matte,                # 3: 数字人 Alpha 蒙版
        "-loop", "1", "-i", mask_path,    # 4: 圆形抗锯齿遮罩
        "-loop", "1", "-i", ring_path,    # 5: 外圈细描边
        "-i", audio_path,                 # 6: 音频
        "-filter_complex", fc,
        "-map", "[vout]", "-map", audio_map,
        "-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "5M", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        output_path,
    ])

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except subprocess.CalledProcessError as e:
        # 硬编不可用时回退 libx264
        print(f"[DigitalHuman] ⚠️ h264_nvenc 圆形合成失败，尝试 libx264 回退: {(e.stderr or '')[-200:]}")
        cmd_sw = [x if x != "h264_nvenc" else "libx264" for x in cmd]
        cmd_sw = [x if x != "p4" else "veryfast" for x in cmd_sw]
        subprocess.run(cmd_sw, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)

    if not os.path.isfile(output_path):
        raise RuntimeError(f"圆形头像合成未产出文件: {output_path}")
    size_mb = os.path.getsize(output_path) / (1024 * 1024)
    print(f"[DigitalHuman] ✅ 圆形头像合成完成: {output_path} ({size_mb:.1f}MB, {time.time() - t0:.1f}s)")
    return output_path


def _download_file(url: str, local_path: str):
    """从远程 URL 下载文件到本地"""
    print(f"[DigitalHuman] ⬇️ 下载: {url} → {local_path}")
    try:
        resp = requests.get(url, stream=True, timeout=120)
        resp.raise_for_status()
        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        print(f"[DigitalHuman] ✅ 下载完成: {os.path.getsize(local_path)} bytes")
    except Exception as e:
        raise RuntimeError(f"文件下载失败 ({url}): {e}")


# ================= 📦 批量生成 =================

def batch_generate_matted(
    photo_path: str,
    audio_files_dict: dict,
    output_dir: str,
    poses_dict: dict | None = None,
) -> dict:
    """
    批量生成多页数字人视频。由于 GPU 资源限制，逐页顺序生成。

    Args:
        photo_path:       形象照片路径
        audio_files_dict: {page_num: audio_path} 页码 → 音频文件映射
        output_dir:       输出根目录
        poses_dict:       {page_num: pose_name} 页码 → 姿态映射（可选）

    Returns:
        {page_num: {"video_path": str, "matte_path": str}}
    """
    if poses_dict is None:
        poses_dict = auto_assign_poses(sorted(audio_files_dict.keys()))

    results = {}
    total = len(audio_files_dict)
    print(f"[DigitalHuman] 📦 批量生成开始: 共 {total} 页")

    for idx, (page_num, audio_path) in enumerate(sorted(audio_files_dict.items()), 1):
        pose = poses_dict.get(page_num, DEFAULT_POSE)
        page_output_dir = os.path.join(output_dir, f"page_{page_num}")
        os.makedirs(page_output_dir, exist_ok=True)

        print(f"[DigitalHuman] ── [{idx}/{total}] 第 {page_num} 页, 姿态={pose} ──")
        try:
            result = generate_matted_video(photo_path, audio_path, page_output_dir, pose=pose)
            results[page_num] = result
        except Exception as e:
            print(f"[DigitalHuman] ❌ 第 {page_num} 页生成失败: {e}")
            results[page_num] = {"error": str(e)}

    success_count = sum(1 for v in results.values() if "error" not in v)
    print(f"[DigitalHuman] 📦 批量生成完成: {success_count}/{total} 成功")
    return results


# ================= 🎭 姿态自动分配 =================

def auto_assign_poses(selected_pages: list) -> dict:
    """
    根据页面位置自动分配姿态。

    当前规则：所有页面统一使用 DEFAULT_POSE（展示姿态）。

    Args:
        selected_pages: 已选页码列表（需有序）

    Returns:
        {page_num: pose_name}
    """
    if not selected_pages:
        return {}

    pages = sorted(selected_pages)
    poses = {page: DEFAULT_POSE for page in pages}

    pose_summary = ", ".join(
        f"P{p}={POSE_PRESETS[ps]['emoji']}" for p, ps in sorted(poses.items())
    )
    print(f"[DigitalHuman] 🎭 姿态自动分配: {pose_summary}")
    return poses


# ================= 🖼️ 画中画合成 =================

def composite_pip(
    ppt_image: str,
    avatar_video: str,
    alpha_matte: str,
    audio_path: str,
    output_path: str,
    layout: dict | None = None,
    base_video: str | None = None,
    slide_pause: float = 0.0,
) -> str:
    """
    核心合成函数 — 将数字人视频以画中画方式叠加到 PPT 幻灯片画面上。

    处理流程 (FFmpeg filter_complex):
      1. 缩放数字人视频至指定尺寸 (pad 保持比例)
      2. 缩放 alpha 蒙版至相同尺寸
      3. alphamerge 合并 → 透明前景
      4. 生成阴影层 (colorchannelmixer 降低不透明度 → 黑色化 → boxblur)
      5. 先叠加阴影，再叠加前景到 PPT 背景上
      6. 合并音频轨道
      7. 使用 h264_nvenc 硬件编码输出

    Args:
        ppt_image:    PPT 幻灯片图片路径（背景，base_video为None时使用）
        avatar_video: 数字人视频路径
        alpha_matte:  alpha 抠像蒙版视频路径
        audio_path:   音频文件路径
        output_path:  最终输出视频路径
        layout:       布局参数字典（可选，默认使用 DH_PIP_LAYOUT）
        base_video:   底层视频路径（可选，用于叠加在演播室模式视频上）

    Returns:
        str: 输出文件路径

        RuntimeError:      FFmpeg 执行失败
    """
    # ── 参数校验 ──
    # 确定底层输入：优先使用 base_video，否则使用 ppt_image
    bg_input = base_video or ppt_image
    bg_label = "演播室视频" if base_video else "PPT 图片"
    for label, fpath in [
        (bg_label, bg_input),
        ("数字人视频", avatar_video),
        ("Alpha 蒙版", alpha_matte),
        ("音频", audio_path),
    ]:
        if not fpath or not os.path.isfile(fpath):
            raise FileNotFoundError(f"{label}文件不存在: {fpath}")

    cfg = layout or DH_PIP_LAYOUT
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    # 圆形头像模式分流
    if cfg.get("style") == "circle":
        return _composite_circle_pip(
            bg_input=bg_input,
            avatar_video=avatar_video,
            alpha_matte=alpha_matte,
            audio_path=audio_path,
            output_path=output_path,
            cfg=cfg,
            is_base_video=bool(base_video),
            slide_pause=slide_pause,
        )

    aw = cfg.get("avatar_width", 480)
    ah = cfg.get("avatar_height", 1080)
    px = cfg.get("padding_x", 20)
    # 数字人高度占画面高度的比例（前端可选 2/3、1/2、1/3）。
    # 设了它就按画面实际高度算出目标高度，比写死 avatar_height 更可靠——
    # 演播室成片是 1280x800，而默认 avatar_height=1080 比画面还高，
    # 会把人物顶部裁掉；用比例则永远相对当前画面，不会溢出。
    height_ratio = cfg.get("height_ratio")
    use_shadow = cfg.get("shadow", True)
    shadow_opacity = cfg.get("shadow_opacity", 0.15)
    shadow_blur = cfg.get("shadow_blur", 6)
    shadow_offset = cfg.get("shadow_offset", 3)
    # 垂直对齐: "bottom" = 人物贴画面底边（避免悬浮），"center" = 垂直居中（旧行为）
    valign = cfg.get("vertical_align", "bottom")
    py = cfg.get("padding_y", 0)  # 贴底时距底边的留白，0 = 完全贴底
    # 是否自动裁掉源视频里人物上下的透明留白（贴底效果的必要前置，见下文注释）
    trim_transparent = cfg.get("trim_transparent", True)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    # 按比例模式：先探底层画面高度，再算数字人目标高度
    target_h = None
    if height_ratio:
        canvas_h = _probe_video_height(bg_input)
        if canvas_h:
            target_h = int(canvas_h * float(height_ratio)) // 2 * 2  # 偶数，编码器要求
        else:
            print(f"[DigitalHuman] ⚠️ 无法探测底层高度，height_ratio 失效，回退固定尺寸")

    print(f"[DigitalHuman] 🖼️ 画中画合成开始")
    print(f"[DigitalHuman]   底层: {bg_input} ({'video' if base_video else 'image'})")
    print(f"[DigitalHuman]   数字人: {avatar_video}")
    print(f"[DigitalHuman]   蒙版: {alpha_matte}")
    if target_h:
        print(f"[DigitalHuman]   布局: 高度占比 {float(height_ratio):.0%} "
              f"→ {target_h}px (画面高 {canvas_h}px), padding_x={px}, "
              f"垂直对齐={valign}, padding_y={py}")
    else:
        print(f"[DigitalHuman]   布局: {aw}x{ah}, padding_x={px}, "
              f"垂直对齐={valign}" + (f", padding_y={py}" if valign == "bottom" else ""))
    t0 = time.time()

    # ── 构建 FFmpeg filter_complex ──
    # 输入流:
    #   0 = PPT 背景图 (loop) 或 base_video
    #   1 = 数字人视频
    #   2 = alpha 蒙版
    #   3 = 音频

    # Step 0: 先裁掉源视频里人物上下的透明留白（贴底的关键前置步骤）
    #
    # ⚠️ 人物"悬浮"有两层原因，缺一不可修：
    #   ① pad 偏移：内容在 480x1080 框内垂直居中 → 用 (oh-ih) 沉到框底解决
    #   ② 源视频留白：HeyGen fit=contain 使人物并不铺满画面，底部常有十几个
    #      百分点的透明空白。此时对齐的是"视频边框"，人物仍悬在空中——实测
    #      一段 720x1280 产物人物只占 21.9%~83.8%，底部空 15.9%(约136px)。
    # 这里针对 ② 先按蒙版求人物包围盒并裁掉上下留白，再走原来的缩放/对齐。
    # 只裁纵向、保留全宽：横向构图不变，人物在画面中的大小也不变。
    crop_filter = ""
    if trim_transparent and valign == "bottom":
        bounds = detect_person_vertical_bounds(alpha_matte)
        if bounds:
            top_y, content_h = bounds
            src_h = _probe_video_height(avatar_video)
            trimmed = (src_h - (top_y + content_h)) if src_h else 0
            if src_h and trimmed > src_h * 0.02:   # 空白超过 2% 才值得裁
                crop_filter = f"crop=iw:{content_h}:0:{top_y},"
                print(f"[DigitalHuman]   ✂️ 裁掉人物上下留白: "
                      f"源高{src_h} → {content_h} (顶部{top_y}, 底部{trimmed}px)")
            else:
                print(f"[DigitalHuman]   人物已基本贴合源视频边界，无需裁剪")
        else:
            print(f"[DigitalHuman]   ⚠️ 未能检测人物边界，跳过裁剪")

    # Step 1-2: 缩放数字人视频和蒙版至目标尺寸
    filters = []
    if target_h:
        # 比例模式：直接缩到目标高度，宽度按比例自适应（-2 保证偶数）。
        # 不做 pad —— 没有多余透明边，overlay 的 w/h 就是人物实际尺寸，
        # 右对齐(W-w-px)和贴底(H-h-py)都能精确落位，也不会像固定框那样
        # 因 avatar_height 超出画面而裁掉顶部。
        scale_expr = f"{crop_filter}scale=-2:{target_h}"
        filters.append(f"[1:v]{scale_expr}[avatar_scaled]")
        filters.append(f"[2:v]{scale_expr}[matte_scaled]")
    else:
        # 固定框模式（旧行为）：缩进 aw×ah 的框再补透明边，
        # pad 用 (oh-ih) 让内容沉到框底部，配合裁剪使人物贴合画面底边
        pad_y = "(oh-ih)" if valign == "bottom" else "(oh-ih)/2"
        scale_filter = (
            f"{crop_filter}"
            f"scale={aw}:{ah}:force_original_aspect_ratio=decrease,"
            f"pad={aw}:{ah}:(ow-iw)/2:{pad_y}:color=black@0"
        )
        # 蒙版必须与视频用完全相同的裁剪+对齐方式，否则抠像会错位
        filters.append(f"[1:v]{scale_filter}[avatar_scaled]")
        filters.append(f"[2:v]{crop_filter}"
                       f"scale={aw}:{ah}:force_original_aspect_ratio=decrease,"
                       f"pad={aw}:{ah}:(ow-iw)/2:{pad_y}:color=black[matte_scaled]")

    # Step 3: alphamerge — 用蒙版为数字人视频添加透明通道（含换页停顿尾部静帧延长）
    pause = max(0.0, min(3.0, float(slide_pause or 0.0)))
    if pause > 0.01:
        filters.append(f"[avatar_scaled][matte_scaled]alphamerge,tpad=stop_mode=clone:stop_duration={pause + 0.5:.3f}[fg]")
    else:
        filters.append("[avatar_scaled][matte_scaled]alphamerge[fg]")

    # 叠加位置：水平靠右；垂直按 valign 决定贴底还是居中
    # x = W - w - padding_x
    overlay_x = f"W-w-{px}"
    overlay_y = f"H-h-{py}" if valign == "bottom" else "(H-h)/2"

    if use_shadow:
        # Step 4: 生成阴影层
        # 复制前景 → 降低不透明度 → 黑色化 → 高斯模糊
        filters.append(
            f"[fg]split[fg_main][fg_shadow]"
        )
        filters.append(
            f"[fg_shadow]colorchannelmixer=aa={shadow_opacity},"
            f"colorize=hue=0:saturation=0:lightness=0,"
            f"boxblur={shadow_blur}:{shadow_blur}[shadow]"
        )

        # Step 5: 先叠加阴影（带偏移），再叠加前景
        shadow_x = f"W-w-{px - shadow_offset}"
        shadow_y = (f"H-h-{py}+{shadow_offset}" if valign == "bottom"
                    else f"(H-h)/2+{shadow_offset}")
        filters.append(
            f"[0:v][shadow]overlay={shadow_x}:{shadow_y}:format=auto[bg_shadow]"
        )
        filters.append(
            f"[bg_shadow][fg_main]overlay={overlay_x}:{overlay_y}:format=auto[vout]"
        )
    else:
        # 无阴影，直接叠加
        filters.append(
            f"[0:v][fg]overlay={overlay_x}:{overlay_y}:format=auto[vout]"
        )

    if pause > 0.01:
        filters.append(f"[3:a]apad=pad_dur={pause:.3f}[outa]")
    audio_map = "[outa]" if pause > 0.01 else "3:a"

    filter_complex = ";".join(filters)

    # ── 构建 FFmpeg 命令 ──
    cmd = [
        "ffmpeg", "-y",
    ]
    # 输入 0: 底层 (视频或循环图片)
    if base_video:
        cmd.extend(["-i", base_video])
    else:
        cmd.extend(["-loop", "1", "-i", ppt_image])
    # 输入 1: 数字人视频
    cmd.extend(["-i", avatar_video])
    # 输入 2: alpha 蒙版
    cmd.extend(["-i", alpha_matte])
    # 输入 3: 音频
    cmd.extend(["-i", audio_path])
    cmd.extend([
        # 滤镜
        "-filter_complex", filter_complex,
        # 映射输出
        "-map", "[vout]",
        "-map", audio_map,
        # 视频编码: NVIDIA 硬件加速
        "-c:v", "h264_nvenc",
        "-preset", "p4",
        "-b:v", "5M",
        "-pix_fmt", "yuv420p",
        # 音频编码
        "-c:a", "aac",
        "-b:a", "192k",
        # 时长跟随音频
        "-shortest",
        output_path,
    ])

    print(f"[DigitalHuman] 🔧 FFmpeg 命令: {' '.join(cmd[:8])}...")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
        )

        if result.returncode != 0:
            print(f"[DigitalHuman] ❌ FFmpeg 失败 (code={result.returncode})")
            print(f"[DigitalHuman] stderr: {result.stderr[-500:]}")
            raise RuntimeError(f"FFmpeg 合成失败: {result.stderr[-300:]}")

        elapsed = time.time() - t0
        file_size = os.path.getsize(output_path) if os.path.isfile(output_path) else 0
        print(f"[DigitalHuman] ✅ 合成完成: {output_path} ({file_size/1024/1024:.1f}MB, {elapsed:.1f}s)")
        return output_path

    except subprocess.TimeoutExpired:
        raise RuntimeError("FFmpeg 合成超时 (>300s)")
    except FileNotFoundError:
        raise RuntimeError("未找到 ffmpeg 可执行文件，请确保 FFmpeg 已安装并在 PATH 中")
