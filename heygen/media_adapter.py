# -*- coding: utf-8 -*-
"""
媒体适配器 — 云端产物 → 本地契约产物
=====================================

把 HeyGen 返回的单文件产物，拆成 digital_human.py::composite_pip() 需要的两个文件：

    avatar.webm (VP9 + alpha)   ──split──▶  avatar_video.mp4 + alpha_matte.mp4
    avatar_green.mp4 (绿幕)      ──chromakey──▶  同上

这样 composite_pip 的 alphamerge → 阴影 → overlay → h264_nvenc 链路一行都不用改。

⚠️ 头号坑：解码 webm 时必须显式 `-c:v libvpx-vp9`，否则 FFmpeg 可能选到不带 alpha 的
   解码器，蒙版会变成全白 —— 表现为成片里数字人是一个不透明方块。
   verify_matte() 专门检测这种情况。

命令行自检：
    python -m heygen.media_adapter verify  alpha_matte.mp4
    python -m heygen.media_adapter split   avatar.webm  out_dir
"""

import os
import shutil
import subprocess as sp

FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")

# 编码器探测结果缓存
_ENCODER_CACHE: dict[str, bool] = {}


class MediaError(RuntimeError):
    """FFmpeg / FFprobe 执行失败"""


# ================= 🔧 底层调用 =================

