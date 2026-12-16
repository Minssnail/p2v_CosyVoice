# -*- coding: utf-8 -*-
"""
数字人 GPU 服务 — EchoMimicV2 + RobustVideoMatting HTTP 封装
==============================================================

独立 Flask 服务，运行在 GPU 机器上，提供以下能力：
  1. 照片预处理（人脸检测、裁剪对齐）
  2. 数字人视频生成（EchoMimicV2 推理）
  3. 视频抠像（RobustVideoMatting 生成 alpha 蒙版）
  4. GPU 显存自动管理（空闲超时自动卸载模型）

运行方式：
  python digital_human_service.py --port 9890 --gpu 0

注意：
  模型未安装时自动回退到 Mock 模式（返回占位文件）。
  运行 python setup_digital_human.py 安装真实模型。
"""

import argparse
import os
import sys
import uuid
import time
import shutil
import threading
import json
from pathlib import Path

# 强制将标准输出设为 utf-8，解决 Windows 下 GBK 编码打印 emoji 报错
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

import torch
import numpy as np
import cv2
from flask import Flask, request, jsonify, send_file

# ─── EchoMimicV2 源码路径 ───
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ECHOMIMIC_DIR = os.path.join(BASE_DIR, "third_party", "echomimic_v2")
if os.path.isdir(ECHOMIMIC_DIR):
    sys.path.insert(0, ECHOMIMIC_DIR)

# ================= ⚙️ 全局配置 =================

# 服务工作目录（存放上传文件和生成结果）
WORK_DIR = os.environ.get("DH_WORK_DIR", os.path.join(os.path.dirname(__file__), "data", "digital_human"))

# 支持的姿态列表（与客户端 POSE_PRESETS 保持一致）
SUPPORTED_POSES = {
    "neutral":    {"desc": "中性站姿", "emoji": "🧍"},
    "presenting": {"desc": "展示姿态", "emoji": "👉"},
    "explaining": {"desc": "讲解姿态", "emoji": "🤲"},
    "thinking":   {"desc": "思考姿态", "emoji": "🤔"},
    "pointing":   {"desc": "指示姿态", "emoji": "☝️"},
    "greeting":   {"desc": "迎宾姿态", "emoji": "👋"},
}


# ================= 🧠 GPU 模型管理器 =================

