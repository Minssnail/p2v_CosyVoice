# -*- coding: utf-8 -*-
"""
本地 RobustVideoMatting (RVM) 视频人像抠像模块
==============================================

解决 HeyGen Photo Avatar 在 mp4 + 绿幕模式下保留原图白底/实景背景、
仅靠 FFmpeg colorkey 无法抠除人物背景的问题。

特点：
  1. 优先调用本机带 CUDA 的 Python 子进程（如 echomimic conda 环境）推理，
     任务结束后子进程退出即刻释放全部显存，不长期占用 GPU 资源；
  2. 若无 CUDA 环境，自动回退当前进程 CPU 推理；
  3. 对纯绿幕边带（#00FF00）与 RVM 人像 alpha 取交集，兼顾绿底与任意背景原图。

命令行用法：
    python -m heygen.rvm_matte <src_video> <out_video> <out_matte> [crop_bottom]
"""

import os
import sys
import time
import subprocess as sp

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")

# 优先用于 RVM GPU 推理的 Python 路径（子进程执行，跑完即释放显存）
_GPU_PYTHON_CANDIDATES = [
    os.environ.get("RVM_PYTHON", "").strip(),
    os.path.join(os.path.expanduser("~"), ".conda", "envs", "echomimic", "python.exe"),
    os.path.join(os.path.expanduser("~"), ".conda", "envs", "echomimic_v3", "python.exe"),
]

_RVM_WEIGHT_CANDIDATES = [
    os.path.join(ROOT_DIR, "models", "rvm", "rvm_mobilenetv3.pth"),
    os.path.join(ROOT_DIR, "models", "rvm", "rvm_mobilenetv3.pth.bak"),
]

_RVM_HUB_CANDIDATES = [
    os.path.join(os.path.expanduser("~"), ".cache", "torch", "hub", "PeterL1n_RobustVideoMatting_master"),
    os.path.join(ROOT_DIR, "third_party", "RobustVideoMatting"),
]


def find_rvm_weights() -> str | None:
    for p in _RVM_WEIGHT_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    return None


def find_rvm_hub_dir() -> str | None:
    for p in _RVM_HUB_CANDIDATES:
        if p and os.path.isdir(p) and os.path.isfile(os.path.join(p, "model", "__init__.py")):
            return p
    return None


def find_gpu_python() -> str | None:
    for p in _GPU_PYTHON_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    return None


def is_rvm_available() -> bool:
    return bool(find_rvm_weights() and find_rvm_hub_dir())


def _pick_encoder() -> str:
    try:
        r = sp.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True,
                   text=True, encoding="utf-8", errors="replace", timeout=20)
        if "h264_nvenc" in (r.stdout or ""):
            return "h264_nvenc"
    except Exception:
        pass
    return "libx264"


def _enc_args(encoder: str, bitrate: str = "4M", crf: int = 18) -> list[str]:
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", bitrate, "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p"]


def _probe_video(src: str) -> tuple[int, int, str]:
    out = sp.check_output([
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate",
        "-of", "csv=p=0", src
    ], text=True, timeout=30).strip()
    parts = out.splitlines()[0].split(",")
    return int(parts[0]), int(parts[1]), parts[2]