def run_ffmpeg(args: list[str], *, label: str = "ffmpeg", timeout: int = 300) -> str:
    """执行 FFmpeg（列表形式，不走 shell）。返回 stderr 文本，失败抛 MediaError。"""
    cmd = [FFMPEG, "-hide_banner", "-v", "error", "-y"] + args
    try:
        r = sp.run(cmd, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise MediaError(f"未找到 ffmpeg 可执行文件（FFMPEG_BIN={FFMPEG}），请确认已加入 PATH")
    except sp.TimeoutExpired:
        raise MediaError(f"{label} 超时 (>{timeout}s)")

    if r.returncode != 0:
        raise MediaError(f"{label} 失败 (code={r.returncode}): {(r.stderr or '')[-400:]}")
    return r.stderr or ""


def _run_ffmpeg_bytes(args: list[str], *, timeout: int = 60) -> bytes:
    """执行 FFmpeg 并把 stdout 作为二进制取回（用于抓原始像素）。"""
    cmd = [FFMPEG, "-hide_banner", "-v", "error"] + args
    try:
        r = sp.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise MediaError(f"未找到 ffmpeg 可执行文件（FFMPEG_BIN={FFMPEG}）")
    except sp.TimeoutExpired:
        raise MediaError(f"抓帧超时 (>{timeout}s)")
    if r.returncode != 0:
        return b""
    return r.stdout or b""


def _ffprobe(args: list[str], *, timeout: int = 30) -> str:
    cmd = [FFPROBE, "-hide_banner", "-v", "error"] + args
    try:
        r = sp.run(cmd, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise MediaError(f"未找到 ffprobe 可执行文件（FFPROBE_BIN={FFPROBE}）")
    except sp.TimeoutExpired:
        raise MediaError(f"ffprobe 超时 (>{timeout}s)")
    if r.returncode != 0:
        raise MediaError(f"ffprobe 失败: {(r.stderr or '')[-300:]}")
    return (r.stdout or "").strip()


# ================= 🔍 探测 =================

def estimate_speech_seconds(text: str, *, chars_per_second: float = 4.5,
                            min_seconds: float = 2.0) -> float:
    """
    从文本长度粗估语音时长（中文语速经验值 ~4-5 字/秒，含停顿）。

    仅用于脚本驱动模式（script+voice_id）在真正拿到云端渲染时长之前的
    预检（免费版 max_video_seconds 粗筛、付费版积分预估），不是精确值——
    真实时长以 provider.poll_video() 返回的 duration 为准。
    """
    n = len((text or "").strip())
    return max(min_seconds, n / chars_per_second)


def probe_duration(path: str) -> float:
    """媒体时长（秒）。取不到返回 0.0。"""
    out = _ffprobe(["-show_entries", "format=duration", "-of", "csv=p=0", path])
    try:
        return round(float(out.splitlines()[0]), 3)
    except (ValueError, IndexError):
        return 0.0


def probe_frame_count(path: str) -> int:
    """视频帧数（按 packet 计，够用于一致性比对）。"""
    out = _ffprobe([
        "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path,
    ])
    try:
        return int(out.splitlines()[0])
    except (ValueError, IndexError):
        return 0


_ALPHA_PIX_PREFIXES = ("yuva", "rgba", "bgra", "argb", "abgr", "ya8", "ya16", "gbrap")


def probe_stream_info(path: str) -> dict:
    """
    取首个视频流的 codec_name / pix_fmt / alpha_mode 标记。

    Returns:
        {"codec_name": "vp9", "pix_fmt": "yuv420p", "alpha_mode": "1"}
    """
    out = _ffprobe([
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,pix_fmt:stream_tags=alpha_mode",
        "-of", "default=noprint_wrappers=1", path,
    ])
    info = {}
    for line in out.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        info[k.strip().replace("TAG:", "")] = v.strip()
    return info


def probe_pix_fmt(path: str) -> str:
    """首个视频流的像素格式，如 yuv420p / yuva420p / rgba。"""
    return probe_stream_info(path).get("pix_fmt", "")


def has_alpha(path: str) -> bool:
    """
    判断文件是否真的带 alpha 通道。

    两条判据缺一不可：
      1. 像素格式本身带 alpha（yuva420p / rgba ...）—— 多数容器如此
      2. WebM 容器的 alpha_mode=1 标记 —— VP9 的 alpha 存在 BlockAdditional 里，
         此时 ffprobe 报的 pix_fmt 仍是 yuv420p，只看格式会漏判
    """
    info = probe_stream_info(path)
    pf = (info.get("pix_fmt") or "").lower()
    if pf.startswith(_ALPHA_PIX_PREFIXES):
        return True
    alpha_flag = info.get("alpha_mode") or info.get("ALPHA_MODE") or ""
    return str(alpha_flag).strip() == "1"


def alpha_transparent_ratio(path: str, *, sample_width: int = 160) -> float:
    """
    首帧中「真正透明」的像素占比（alpha <= 15）。

    ⚠️ 有 alpha 通道 ≠ 有抠像。很多 PNG 带 alpha 通道但整片不透明，
       此时 alphaextract 会得到全白蒙版。判断素材是否已抠像必须看这个比例，
       不能只看 has_alpha()。

    Returns:
        0.0 ~ 1.0；无法解码时返回 0.0
    """
    buf = _run_ffmpeg_bytes([
        "-i", path, "-vframes", "1",
        "-vf", f"format=yuva420p,alphaextract,scale={sample_width}:-2",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ])
    if not buf:
        return 0.0
    return sum(1 for b in buf if b <= 15) / len(buf)


def make_silhouette_mask(width: int, height: int, out_png: str) -> str:
    """
    生成一张「人形轮廓」灰度蒙版 PNG（头部椭圆 + 身体椭圆）。

    用于 MockProvider：当素材照片未抠像时，靠它造出非矩形的前景轮廓 ——
    这样一眼就能看出 alpha 到底有没有生效（矩形蒙版会掩盖 alpha 失效的问题）。
    """
    head = "pow((X-W/2)/(0.17*W),2)+pow((Y-0.20*H)/(0.14*H),2)"
    body = "pow((X-W/2)/(0.32*W),2)+pow((Y-0.74*H)/(0.36*H),2)"
    expr = f"if(gte(lte({head},1)+lte({body},1),1),255,0)"

    os.makedirs(os.path.dirname(out_png) or ".", exist_ok=True)
    run_ffmpeg(["-f", "lavfi", "-i", f"color=black:s={width}x{height}",
                "-vf", f"format=gray,geq=lum='{expr}'", "-vframes", "1", out_png],
               label="make_silhouette_mask", timeout=120)
    return out_png


def _has_encoder(name: str) -> bool:
    if name in _ENCODER_CACHE:
        return _ENCODER_CACHE[name]
    try:
        r = sp.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True,
                   text=True, encoding="utf-8", errors="replace", timeout=30)
        ok = name in (r.stdout or "")
    except Exception:
        ok = False
    _ENCODER_CACHE[name] = ok
    return ok


def pick_video_encoder(prefer_nvenc: bool = True) -> str:
    """优先 NVIDIA 硬编（与 composite_pip 一致），不可用则回落 libx264。"""
    if prefer_nvenc and _has_encoder("h264_nvenc"):
        return "h264_nvenc"
    if _has_encoder("libx264"):
        return "libx264"
    raise MediaError("既没有 h264_nvenc 也没有 libx264，无法编码输出")


def _enc_args(encoder: str, *, bitrate: str = "5M", crf: int = 20) -> list[str]:
    """按编码器给出对应的质量参数（nvenc 与 x264 的 preset 命名不通用）。"""
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", bitrate,
                "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-pix_fmt", "yuv420p"]