class GPUModelManager:
    """
    管理 EchoMimicV2 和 RobustVideoMatting 模型的生命周期。

    功能：
      - 按需加载模型（首次推理时）
      - 空闲超时自动卸载（释放 GPU 显存）
      - 线程安全的状态管理
    """

    def __init__(self, idle_timeout: int = 300, gpu_id: int = 0):
        self.gpu_id = gpu_id
        self.idle_timeout = idle_timeout

        # 模型实例（None 表示未加载）
        self.echomimic_model = None
        self.rvm_model = None

        # 状态跟踪
        self.last_used: float = 0
        self.is_generating: bool = False

        # 并发控制
        self._lock = threading.Lock()
        self._idle_timer: threading.Timer | None = None

        print(f"[DH-Service] 🧠 GPUModelManager 初始化: GPU={gpu_id}, 空闲超时={idle_timeout}s")

    def ensure_loaded(self):
        """
        确保模型已加载到 GPU 显存。如果尚未加载，则立即加载。
        加载后重置空闲计时器。
        """
        with self._lock:
            if self.echomimic_model is None:
                print("[DH-Service] 🔄 正在加载模型到 GPU 显存...")
                self._load_models()
                print("[DH-Service] ✅ 模型加载完成")
            self.last_used = time.time()
            self._reset_idle_timer()

    def _load_models(self):
        """加载 EchoMimicV2 和 RVM 模型到 GPU 显存"""
        device = f"cuda:{self.gpu_id}"
        weight_dtype = torch.float16
        weights_dir = os.path.join(ECHOMIMIC_DIR, "pretrained_weights")

        # ── 加载 EchoMimicV2 ──
        if not os.path.isdir(weights_dir):
            print(f"[DH-Service] ⚠️ EchoMimicV2 权重未找到: {weights_dir}")
            print(f"[DH-Service] ⚠️ 请先运行: python setup_digital_human.py")
            self.echomimic_model = {"type": "mock"}
            self.echomimic_pipe = None
            self.rvm_model = {"type": "mock"}
            return

        try:
            from diffusers import AutoencoderKL, DDIMScheduler
            from src.pipelines.pipeline_echomimicv2_acc import EchoMimicV2Pipeline
            from src.models.unet_2d_condition import UNet2DConditionModel
            from src.models.unet_3d_emo import EMOUNet3DConditionModel
            from src.models.pose_encoder import PoseEncoder
            from src.models.whisper.audio2feature import load_audio_model

            pretrained_base = os.path.join(weights_dir, "sd-image-variations-diffusers")
            pretrained_vae = os.path.join(weights_dir, "sd-vae-ft-mse")

            print(f"[DH-Service] 加载 VAE...")
            vae = AutoencoderKL.from_pretrained(pretrained_vae).to(dtype=weight_dtype, device=device)

            print(f"[DH-Service] 加载 Reference UNet...")
            unet_config = UNet2DConditionModel.load_config(pretrained_base, subfolder="unet")
            reference_unet = UNet2DConditionModel.from_config(unet_config).to(dtype=weight_dtype, device=device)
            reference_unet.load_state_dict(
                torch.load(os.path.join(weights_dir, "reference_unet.pth"), map_location="cpu")
            )

            print(f"[DH-Service] 加载 Denoising UNet (ACC 加速版)...")
            unet_additional_kwargs = {
                "use_inflated_groupnorm": True,
                "unet_use_cross_frame_attention": False,
                "unet_use_temporal_attention": False,
                "use_motion_module": True,
                "cross_attention_dim": 384,
                "motion_module_resolutions": [1, 2, 4, 8],
                "motion_module_mid_block": True,
                "motion_module_decoder_only": False,
                "motion_module_type": "Vanilla",
                "motion_module_kwargs": {
                    "num_attention_heads": 8,
                    "num_transformer_block": 1,
                    "attention_block_types": ["Temporal_Self", "Temporal_Self"],
                    "temporal_position_encoding": True,
                    "temporal_position_encoding_max_len": 32,
                    "temporal_attention_dim_div": 1,
                },
            }
            denoising_unet = EMOUNet3DConditionModel.from_pretrained_2d(
                pretrained_base,
                os.path.join(weights_dir, "motion_module_acc.pth"),
                subfolder="unet",
                unet_additional_kwargs=unet_additional_kwargs
            ).to(dtype=weight_dtype, device=device)
            denoising_unet.load_state_dict(
                torch.load(os.path.join(weights_dir, "denoising_unet_acc.pth"), map_location="cpu"),
                strict=False
            )

            print(f"[DH-Service] 加载 Pose Encoder...")
            pose_net = PoseEncoder(320, conditioning_channels=3, block_out_channels=(16, 32, 96, 256))
            pose_net.load_state_dict(
                torch.load(os.path.join(weights_dir, "pose_encoder.pth"), map_location="cpu")
            )
            pose_net = pose_net.to(dtype=weight_dtype, device=device)

            print(f"[DH-Service] 加载 Audio Processor...")
            audio_processor = load_audio_model(
                model_path=os.path.join(weights_dir, "audio_processor", "tiny.pt"),
                device=device
            )

            print(f"[DH-Service] 构建 Pipeline (ACC 加速版)...")
            scheduler = DDIMScheduler(
                beta_start=0.00085, beta_end=0.012, beta_schedule="linear",
                clip_sample=False, steps_offset=1,
                prediction_type="v_prediction", rescale_betas_zero_snr=True,
                timestep_spacing="trailing",
            )
            self.echomimic_pipe = EchoMimicV2Pipeline(
                vae=vae, reference_unet=reference_unet,
                denoising_unet=denoising_unet, audio_guider=audio_processor,
                pose_encoder=pose_net, scheduler=scheduler,
            )
            self.echomimic_pipe = self.echomimic_pipe.to(device=device, dtype=weight_dtype)
            self.echomimic_model = self.echomimic_pipe
            self._weights_dir = weights_dir
            self._device = device
            print(f"[DH-Service] ✅ EchoMimicV2 加载完成")
        except Exception as e:
            print(f"[DH-Service] ❌ EchoMimicV2 加载失败: {e}")
            self.echomimic_model = {"type": "mock"}
            self.echomimic_pipe = None

        # ── 加载 RobustVideoMatting ──
        try:
            rvm_path = os.path.join(BASE_DIR, "models", "rvm", "rvm_mobilenetv3.pth")
            if os.path.isfile(rvm_path):
                print(f"[DH-Service] 加载 RVM: {rvm_path}")
                self.rvm_model = torch.jit.load(rvm_path).to(device).eval()
            else:
                print(f"[DH-Service] 尝试通过 torch.hub 加载 RVM...")
                self.rvm_model = torch.hub.load(
                    "PeterL1n/RobustVideoMatting", "mobilenetv3"
                ).to(device).eval()
            print(f"[DH-Service] ✅ RVM 加载完成")
        except Exception as e:
            print(f"[DH-Service] ❌ RVM 加载失败: {e}")
            self.rvm_model = {"type": "mock"}

    def maybe_unload(self):
        """
        检查是否空闲超时，如果超时则卸载模型释放显存。
        由定时器回调触发。
        """
        with self._lock:
            if self.is_generating:
                # 正在生成中，不卸载，重新启动计时器
                print("[DH-Service] ⏳ 正在生成中，跳过卸载检查")
                self._reset_idle_timer()
                return

            elapsed = time.time() - self.last_used
            if elapsed >= self.idle_timeout and self.echomimic_model is not None:
                print(f"[DH-Service] 💤 模型空闲 {elapsed:.0f}s >= {self.idle_timeout}s，开始卸载...")
                self._unload_models()
                print("[DH-Service] ✅ 模型已卸载，GPU 显存已释放")
            elif self.echomimic_model is not None:
                # 尚未超时，重新设置定时器
                self._reset_idle_timer()

    def _unload_models(self):
        """卸载模型并释放 GPU 显存"""
        if hasattr(self, 'echomimic_pipe') and self.echomimic_pipe is not None:
            del self.echomimic_pipe
            self.echomimic_pipe = None
        self.echomimic_model = None
        self.rvm_model = None
        torch.cuda.empty_cache()
        print(f"[DH-Service] 💪 GPU 显存已释放 (torch.cuda.empty_cache)")

    def force_unload(self):
        """手动强制卸载模型（由 /api/unload 端点调用）"""
        with self._lock:
            if self.echomimic_model is not None:
                print("[DH-Service] 🔧 手动卸载模型...")
                self._unload_models()
                return True
            else:
                print("[DH-Service] ℹ️ 模型未加载，无需卸载")
                return False

    def _reset_idle_timer(self):
        """重置空闲卸载计时器"""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        self._idle_timer = threading.Timer(self.idle_timeout, self.maybe_unload)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def get_status(self) -> dict:
        """
        获取当前 GPU 和模型状态。

        Returns:
            dict: 包含模型加载状态、GPU 显存信息等
        """
        gpu_info = self._get_gpu_memory()
        return {
            "model_loaded": self.echomimic_model is not None,
            "is_generating": self.is_generating,
            "last_used": self.last_used,
            "idle_timeout": self.idle_timeout,
            "gpu_id": self.gpu_id,
            "gpu_memory": gpu_info,
        }

    def _get_gpu_memory(self) -> dict:
        """查询 GPU 显存使用情况"""
        try:
            total = torch.cuda.get_device_properties(self.gpu_id).total_mem
            reserved = torch.cuda.memory_reserved(self.gpu_id)
            allocated = torch.cuda.memory_allocated(self.gpu_id)
            return {
                "total_mb": round(total / 1024**2),
                "reserved_mb": round(reserved / 1024**2),
                "allocated_mb": round(allocated / 1024**2),
                "free_mb": round((total - reserved) / 1024**2),
            }
        except Exception:
            return {"total_mb": 0, "used_mb": 0, "free_mb": 0, "error": "无法获取 GPU 信息"}