def run_rvm_inprocess(src: str, out_video: str, out_matte: str, *,
                      crop_bottom: int = 0) -> None:
    """在当前 Python 进程中运行 RVM 推理，产出 out_video 与 out_matte。"""
    import numpy as np
    import torch

    weights = find_rvm_weights()
    hub_dir = find_rvm_hub_dir()
    if not weights or not hub_dir:
        raise RuntimeError(f"缺少 RVM 模型或源码: weights={weights}, hub_dir={hub_dir}")

    if hub_dir not in sys.path:
        sys.path.insert(0, hub_dir)
    from model import MattingNetwork

    os.makedirs(os.path.dirname(out_video) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(out_matte) or ".", exist_ok=True)

    enc = _pick_encoder()
    W, H, fps_str = _probe_video(src)
    out_h = H - crop_bottom if crop_bottom > 0 else H
    if out_h % 2 != 0:
        out_h -= 1

    # 1. 生成彩色轨 out_video（保持与 out_matte 帧数/尺寸一致）
    vf_args = ["-vf", f"crop={W}:{out_h}:0:0"] if crop_bottom > 0 else []
    sp.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-y", "-i", src,
         *vf_args, *_enc_args(enc, bitrate="5M", crf=20), "-an", out_video],
        check=True, timeout=600
    )

    # 2. 加载 RVM 模型
    t0 = time.time()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = MattingNetwork("mobilenetv3").eval().to(device)
    state = torch.load(weights, map_location=device, weights_only=False)
    model.load_state_dict(state)
    print(f"[HeyGen-RVM] 模型已加载 ({device}, {time.time() - t0:.2f}s) | {W}x{out_h} @ {fps_str}")

    # 3. 流式解码 → RVM 逐帧抠像 → 流式编码 alpha_matte.mp4
    dec_cmd = [FFMPEG, "-hide_banner", "-v", "error", "-i", out_video,
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    enc_cmd = [FFMPEG, "-hide_banner", "-v", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{out_h}", "-r", fps_str,
               "-i", "-", *_enc_args(enc, bitrate="3M", crf=16), "-an", out_matte]

    dec = sp.Popen(dec_cmd, stdout=sp.PIPE)
    enc_proc = sp.Popen(enc_cmd, stdin=sp.PIPE)

    frame_bytes = W * out_h * 3
    rec = [None] * 4
    downsample_ratio = 0.25 if max(W, out_h) >= 1000 else 0.4
    frames = 0
    t_infer = time.time()

    try:
        with torch.inference_mode():
            while True:
                raw = dec.stdout.read(frame_bytes)
                if len(raw) < frame_bytes:
                    break
                arr = np.frombuffer(raw, dtype=np.uint8).reshape(out_h, W, 3)

                # 绿幕像素强置透明，避免绿底边带干扰
                r_ch = arr[:, :, 0].astype(np.int16)
                g_ch = arr[:, :, 1].astype(np.int16)
                b_ch = arr[:, :, 2].astype(np.int16)
                is_green = (g_ch > 180) & ((g_ch - r_ch) > 80) & ((g_ch - b_ch) > 80)

                src_t = (torch.from_numpy(arr.copy())
                         .permute(2, 0, 1).unsqueeze(0)
                         .float().div_(255.0).to(device))
                _, pha, *rec = model(src_t, *rec, downsample_ratio=downsample_ratio)
                alpha = (pha[0, 0].clamp(0, 1).cpu().numpy() * 255.0).astype(np.uint8)
                alpha[is_green] = 0
                enc_proc.stdin.write(alpha.tobytes())
                frames += 1
    finally:
        if dec.stdout:
            dec.stdout.close()
        dec.wait()
        if enc_proc.stdin:
            enc_proc.stdin.close()
        enc_proc.wait()

    if enc_proc.returncode != 0:
        raise RuntimeError(f"RVM 蒙版编码失败 (code={enc_proc.returncode})")

    elapsed = time.time() - t_infer
    print(f"[HeyGen-RVM] ✅ 抠像完成: {frames} 帧 / {elapsed:.1f}s ({frames / max(elapsed, 0.01):.1f} fps, {device})")


def run_rvm_matting(src: str, out_video: str, out_matte: str, *,
                    crop_bottom: int = 0, timeout: int = 600) -> None:
    """
    统一入口：优先用独立 GPU Python 子进程跑 RVM（跑完立即释放显存），
    不可用时回退到当前进程推理。
    """
    gpu_py = find_gpu_python()
    if gpu_py and os.path.normcase(gpu_py) != os.path.normcase(sys.executable):
        cmd = [gpu_py, "-u", "-m", "heygen.rvm_matte",
               os.path.abspath(src), os.path.abspath(out_video),
               os.path.abspath(out_matte), str(int(crop_bottom or 0))]
        r = sp.run(cmd, cwd=ROOT_DIR, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
        if r.stdout:
            for line in r.stdout.strip().splitlines():
                print(line)
        if r.returncode == 0 and os.path.isfile(out_matte) and os.path.isfile(out_video):
            return
        print(f"[HeyGen-RVM] ⚠️ GPU 子进程抠像失败 (code={r.returncode})，回退本地 CPU: "
              f"{(r.stderr or '')[-300:]}")

    run_rvm_inprocess(src, out_video, out_matte, crop_bottom=crop_bottom)


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("Usage: python -m heygen.rvm_matte <src> <out_video> <out_matte> [crop_bottom]")
        sys.exit(2)
    _src, _ov, _om = sys.argv[1], sys.argv[2], sys.argv[3]
    _cb = int(sys.argv[4]) if len(sys.argv) >= 5 else 0
    run_rvm_inprocess(_src, _ov, _om, crop_bottom=_cb)