# ================= ✂️ 拆分 =================

def split_alpha_webm(src: str, out_video: str, out_matte: str, *,
                     crop_bottom: int = 0, encoder: str | None = None,
                     timeout: int = 600) -> dict:
    """
    从带 alpha 的 webm 拆出「彩色轨 + 灰度蒙版」两个 mp4。

    Args:
        src:         HeyGen 返回的 avatar.webm (VP9 + alpha)
        out_video:   输出彩色轨（alpha 区域填黑）
        out_matte:   输出灰度蒙版
        crop_bottom: 先从底部裁掉的像素数（免费版去水印用）
        encoder:     指定编码器，默认自动选

    Returns:
        {"avatar_video", "alpha_matte", "duration_seconds", "frames", "mode"}
    """
    if not os.path.isfile(src):
        raise MediaError(f"源文件不存在: {src}")

    enc = encoder or pick_video_encoder()
    pre = f"crop=iw:ih-{crop_bottom}:0:0," if crop_bottom > 0 else ""
    fc = (f"[0:v]{pre}format=yuva420p,split[a][b];"
          f"[a]alphaextract[m];"
          f"[b]format=yuv420p[c]")

    os.makedirs(os.path.dirname(out_video) or ".", exist_ok=True)
    run_ffmpeg(
        # ⚠️ -c:v libvpx-vp9 必须在 -i 之前，且不可省略，否则 alpha 会被丢弃
        ["-c:v", "libvpx-vp9", "-i", src, "-filter_complex", fc,
         "-map", "[c]", *_enc_args(enc, bitrate="5M", crf=20), "-an", out_video,
         "-map", "[m]", *_enc_args(enc, bitrate="3M", crf=16), "-an", out_matte],
        label="split_alpha_webm", timeout=timeout,
    )
    return _pair_result(out_video, out_matte, "split")


def split_chromakey(src: str, out_video: str, out_matte: str, *,
                    key_color: str = "0x00FF00", similarity: float = 0.30,
                    blend: float = 0.15, crop_bottom: int = 0,
                    encoder: str | None = None, timeout: int = 600) -> dict:
    """
    绿幕兜底路径：免费版拿不到 webm(alpha) 时，请求绿底 mp4 再本地抠像。

    ⚠️ colorkey 只吃掉纯色背景，**水印不是绿色，不会被去掉**。
       免费版务必配合 crop_bottom 先裁掉水印边带。

    Args:
        similarity: 容差，肤色偏绿时调小（0.20~0.40）
        blend:      边缘羽化（0.05~0.25）
    """
    if not os.path.isfile(src):
        raise MediaError(f"源文件不存在: {src}")

    enc = encoder or pick_video_encoder()
    pre = f"crop=iw:ih-{crop_bottom}:0:0," if crop_bottom > 0 else ""
    fc = (f"[0:v]{pre}colorkey={key_color}:{similarity}:{blend},"
          f"format=yuva420p,split[a][b];"
          f"[a]alphaextract[m];"
          f"[b]format=yuv420p[c]")

    os.makedirs(os.path.dirname(out_video) or ".", exist_ok=True)
    run_ffmpeg(
        ["-i", src, "-filter_complex", fc,
         "-map", "[c]", *_enc_args(enc, bitrate="5M", crf=20), "-an", out_video,
         "-map", "[m]", *_enc_args(enc, bitrate="3M", crf=16), "-an", out_matte],
        label="split_chromakey", timeout=timeout,
    )
    return _pair_result(out_video, out_matte, "chromakey")