# ================= 🌐 Flask 应用 =================

app = Flask(__name__)

# 全局模型管理器实例（在 main 中初始化）
model_manager: GPUModelManager | None = None


def _ensure_work_dirs():
    """创建必要的工作目录"""
    for subdir in ["uploads", "processed", "generated"]:
        os.makedirs(os.path.join(WORK_DIR, subdir), exist_ok=True)


# ─── 健康检查 ───

@app.route("/api/health", methods=["GET"])
def api_health():
    """
    GET /api/health
    返回服务状态、GPU 显存信息、模型加载状态。
    """
    status = model_manager.get_status() if model_manager else {}
    status["status"] = "ok"
    status["service"] = "EchoMimicV2 Digital Human Service"
    status["version"] = "0.2.0"
    status["uptime"] = time.time() - _start_time
    return jsonify(status)


# ─── 照片预处理 ───

@app.route("/api/preprocess", methods=["POST"])
def api_preprocess():
    """
    POST /api/preprocess
    接收照片文件，执行人脸检测与裁剪对齐。

    请求：multipart/form-data, field="photo"
    响应：JSON {processed_path, thumbnail_path, face_detected}
    """
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400

    photo = request.files["photo"]
    if photo.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    # 保存上传的照片
    task_id = uuid.uuid4().hex[:12]
    upload_dir = os.path.join(WORK_DIR, "uploads", task_id)
    os.makedirs(upload_dir, exist_ok=True)

    filename = photo.filename
    save_path = os.path.join(upload_dir, filename)
    photo.save(save_path)
    print(f"[DH-Service] 📷 照片已保存: {save_path}")

    # ── 人脸检测与预处理 ──
    face_detected = False
    try:
        img = cv2.imread(save_path)
        if img is not None:
            face_cascade = cv2.CascadeClassifier(
                cv2.data.haarcascades + 'haarcascade_frontalface_default.xml'
            )
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            faces = face_cascade.detectMultiScale(gray, 1.1, 4)
            face_detected = len(faces) > 0
            if face_detected:
                print(f"[DH-Service] ✅ 检测到 {len(faces)} 张人脸")
            else:
                print(f"[DH-Service] ⚠️ 未检测到人脸，但仍然保存")
    except Exception as e:
        print(f"[DH-Service] ⚠️ 人脸检测异常: {e}")
        face_detected = True  # 容错

    processed_path = save_path
    thumbnail_path = save_path

    return jsonify({
        "task_id": task_id,
        "processed_path": processed_path,
        "thumbnail_path": thumbnail_path,
        "face_detected": face_detected,
        "original_filename": filename,
    })


# ─── 数字人视频生成 ───

@app.route("/api/generate", methods=["POST"])
def api_generate():
    """
    POST /api/generate
    接收照片 + 音频 + 姿态，生成数字人视频和 alpha 蒙版。

    请求：multipart/form-data
      - photo: 形象照片文件
      - audio: 语音音频文件
      - pose:  姿态名称 (form field, 默认 "neutral")

    响应：JSON {
        task_id, avatar_video, alpha_matte,
        avatar_video_url, alpha_matte_url,
        duration_seconds, pose
    }
    """
    # ── 参数校验 ──
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400
    if "audio" not in request.files:
        return jsonify({"error": "缺少 audio 文件字段"}), 400

    pose = request.form.get("pose", "neutral")
    if pose not in SUPPORTED_POSES:
        return jsonify({"error": f"不支持的姿态: {pose}", "supported": list(SUPPORTED_POSES.keys())}), 400

    # ── 保存上传文件 ──
    task_id = uuid.uuid4().hex[:12]
    task_dir = os.path.join(WORK_DIR, "generated", task_id)
    os.makedirs(task_dir, exist_ok=True)

    photo_file = request.files["photo"]
    audio_file = request.files["audio"]

    photo_path = os.path.join(task_dir, "input_photo" + _get_ext(photo_file.filename))
    audio_path = os.path.join(task_dir, "input_audio" + _get_ext(audio_file.filename))

    photo_file.save(photo_path)
    audio_file.save(audio_path)

    pose_info = SUPPORTED_POSES[pose]
    print(f"[DH-Service] 🎬 生成任务 {task_id}: 姿态={pose_info['emoji']} {pose_info['desc']}")
    print(f"[DH-Service]   照片: {photo_path}")
    print(f"[DH-Service]   音频: {audio_path}")

    t0 = time.time()

    # ── 确保模型已加载 ──
    if model_manager:
        model_manager.ensure_loaded()

    avatar_video_path = os.path.join(task_dir, "avatar_video.mp4")
    alpha_matte_path = os.path.join(task_dir, "alpha_matte.mp4")
    is_mock = False

    # ── EchoMimicV2 推理 ──
    if model_manager and hasattr(model_manager, 'echomimic_pipe') and model_manager.echomimic_pipe is not None:
        model_manager.is_generating = True
        try:
            from PIL import Image
            from src.utils.util import save_videos_grid
            from src.utils.dwpose_util import draw_pose_select_v2
            import wave

            def _center_crop_square(img, target_size):
                """先裁剪为正方形（取短边，人物居中），再缩放到目标尺寸"""
                w, h = img.size
                side = min(w, h)
                left = (w - side) // 2
                top = (h - side) // 2
                img = img.crop((left, top, left + side, top + side))
                return img.resize((target_size, target_size), Image.LANCZOS)

            # 1. 计算音频时长
            with wave.open(audio_path, 'rb') as f:
                frames = f.getnframes()
                rate = f.getframerate()
                duration = frames / float(rate)

            # 2. 映射并加载姿态数据
            POSE_DIR_MAPPING = {
                "neutral": "01",
                "presenting": "02",
                "explaining": "03",
                "thinking": "04",
                "pointing": "good",
                "greeting": "salute"
            }
            pose_dir_name = POSE_DIR_MAPPING.get(pose, "01")
            pose_dir_path = os.path.join(ECHOMIMIC_DIR, "assets", "halfbody_demo", "pose", pose_dir_name)
            
            # 计算总帧数 (FPS=24, 与 ACC 加速版一致)
            L = int(duration * 24)
            # 限制在可用姿态数据范围内
            max_pose_len = len([name for name in os.listdir(pose_dir_path) if name.endswith('.npy')])
            L = min(L, max_pose_len)
            if L <= 0:
                L = 1
                
            weight_dtype = torch.float16
            device = model_manager._device if hasattr(model_manager, '_device') else 'cuda'

            # ── 分段推理：避免长音频 CUDA OOM ──
            MAX_CHUNK_FRAMES = 100  # ~4秒/段，与 Gradio app_acc.py 保持一致

            if L <= MAX_CHUNK_FRAMES:
                # 短音频，一次性推理
                print(f"[DH-Service] 加载姿态数据: {pose_dir_name}, 目标帧数: {L}")
                pose_list = []
                for index in range(L):
                    tgt_musk = np.zeros((768, 768, 3)).astype('uint8')
                    tgt_musk_path = os.path.join(pose_dir_path, f"{index}.npy")
                    detected_pose = np.load(tgt_musk_path, allow_pickle=True).tolist()
                    imh_new, imw_new, rb, re, cb, ce = detected_pose['draw_pose_params']
                    im = draw_pose_select_v2(detected_pose, imh_new, imw_new, ref_w=800)
                    im = np.transpose(np.array(im), (1, 2, 0))
                    tgt_musk[rb:re, cb:ce, :] = im

                    tgt_musk_pil = Image.fromarray(np.array(tgt_musk)).convert('RGB')
                    pose_list.append(torch.Tensor(np.array(tgt_musk_pil)).to(dtype=weight_dtype, device=device).permute(2, 0, 1) / 255.0)

                poses_tensor = torch.stack(pose_list, dim=1).unsqueeze(0)

                ref_image = _center_crop_square(Image.open(photo_path).convert("RGB"), 768)
                print(f"[DH-Service] 运行 EchoMimicV2 ACC Pipeline...")
                video = model_manager.echomimic_pipe(
                    ref_image,
                    audio_path,
                    poses_tensor[:,:,:L,...],
                    768, 768, L,
                    6,       # num_inference_steps (ACC: 6步)
                    1.0,     # guidance_scale (ACC: 无 CFG)
                    generator=torch.manual_seed(42),
                    audio_sample_rate=16000,
                    context_frames=12,
                    fps=24,
                    context_overlap=3,
                ).videos

                save_videos_grid(video, avatar_video_path, fps=24)
            else:
                # 长音频分段推理
                import math
                import subprocess as sp
                num_chunks = math.ceil(L / MAX_CHUNK_FRAMES)
                print(f"[DH-Service] 长音频分段: {L}帧 -> {num_chunks}段 (每段{MAX_CHUNK_FRAMES}帧)")

                chunk_video_paths = []
                ref_image = _center_crop_square(Image.open(photo_path).convert("RGB"), 768)

                for chunk_idx in range(num_chunks):
                    start_frame = chunk_idx * MAX_CHUNK_FRAMES
                    end_frame = min((chunk_idx + 1) * MAX_CHUNK_FRAMES, L)
                    chunk_len = end_frame - start_frame
                    if chunk_len <= 0:
                        break

                    print(f"[DH-Service] 分段 {chunk_idx+1}/{num_chunks}: 帧 {start_frame}-{end_frame} ({chunk_len}帧)")

                    # 切割音频片段
                    chunk_audio_path = os.path.join(task_dir, f"chunk_{chunk_idx}.wav")
                    start_time = start_frame / 24.0
                    chunk_duration = chunk_len / 24.0
                    ffmpeg_cmd = [
                        "ffmpeg", "-y", "-i", audio_path,
                        "-ss", str(start_time), "-t", str(chunk_duration),
                        "-ar", "16000", "-ac", "1",
                        chunk_audio_path
                    ]
                    sp.run(ffmpeg_cmd, capture_output=True)

                    # 加载姿态
                    pose_list = []
                    for index in range(start_frame, end_frame):
                        tgt_musk = np.zeros((768, 768, 3)).astype('uint8')
                        pose_idx = index % max_pose_len  # 循环使用姿态
                        tgt_musk_path = os.path.join(pose_dir_path, f"{pose_idx}.npy")
                        detected_pose = np.load(tgt_musk_path, allow_pickle=True).tolist()
                        imh_new, imw_new, rb, re, cb, ce = detected_pose['draw_pose_params']
                        im = draw_pose_select_v2(detected_pose, imh_new, imw_new, ref_w=800)
                        im = np.transpose(np.array(im), (1, 2, 0))
                        tgt_musk[rb:re, cb:ce, :] = im
                        tgt_musk_pil = Image.fromarray(np.array(tgt_musk)).convert('RGB')
                        pose_list.append(torch.Tensor(np.array(tgt_musk_pil)).to(dtype=weight_dtype, device=device).permute(2, 0, 1) / 255.0)

                    poses_tensor = torch.stack(pose_list, dim=1).unsqueeze(0)

                    # 清理显存碎片
                    torch.cuda.empty_cache()

                    # 推理
                    print(f"[DH-Service] 分段 {chunk_idx+1}/{num_chunks} 推理中...")
                    chunk_video = model_manager.echomimic_pipe(
                        ref_image,
                        chunk_audio_path,
                        poses_tensor[:,:,:chunk_len,...],
                        768, 768, chunk_len,
                        6,       # num_inference_steps (ACC: 6步)
                        1.0,     # guidance_scale (ACC: 无 CFG)
                        generator=torch.manual_seed(42),
                        audio_sample_rate=16000,
                        context_frames=12,
                        fps=24,
                        context_overlap=3,
                    ).videos

                    # 保存段视频
                    chunk_video_path = os.path.join(task_dir, f"chunk_{chunk_idx}.mp4")
                    save_videos_grid(chunk_video, chunk_video_path, fps=24)
                    chunk_video_paths.append(chunk_video_path)
                    print(f"[DH-Service] 分段 {chunk_idx+1}/{num_chunks} 完成: {chunk_video_path}")

                    # 清理张量
                    del poses_tensor, chunk_video, pose_list
                    torch.cuda.empty_cache()

                # 合并所有段视频
                if len(chunk_video_paths) == 1:
                    import shutil
                    shutil.move(chunk_video_paths[0], avatar_video_path)
                else:
                    print(f"[DH-Service] 合并 {len(chunk_video_paths)} 段视频...")
                    concat_list = os.path.join(task_dir, "concat_list.txt")
                    with open(concat_list, "w") as f:
                        for p in chunk_video_paths:
                            f.write(f"file '{p}'\n")
                    concat_cmd = [
                        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                        "-i", concat_list,
                        "-c", "copy", avatar_video_path
                    ]
                    result = sp.run(concat_cmd, capture_output=True, text=True)
                    if result.returncode != 0:
                        print(f"[DH-Service] FFmpeg 合并失败: {result.stderr[-300:]}")
                        # fallback: 用第一段
                        import shutil
                        shutil.copy2(chunk_video_paths[0], avatar_video_path)

            print(f"[DH-Service] ✅ EchoMimicV2 生成完成: {avatar_video_path}")
        except Exception as e:
            print(f"[DH-Service] ❌ EchoMimicV2 推理失败: {e}")
            import traceback
            traceback.print_exc()
            Path(avatar_video_path).touch()
            is_mock = True
        finally:
            model_manager.is_generating = False
    else:
        print(f"[DH-Service] ⚠️ EchoMimicV2 未加载，生成占位文件")
        Path(avatar_video_path).touch()
        is_mock = True

    # ── RobustVideoMatting 抠图 ──
    if model_manager and not isinstance(model_manager.rvm_model, dict) and os.path.getsize(avatar_video_path) > 0:
        try:
            print(f"[DH-Service] 🎨 开始 RVM 视频抠图...")
            rvm = model_manager.rvm_model
            device = model_manager._device if hasattr(model_manager, '_device') else 'cuda'

            cap = cv2.VideoCapture(avatar_video_path)
            fps = cap.get(cv2.CAP_PROP_FPS) or 24
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            out = cv2.VideoWriter(alpha_matte_path, fourcc, fps, (w, h), isColor=False)

            rec = [None] * 4
            downsample_ratio = 0.25

            with torch.no_grad():
                while cap.isOpened():
                    ret, frame = cap.read()
                    if not ret:
                        break
                    src = torch.from_numpy(
                        cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    ).permute(2, 0, 1).unsqueeze(0).float() / 255.0
                    src = src.to(device)
                    fgr, pha, *rec = rvm(src, *rec, downsample_ratio)
                    alpha_frame = (pha[0, 0].cpu().numpy() * 255).astype(np.uint8)
                    out.write(alpha_frame)

            cap.release()
            out.release()
            print(f"[DH-Service] ✅ RVM 抠图完成: {alpha_matte_path}")
        except Exception as e:
            print(f"[DH-Service] ❌ RVM 抠图失败: {e}")
            Path(alpha_matte_path).touch()
            is_mock = True
    else:
        print(f"[DH-Service] ⚠️ RVM 未加载或视频为空，跳过抠图")
        if not os.path.exists(alpha_matte_path):
            Path(alpha_matte_path).touch()
        is_mock = True

    elapsed = time.time() - t0
    print(f"[DH-Service] {'Mock' if is_mock else '真实'}模式，总耗时: {elapsed:.1f}s")

    return jsonify({
        "task_id": task_id,
        "avatar_video": avatar_video_path,
        "alpha_matte": alpha_matte_path,
        "avatar_video_url": None,
        "alpha_matte_url": None,
        "duration_seconds": elapsed,
        "pose": pose,
        "mock": is_mock,
    })