def split_rvm(src: str, out_video: str, out_matte: str, *,
              crop_bottom: int = 0, timeout: int = 600) -> dict:
    """
    本地 RobustVideoMatting (RVM) 人像抠像路径：
    不依赖原图是否透明或纯绿底，直接逐帧抠出精准人物 alpha 蒙版。
    """
    if not os.path.isfile(src):
        raise MediaError(f"源文件不存在: {src}")
    from heygen.rvm_matte import run_rvm_matting
    try:
        run_rvm_matting(src, out_video, out_matte,
                        crop_bottom=crop_bottom, timeout=timeout)
    except Exception as e:
        raise MediaError(f"split_rvm 失败: {e}")
    return _pair_result(out_video, out_matte, "rvm")


def _matte_has_rectangular_background(matte_path: str, *, sample_width: int = 160) -> bool:
    """
    检测绿幕抠像后的蒙版是否仍残留整块矩形背景（典型症状：用户上传白底方图，
    HeyGen 仅在上下留绿边，chromakey 只抠掉上下绿边，中间整行左右满宽全白）。
    """
    if not os.path.isfile(matte_path):
        return False
    buf = _run_ffmpeg_bytes([
        "-i", matte_path, "-vframes", "1",
        "-vf", f"scale={sample_width}:-2",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ])
    if not buf or len(buf) < sample_width * 20:
        return False
    h = len(buf) // sample_width
    # 检查中部 30%~70% 行的最左/最右边缘像素：正常人物抠像左右两边缘应为纯黑（背景），
    # 若左右边缘大片都是纯白（>=240），说明存在未抠除的矩形底色
    edge_white = 0
    edge_total = 0
    for y in range(int(h * 0.30), int(h * 0.70)):
        row_off = y * sample_width
        for x in (0, 1, 2, sample_width - 3, sample_width - 2, sample_width - 1):
            edge_total += 1
            if buf[row_off + x] >= 240:
                edge_white += 1
    return edge_total > 0 and (edge_white / edge_total) > 0.75


def _pair_result(out_video: str, out_matte: str, mode: str) -> dict:
    return {
        "avatar_video": out_video,
        "alpha_matte": out_matte,
        "duration_seconds": probe_duration(out_video),
        "frames": probe_frame_count(out_video),
        "mode": mode,
    }