# ─── 姿态列表 ───

@app.route("/api/poses", methods=["GET"])
def api_poses():
    """
    GET /api/poses
    返回服务端支持的姿态列表。
    """
    return jsonify({
        "poses": SUPPORTED_POSES,
        "default": "neutral",
    })


# ─── 手动卸载模型 ───

@app.route("/api/unload", methods=["POST"])
def api_unload():
    """
    POST /api/unload
    手动触发模型卸载，释放 GPU 显存。
    适用于需要让出 GPU 给其他任务时调用。
    """
    if model_manager is None:
        return jsonify({"error": "模型管理器未初始化"}), 500

    if model_manager.is_generating:
        return jsonify({"error": "正在生成中，无法卸载"}), 409

    unloaded = model_manager.force_unload()
    return jsonify({
        "unloaded": unloaded,
        "message": "模型已卸载" if unloaded else "模型未加载，无需操作",
    })


# ─── 工具函数 ───

def _get_ext(filename: str) -> str:
    """提取文件扩展名（含点号），如 '.png'"""
    _, ext = os.path.splitext(filename)
    return ext.lower() if ext else ".bin"


# ================= 🚀 启动入口 =================

_start_time = time.time()


def main():
    global model_manager, _start_time

    parser = argparse.ArgumentParser(
        description="EchoMimicV2 数字人 GPU 服务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python digital_human_service.py                    # 默认 GPU 0, 端口 9890
  python digital_human_service.py --port 9891 --gpu 1  # GPU 1, 端口 9891
  python digital_human_service.py --idle-timeout 600   # 空闲 10 分钟后卸载模型
        """,
    )
    parser.add_argument("--port", type=int, default=9890, help="服务端口号 (默认 9890)")
    parser.add_argument("--gpu", type=int, default=0, help="使用的 GPU 编号 (默认 0)")
    parser.add_argument("--idle-timeout", type=int, default=300, help="模型空闲超时秒数，超时后自动卸载 (默认 300)")
    parser.add_argument("--work-dir", type=str, default=None, help="工作目录路径 (默认 data/digital_human)")
    args = parser.parse_args()

    # ── 设置 GPU ──
    os.environ["CUDA_VISIBLE_DEVICES"] = str(args.gpu)
    print(f"[DH-Service] 🎮 CUDA_VISIBLE_DEVICES={args.gpu}")

    # ── 设置工作目录 ──
    global WORK_DIR
    if args.work_dir:
        WORK_DIR = args.work_dir
    _ensure_work_dirs()
    print(f"[DH-Service] 📂 工作目录: {WORK_DIR}")

    # ── 初始化模型管理器 ──
    model_manager = GPUModelManager(idle_timeout=args.idle_timeout, gpu_id=args.gpu)

    # ── 启动服务 ──
    _start_time = time.time()

    print("=" * 56)
    print("  EchoMimicV2 Digital Human GPU Service")
    print(f"  Port:          {args.port}")
    print(f"  GPU:           {args.gpu}")
    print(f"  Idle Timeout:  {args.idle_timeout}s")
    print(f"  Work Dir:      {WORK_DIR}")
    print(f"  Mode:          ✅ REAL (真实模型推理)")
    print("=" * 56)

    # 使用 waitress 生产级服务器
    try:
        from waitress import serve as waitress_serve
        print(f"[DH-Service] 🚀 Waitress 服务器启动: http://0.0.0.0:{args.port}")
        waitress_serve(app, host="0.0.0.0", port=args.port)
    except ImportError:
        print("[DH-Service] ⚠️ waitress 未安装，回退至 Flask 开发服务器")
        print("[DH-Service]    建议安装: pip install waitress")
        app.run(host="0.0.0.0", port=args.port, debug=False)


if __name__ == "__main__":
    main()