def to_matted_pair(src: str, out_dir: str, *, mode: str = "auto",
                   crop_bottom: int = 0, key_color: str = "0x00FF00",
                   similarity: float = 0.30, blend: float = 0.15,
                   encoder: str | None = None, verify: bool = True) -> dict:
    """
    统一入口：把任意云端产物转成 composite_pip 要的两个文件。

    Args:
        mode: "auto"      按源文件是否带 alpha 自动选择
              "split"     强制走 webm alpha 拆分
              "chromakey" 强制走绿幕抠像
              "passthrough" 不拆分，原样返回（需上层自行改造合成链路）
        verify: 是否对蒙版做质量自检（强烈建议开启）

    Returns:
        {"avatar_video", "alpha_matte", "duration_seconds", "frames",
         "mode", "matte_check": {...}}
    """
    os.makedirs(out_dir, exist_ok=True)
    out_video = os.path.join(out_dir, "avatar_video.mp4")
    out_matte = os.path.join(out_dir, "alpha_matte.mp4")

    if mode == "passthrough":
        dst = os.path.join(out_dir, os.path.basename(src))
        if os.path.abspath(dst) != os.path.abspath(src):
            shutil.copyfile(src, dst)
        return {"avatar_video": dst, "alpha_matte": None,
                "duration_seconds": probe_duration(dst),
                "frames": probe_frame_count(dst), "mode": "passthrough"}

    if mode == "auto":
        mode = "split" if has_alpha(src) else "chromakey"
        print(f"[HeyGen-Media] 🔎 自动判定抠像模式: {mode} (pix_fmt={probe_pix_fmt(src)})")

    if mode == "split":
        result = split_alpha_webm(src, out_video, out_matte,
                                  crop_bottom=crop_bottom, encoder=encoder)
    elif mode == "chromakey":
        result = split_chromakey(src, out_video, out_matte, key_color=key_color,
                                 similarity=similarity, blend=blend,
                                 crop_bottom=crop_bottom, encoder=encoder)
        # 若绿幕抠像后仍残留矩形背景（如白底照片），自动回退本地 RVM 二次人像抠像
        if _matte_has_rectangular_background(out_matte):
            try:
                from heygen.rvm_matte import is_rvm_available
                if is_rvm_available():
                    print("[HeyGen-Media] ⚠️ 检测到绿幕蒙版残留矩形背景（原图可能含白底），自动切换 RVM 人像抠像...")
                    result = split_rvm(src, out_video, out_matte, crop_bottom=crop_bottom)
            except Exception as e:
                print(f"[HeyGen-Media] ⚠️ RVM 自动回退失败，保留绿幕蒙版: {e}")
    elif mode == "rvm":
        result = split_rvm(src, out_video, out_matte, crop_bottom=crop_bottom)
    else:
        raise MediaError(f"未知 matte_mode: {mode}")

    if verify:
        check = verify_matte(out_matte)
        result["matte_check"] = check
        icon = "✅" if check["ok"] else "❌"
        print(f"[HeyGen-Media] {icon} 蒙版自检: {check['reason']} "
              f"(mean={check['mean']:.1f}, 前景占比={check['white_ratio']:.1%})")

    print(f"[HeyGen-Media] ✂️ 拆分完成 [{result['mode']}]: "
          f"{result['duration_seconds']:.2f}s / {result['frames']} 帧")
    return result


# ================= 🩺 质量自检 =================

def verify_matte(matte_path: str, *, sample_width: int = 160) -> dict:
    """
    抽取蒙版首帧做灰度统计，判断是否为合理的「人形白 + 背景黑」。

    这是 R1（VP9 alpha 丢失）的自动化检测点：alpha 被丢弃时蒙版会整片全白。

    Returns:
        {"ok": bool, "reason": str, "mean": float,
         "white_ratio": float, "black_ratio": float, "pixels": int}
    """
    fail = {"ok": False, "mean": 0.0, "white_ratio": 0.0,
            "black_ratio": 0.0, "pixels": 0}

    if not os.path.isfile(matte_path):
        return {**fail, "reason": f"蒙版文件不存在: {matte_path}"}

    buf = _run_ffmpeg_bytes([
        "-i", matte_path, "-vframes", "1",
        "-vf", f"scale={sample_width}:-2",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ])
    n = len(buf)
    if n == 0:
        return {**fail, "reason": "无法解码蒙版首帧"}

    total = 0
    white = 0
    black = 0
    for b in buf:
        total += b
        if b >= 240:
            white += 1
        elif b <= 15:
            black += 1

    mean = total / n
    wr = white / n
    br = black / n
    stat = {"mean": mean, "white_ratio": wr, "black_ratio": br, "pixels": n}

    if wr > 0.98:
        return {**stat, "ok": False,
                "reason": "蒙版几乎全白 —— alpha 通道很可能已丢失，"
                          "检查解码是否漏了 -c:v libvpx-vp9（见 R1）"}
    if br > 0.98:
        return {**stat, "ok": False, "reason": "蒙版几乎全黑 —— 前景被完全抠掉"}
    if wr < 0.02:
        return {**stat, "ok": False,
                "reason": f"前景占比过小 ({wr:.1%}) —— 抠像容差可能过大"}
    if br < 0.02:
        return {**stat, "ok": False,
                "reason": f"背景占比过小 ({br:.1%}) —— 背景没被抠干净"}
    return {**stat, "ok": True, "reason": "人形白 + 背景黑，形态正常"}


def verify_pair(avatar_video: str, alpha_matte: str, *,
                max_frame_diff: int = 1, max_duration_diff: float = 0.1) -> dict:
    """
    校验彩色轨与蒙版是否配套（帧数、时长一致），对应测试项 T-04。
    """
    vf, mf = probe_frame_count(avatar_video), probe_frame_count(alpha_matte)
    vd, md = probe_duration(avatar_video), probe_duration(alpha_matte)
    problems = []
    if abs(vf - mf) > max_frame_diff:
        problems.append(f"帧数不一致: 视频 {vf} vs 蒙版 {mf}")
    if abs(vd - md) > max_duration_diff:
        problems.append(f"时长不一致: 视频 {vd:.2f}s vs 蒙版 {md:.2f}s")
    return {
        "ok": not problems,
        "reason": "；".join(problems) if problems else "帧数与时长一致",
        "video_frames": vf, "matte_frames": mf,
        "video_duration": vd, "matte_duration": md,
    }


# ================= 🖼️ 辅助 =================

def extract_first_frame(src: str, out_png: str) -> str:
    """抽首帧存 PNG，供人工目检蒙版形态。"""
    os.makedirs(os.path.dirname(out_png) or ".", exist_ok=True)
    run_ffmpeg(["-i", src, "-vframes", "1", out_png],
               label="extract_first_frame", timeout=60)
    return out_png


def crop_bottom_band(src: str, dst: str, pixels: int,
                     encoder: str | None = None) -> str:
    """
    裁掉底部若干像素（免费版去水印）。仅在无法用 filter 一步到位时单独调用；
    split_* 系列已内置 crop_bottom 参数，优先用那个，可少一次转码。
    """
    enc = encoder or pick_video_encoder()
    run_ffmpeg(["-i", src, "-vf", f"crop=iw:ih-{pixels}:0:0",
                *_enc_args(enc), dst], label="crop_bottom_band")
    return dst


# ================= 🖥️ 命令行自检 =================

if __name__ == "__main__":
    import sys

    argv = sys.argv[1:]
    if not argv:
        print(__doc__)
        sys.exit(0)

    action = argv[0]
    if action == "verify" and len(argv) >= 2:
        res = verify_matte(argv[1])
        print(f"{'✅' if res['ok'] else '❌'} {res['reason']}")
        print(f"   mean={res['mean']:.1f}  前景={res['white_ratio']:.1%}  "
              f"背景={res['black_ratio']:.1%}  采样={res['pixels']} px")
        sys.exit(0 if res["ok"] else 1)

    elif action == "split" and len(argv) >= 3:
        out = to_matted_pair(argv[1], argv[2],
                             mode=argv[3] if len(argv) > 3 else "auto")
        print(f"avatar_video = {out['avatar_video']}")
        print(f"alpha_matte  = {out['alpha_matte']}")
        pair = verify_pair(out["avatar_video"], out["alpha_matte"])
        print(f"{'✅' if pair['ok'] else '❌'} {pair['reason']}")
        sys.exit(0 if pair["ok"] and out.get("matte_check", {}).get("ok", True) else 1)

    else:
        print(__doc__)
        sys.exit(2)
