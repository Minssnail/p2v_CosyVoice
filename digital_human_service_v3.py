# -*- coding: utf-8 -*-
"""
数字人 GPU 服务 — EchoMimicV3 + RobustVideoMatting HTTP 封装
==============================================================

独立 Flask 服务，运行在 GPU 机器上，提供以下能力：
  1. 照片预处理（人脸检测、裁剪对齐）
  2. 数字人视频生成（EchoMimicV3 推理 — WanTransformer + wav2vec2）
  3. 视频抠像（RobustVideoMatting 生成 alpha 蒙版）
  4. GPU 显存自动管理（空闲超时自动卸载模型）

运行方式：
  conda activate echomimic_v3 && python digital_human_service_v3.py --port 9891 --gpu 0

与 V2 服务差异：
  - 使用 WanTransformerAudioMask3DModel + WanFunInpaintAudioPipeline
  - 音频特征提取使用 wav2vec2（不再使用 whisper）
  - 不需要姿态（pose）输入
  - 支持 text_prompt 参数
  - 分辨率 768×768，FPS=25
  - 长视频使用 sliding window（partial_video_length + overlap），不使用 FFmpeg concat
"""

import argparse
import os
import sys
import uuid
import time
import math
import shutil
import threading
import subprocess as sp
import traceback
from pathlib import Path

# 强制将标准输出设为 utf-8，解决 Windows 下 GBK 编码打印 emoji 报错
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

import torch
import numpy as np
import cv2
from flask import Flask, request, jsonify

# ─── EchoMimicV3 源码路径 ───
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ECHOMIMIC_V3_DIR = os.path.join(BASE_DIR, "third_party", "echomimic_v3")
if os.path.isdir(ECHOMIMIC_V3_DIR):
    sys.path.insert(0, ECHOMIMIC_V3_DIR)


# ================= ⚙️ 全局配置 =================

# 服务工作目录（存放上传文件和生成结果）
WORK_DIR = os.environ.get("DH_WORK_DIR", os.path.join(os.path.dirname(__file__), "data", "digital_human_v3"))

# V3 默认推理参数（来自 infer_preview.py Config 类）
V3_DEFAULTS = {
    "guidance_scale": 4.0,
    "audio_guidance_scale": 2.9,
    "num_inference_steps": 25,
    "negative_prompt": (
        "Gesture is bad. Gesture is unclear. Strange and twisted hands. Bad hands. "
        "Bad fingers. Unclear and blurry hands. 手部快速摆动, 手指频繁抽搐, 夸张手势, 重复机械性动作."
    ),
    "use_dynamic_cfg": True,
    "use_dynamic_acfg": True,
    "seed": 43,
    "audio_scale": 1.0,
    "neg_scale": 1.5,
    "neg_steps": 2,
    "partial_video_length": 45,
    "overlap_video_length": 8,
    "sample_size": [768, 768],
    "fps": 25,
    "shift": 5.0,
    "cfg_skip_ratio": 0,
    "use_un_ip_mask": False,
    "use_longvideo_cfg": False,
    "lora_weight": 1.0,
}


# ================= 🧠 GPU 模型管理器 =================

class GPUModelManager:
    """
    管理 EchoMimicV3 和 RobustVideoMatting 模型的生命周期。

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

        # Pipeline 及相关组件
        self.pipeline = None
        self.wav2vec_processor = None
        self.wav2vec_model = None
        self.vae = None

        # 状态跟踪
        self.last_used: float = 0
        self.is_generating: bool = False

        # 并发控制
        self._lock = threading.Lock()
        self._idle_timer = None

        # 设备与精度
        self._device = f"cuda:{gpu_id}"
        self._weight_dtype = torch.bfloat16

        print(f"[DH-V3-Service] 🧠 GPUModelManager 初始化: GPU={gpu_id}, 空闲超时={idle_timeout}s")

    def ensure_loaded(self):
        """
        确保模型已加载到 GPU 显存。如果尚未加载，则立即加载。
        加载后重置空闲计时器。
        """
        with self._lock:
            if self.echomimic_model is None:
                print("[DH-V3-Service] 🔄 正在加载模型到 GPU 显存...")
                self._load_models()
                print("[DH-V3-Service] ✅ 模型加载完成")
            self.last_used = time.time()
            self._reset_idle_timer()

    def _load_models(self):
        """加载 EchoMimicV3 和 RVM 模型到 GPU 显存"""
        device = self._device
        weight_dtype = self._weight_dtype

        # ── 检查 V3 模型目录 ──
        model_base = os.path.join(ECHOMIMIC_V3_DIR, "models", "Wan2.1-Fun-V1.1-1.3B-InP")
        transformer_weights = os.path.join(ECHOMIMIC_V3_DIR, "models", "transformer", "transformer", "diffusion_pytorch_model.safetensors")
        config_path = os.path.join(ECHOMIMIC_V3_DIR, "config", "config.yaml")
        wav2vec_dir = os.path.join(ECHOMIMIC_V3_DIR, "models", "wav2vec2-base-960h")

        if not os.path.isdir(model_base):
            print(f"[DH-V3-Service] ⚠️ EchoMimicV3 模型未找到: {model_base}")
            print(f"[DH-V3-Service] ⚠️ 请先按照 echomimic_v3 文档下载模型")
            self.echomimic_model = {"type": "mock"}
            self.pipeline = None
            self.rvm_model = {"type": "mock"}
            return

        try:
            from omegaconf import OmegaConf
            from diffusers import FlowMatchEulerDiscreteScheduler
            from transformers import AutoTokenizer, Wav2Vec2Model, Wav2Vec2Processor

            from src.wan_vae import AutoencoderKLWan
            from src.wan_image_encoder import CLIPModel
            from src.wan_text_encoder import WanT5EncoderModel
            from src.wan_transformer3d_audio import WanTransformerAudioMask3DModel
            from src.pipeline_wan_fun_inpaint_audio import WanFunInpaintAudioPipeline
            from src.utils import filter_kwargs

            # 加载配置
            cfg = OmegaConf.load(config_path)

            # 1. 加载 Transformer
            print(f"[DH-V3-Service] 加载 Transformer...")
            transformer_subpath = cfg['transformer_additional_kwargs'].get('transformer_subpath', 'transformer')
            transformer = WanTransformerAudioMask3DModel.from_pretrained(
                os.path.join(model_base, transformer_subpath),
                transformer_additional_kwargs=OmegaConf.to_container(cfg['transformer_additional_kwargs']),
                torch_dtype=weight_dtype,
            )

            # 加载自定义 transformer 权重
            if os.path.isfile(transformer_weights):
                print(f"[DH-V3-Service] 加载 Transformer 权重: {transformer_weights}")
                from safetensors.torch import load_file
                state_dict = load_file(transformer_weights)
                state_dict = state_dict.get("state_dict", state_dict) if isinstance(state_dict, dict) and "state_dict" in state_dict else state_dict
                missing, unexpected = transformer.load_state_dict(state_dict, strict=False)
                print(f"[DH-V3-Service]   Missing keys: {len(missing)}, Unexpected keys: {len(unexpected)}")

            # 2. 加载 VAE
            print(f"[DH-V3-Service] 加载 VAE...")
            vae_subpath = cfg['vae_kwargs'].get('vae_subpath', 'vae')
            self.vae = AutoencoderKLWan.from_pretrained(
                os.path.join(model_base, vae_subpath),
                additional_kwargs=OmegaConf.to_container(cfg['vae_kwargs']),
            ).to(weight_dtype)

            # 3. 加载 Tokenizer + Text Encoder
            print(f"[DH-V3-Service] 加载 Tokenizer + Text Encoder...")
            tokenizer_subpath = cfg['text_encoder_kwargs'].get('tokenizer_subpath', 'tokenizer')
            tokenizer = AutoTokenizer.from_pretrained(
                os.path.join(model_base, tokenizer_subpath),
            )

            text_encoder_subpath = cfg['text_encoder_kwargs'].get('text_encoder_subpath', 'text_encoder')
            text_encoder = WanT5EncoderModel.from_pretrained(
                os.path.join(model_base, text_encoder_subpath),
                additional_kwargs=OmegaConf.to_container(cfg['text_encoder_kwargs']),
                torch_dtype=weight_dtype,
            ).eval()

            # 4. 加载 CLIP Image Encoder
            print(f"[DH-V3-Service] 加载 CLIP Image Encoder...")
            image_encoder_subpath = cfg['image_encoder_kwargs'].get('image_encoder_subpath', 'image_encoder')
            clip_image_encoder = CLIPModel.from_pretrained(
                os.path.join(model_base, image_encoder_subpath),
            ).to(weight_dtype).eval()

            # 5. 构建 Scheduler
            print(f"[DH-V3-Service] 构建 Scheduler...")
            scheduler = FlowMatchEulerDiscreteScheduler(
                **filter_kwargs(FlowMatchEulerDiscreteScheduler, OmegaConf.to_container(cfg['scheduler_kwargs']))
            )

            # 6. 构建 Pipeline
            print(f"[DH-V3-Service] 构建 WanFunInpaintAudioPipeline...")
            self.pipeline = WanFunInpaintAudioPipeline(
                transformer=transformer,
                vae=self.vae,
                tokenizer=tokenizer,
                text_encoder=text_encoder,
                scheduler=scheduler,
                clip_image_encoder=clip_image_encoder,
            )
            self.pipeline.to(device=device)

            # 7. 加载 Wav2Vec2
            print(f"[DH-V3-Service] 加载 Wav2Vec2...")
            self.wav2vec_processor = Wav2Vec2Processor.from_pretrained(wav2vec_dir)
            self.wav2vec_model = Wav2Vec2Model.from_pretrained(wav2vec_dir).eval()
            self.wav2vec_model.requires_grad_(False)

            self.echomimic_model = self.pipeline
            print(f"[DH-V3-Service] ✅ EchoMimicV3 加载完成")

        except Exception as e:
            print(f"[DH-V3-Service] ❌ EchoMimicV3 加载失败: {e}")
            traceback.print_exc()
            self.echomimic_model = {"type": "mock"}
            self.pipeline = None

        # ── 加载 RobustVideoMatting ──
        try:
            rvm_path = os.path.join(BASE_DIR, "models", "rvm", "rvm_mobilenetv3.pth")
            if os.path.isfile(rvm_path):
                print(f"[DH-V3-Service] 加载 RVM: {rvm_path}")
                self.rvm_model = torch.jit.load(rvm_path).to(device).eval()
            else:
                print(f"[DH-V3-Service] 尝试通过 torch.hub 加载 RVM...")
                self.rvm_model = torch.hub.load(
                    "PeterL1n/RobustVideoMatting", "mobilenetv3"
                ).to(device).eval()
            print(f"[DH-V3-Service] ✅ RVM 加载完成")
        except Exception as e:
            print(f"[DH-V3-Service] ❌ RVM 加载失败: {e}")
            self.rvm_model = {"type": "mock"}

    def maybe_unload(self):
        """
        检查是否空闲超时，如果超时则卸载模型释放显存。
        由定时器回调触发。
        """
        with self._lock:
            if self.is_generating:
                # 正在生成中，不卸载，重新启动计时器
                print("[DH-V3-Service] ⏳ 正在生成中，跳过卸载检查")
                self._reset_idle_timer()
                return

            elapsed = time.time() - self.last_used
            if elapsed >= self.idle_timeout and self.echomimic_model is not None:
                print(f"[DH-V3-Service] 💤 模型空闲 {elapsed:.0f}s >= {self.idle_timeout}s，开始卸载...")
                self._unload_models()
                print("[DH-V3-Service] ✅ 模型已卸载，GPU 显存已释放")
            elif self.echomimic_model is not None:
                # 尚未超时，重新设置定时器
                self._reset_idle_timer()

    def _unload_models(self):
        """卸载模型并释放 GPU 显存"""
        if self.pipeline is not None:
            del self.pipeline
            self.pipeline = None
        if self.wav2vec_processor is not None:
            del self.wav2vec_processor
            self.wav2vec_processor = None
        if self.wav2vec_model is not None:
            del self.wav2vec_model
            self.wav2vec_model = None
        if self.vae is not None:
            del self.vae
            self.vae = None
        self.echomimic_model = None
        self.rvm_model = None
        torch.cuda.empty_cache()
        print(f"[DH-V3-Service] 💪 GPU 显存已释放 (torch.cuda.empty_cache)")

    def force_unload(self):
        """手动强制卸载模型（由 /api/unload 端点调用）"""
        with self._lock:
            if self.echomimic_model is not None:
                print("[DH-V3-Service] 🔧 手动卸载模型...")
                self._unload_models()
                return True
            else:
                print("[DH-V3-Service] ℹ️ 模型未加载，无需卸载")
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
    status["service"] = "EchoMimicV3 Digital Human Service"
    status["version"] = "3.0.0"
    status["uptime"] = time.time() - _start_time
    return jsonify(status)


# ─── 工具函数 ───

def _get_ext(filename: str) -> str:
    """提取文件扩展名（含点号），如 '.png'"""
    _, ext = os.path.splitext(filename)
    return ext.lower() if ext else ".bin"


def _center_crop_square(img, target_size):
    """先裁剪为正方形（取短边，人物居中），再缩放到目标尺寸"""
    from PIL import Image as PILImage
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    img = img.crop((left, top, left + side, top + side))
    return img.resize((target_size, target_size), PILImage.LANCZOS)


def _ensure_wav(audio_path: str, task_dir: str) -> str:
    """
    确保音频为 WAV 格式。如果不是，使用 ffmpeg 转换。
    返回 WAV 文件路径。
    """
    ext = os.path.splitext(audio_path)[1].lower()
    if ext == ".wav":
        return audio_path

    wav_path = os.path.join(task_dir, "input_audio_converted.wav")
    print(f"[DH-V3-Service] 🔄 转换音频 {ext} -> WAV: {wav_path}")
    cmd = [
        "ffmpeg", "-y", "-i", audio_path,
        "-ar", "16000", "-ac", "1",
        "-f", "wav", wav_path,
    ]
    result = sp.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"[DH-V3-Service] ⚠️ FFmpeg 转换失败: {result.stderr[-300:]}")
        raise RuntimeError(f"音频格式转换失败: {result.stderr[-200:]}")
    return wav_path


def _extract_audio_features(audio_path, processor, model):
    """使用 Wav2Vec2 提取音频特征"""
    import librosa
    sr = 16000
    audio_segment, sample_rate = librosa.load(audio_path, sr=sr)
    input_values = processor(audio_segment, sampling_rate=sample_rate, return_tensors="pt").input_values
    features = model(input_values).last_hidden_state
    return features.squeeze(0)


def _get_ip_mask(coords):
    """生成 IP mask 张量（来自 infer_preview.py）"""
    y1, y2, x1, x2, h, w = coords
    Y, X = torch.meshgrid(torch.arange(h), torch.arange(w), indexing='ij')
    mask = (Y.unsqueeze(-1) >= y1) & (Y.unsqueeze(-1) < y2) & (X.unsqueeze(-1) >= x1) & (X.unsqueeze(-1) < x2)
    mask = mask.reshape(-1)
    return mask.float()


def _get_sample_size(image, default_size):
    """根据输入图像尺寸计算采样尺寸（来自 infer_preview.py）"""
    width, height = image.size
    original_area = width * height
    default_area = default_size[0] * default_size[1]

    if default_area < original_area:
        ratio = math.sqrt(original_area / default_area)
        width = width / ratio // 16 * 16
        height = height / ratio // 16 * 16
    else:
        width = width // 16 * 16
        height = height // 16 * 16

    return int(height), int(width)


# ─── 数字人视频生成 ───

@app.route("/api/generate", methods=["POST"])
def api_generate():
    """
    POST /api/generate
    接收照片 + 音频，生成数字人视频和 alpha 蒙版。

    请求：multipart/form-data
      - photo: 形象照片文件
      - audio: 语音音频文件
      - text_prompt: 文本提示 (可选, form field)

    响应：JSON {
        task_id, avatar_video, alpha_matte,
        avatar_video_url, alpha_matte_url,
        duration_seconds, text_prompt, mock
    }
    """
    # ── 参数校验 ──
    if "photo" not in request.files:
        return jsonify({"error": "缺少 photo 文件字段"}), 400
    if "audio" not in request.files:
        return jsonify({"error": "缺少 audio 文件字段"}), 400

    text_prompt = request.form.get("text_prompt", "")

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

    print(f"[DH-V3-Service] 🎬 生成任务 {task_id}")
    print(f"[DH-V3-Service]   照片: {photo_path}")
    print(f"[DH-V3-Service]   音频: {audio_path}")
    if text_prompt:
        print(f"[DH-V3-Service]   提示: {text_prompt[:80]}...")

    t0 = time.time()

    # ── 确保模型已加载 ──
    if model_manager:
        model_manager.ensure_loaded()

    avatar_video_path = os.path.join(task_dir, "avatar_video.mp4")
    alpha_matte_path = os.path.join(task_dir, "alpha_matte.mp4")
    is_mock = False

    # ── EchoMimicV3 推理 ──
    if model_manager and model_manager.pipeline is not None and not isinstance(model_manager.echomimic_model, dict):
        model_manager.is_generating = True
        try:
            from PIL import Image
            from moviepy import VideoFileClip, AudioFileClip
            from src.utils import get_image_to_video_latent3, save_videos_grid

            # 尝试导入人脸检测（可能因 tensorflow/retinaface 版本问题失败）
            try:
                from src.face_detect import get_mask_coord
                _has_face_detect = True
            except (ImportError, ModuleNotFoundError) as e:
                print(f"[DH-V3-Service] ⚠️ 人脸检测模块不可用 ({e})，将使用全图 mask")
                _has_face_detect = False

            device = model_manager._device
            weight_dtype = model_manager._weight_dtype
            pipeline = model_manager.pipeline
            vae = model_manager.vae

            # 1. 确保音频为 WAV 格式
            wav_path = _ensure_wav(audio_path, task_dir)

            # 2. 加载参考图像并 center-crop 到 768x768
            ref_img = _center_crop_square(Image.open(photo_path).convert("RGB"), 768)

            # 临时保存裁剪后的图像（供人脸检测使用）
            cropped_photo_path = os.path.join(task_dir, "cropped_ref.png")
            ref_img.save(cropped_photo_path)

            # 3. 提取音频特征
            print(f"[DH-V3-Service] 提取 wav2vec2 音频特征...")
            audio_features = _extract_audio_features(
                wav_path, model_manager.wav2vec_processor, model_manager.wav2vec_model
            )
            audio_embeds = audio_features.unsqueeze(0).to(device=device, dtype=weight_dtype)

            # 4. 计算视频长度
            audio_clip = AudioFileClip(wav_path)
            audio_duration = audio_clip.duration
            fps = V3_DEFAULTS["fps"]
            video_length = int(audio_duration * fps)
            temporal_compression_ratio = vae.config.temporal_compression_ratio
            video_length = (
                int((video_length - 1) // temporal_compression_ratio * temporal_compression_ratio) + 1
                if video_length != 1 else 1
            )
            print(f"[DH-V3-Service] 音频时长: {audio_duration:.2f}s, 视频帧数: {video_length}, FPS: {fps}")

            # 5. 获取人脸 mask 坐标
            print(f"[DH-V3-Service] 检测人脸 mask 坐标...")
            mask_result = None
            if _has_face_detect:
                try:
                    mask_result = get_mask_coord(cropped_photo_path)
                except Exception as e:
                    print(f"[DH-V3-Service] ⚠️ 人脸检测失败 ({e})，使用全图 mask")
            if mask_result is None:
                print(f"[DH-V3-Service] 使用全图 mask")
                sample_height, sample_width = 768, 768
                # 全图 mask
                ip_mask = torch.ones(sample_height // 16 * sample_width // 16).unsqueeze(0)
                ip_mask = torch.cat([ip_mask] * 3).to(device=device, dtype=weight_dtype)
            else:
                y1, y2, x1, x2, h_, w_ = mask_result
                sample_height, sample_width = _get_sample_size(ref_img, V3_DEFAULTS["sample_size"])
                downratio = math.sqrt(sample_height * sample_width / h_ / w_)
                coords = (
                    y1 * downratio // 16, y2 * downratio // 16,
                    x1 * downratio // 16, x2 * downratio // 16,
                    sample_height // 16, sample_width // 16,
                )
                ip_mask = _get_ip_mask(coords).unsqueeze(0)
                ip_mask = torch.cat([ip_mask] * 3).to(device=device, dtype=weight_dtype)

            # 6. 推理参数
            partial_video_length_raw = V3_DEFAULTS["partial_video_length"]
            overlap_video_length = V3_DEFAULTS["overlap_video_length"]
            partial_video_length = (
                int((partial_video_length_raw - 1) // temporal_compression_ratio * temporal_compression_ratio) + 1
                if video_length != 1 else 1
            )

            generator = torch.Generator(device=device).manual_seed(V3_DEFAULTS["seed"])
            prompt = text_prompt if text_prompt else ""

            # 7. 获取 clip image（只需要一次）
            _, _, clip_image = get_image_to_video_latent3(
                ref_img, None,
                video_length=partial_video_length,
                sample_size=[sample_height, sample_width]
            )

            # 8. Sliding window 推理
            mix_ratio = torch.linspace(0, 1, steps=overlap_video_length).view(1, 1, -1, 1, 1)

            init_frames = 0
            last_frames = init_frames + partial_video_length
            new_sample = None
            current_ref_img = ref_img  # 用于滑动窗口的参考图像

            chunk_idx = 0
            total_chunks = max(1, math.ceil((video_length - overlap_video_length) / (partial_video_length - overlap_video_length))) if video_length > partial_video_length else 1
            print(f"[DH-V3-Service] 滑动窗口推理: 总帧数={video_length}, partial={partial_video_length}, overlap={overlap_video_length}, 预估段数={total_chunks}")

            while init_frames < video_length:
                chunk_idx += 1
                current_partial_length = partial_video_length

                if last_frames >= video_length:
                    current_partial_length = video_length - init_frames
                    current_partial_length = (
                        int((current_partial_length - 1) // temporal_compression_ratio * temporal_compression_ratio) + 1
                        if video_length != 1 else 1
                    )
                    if current_partial_length <= 0:
                        break

                print(f"[DH-V3-Service] 分段 {chunk_idx}: 帧 {init_frames}-{init_frames + current_partial_length} ({current_partial_length}帧)")

                # 构建输入视频张量
                input_video, input_video_mask, _ = get_image_to_video_latent3(
                    current_ref_img, None,
                    video_length=current_partial_length,
                    sample_size=[sample_height, sample_width]
                )

                # 切片音频特征
                partial_audio_embeds = audio_embeds[:, init_frames * 2: (init_frames + current_partial_length) * 2]

                # 清理显存碎片
                torch.cuda.empty_cache()

                # 调用 Pipeline
                sample = pipeline(
                    prompt,
                    num_frames=current_partial_length,
                    negative_prompt=V3_DEFAULTS["negative_prompt"],
                    audio_embeds=partial_audio_embeds,
                    audio_scale=V3_DEFAULTS["audio_scale"],
                    ip_mask=ip_mask,
                    use_un_ip_mask=V3_DEFAULTS["use_un_ip_mask"],
                    height=sample_height,
                    width=sample_width,
                    generator=generator,
                    neg_scale=V3_DEFAULTS["neg_scale"],
                    neg_steps=V3_DEFAULTS["neg_steps"],
                    use_dynamic_cfg=V3_DEFAULTS["use_dynamic_cfg"],
                    use_dynamic_acfg=V3_DEFAULTS["use_dynamic_acfg"],
                    guidance_scale=V3_DEFAULTS["guidance_scale"],
                    audio_guidance_scale=V3_DEFAULTS["audio_guidance_scale"],
                    num_inference_steps=V3_DEFAULTS["num_inference_steps"],
                    video=input_video,
                    mask_video=input_video_mask,
                    clip_image=clip_image,
                    cfg_skip_ratio=V3_DEFAULTS["cfg_skip_ratio"],
                    shift=V3_DEFAULTS["shift"],
                    use_longvideo_cfg=V3_DEFAULTS["use_longvideo_cfg"],
                    overlap_video_length=overlap_video_length,
                    partial_video_length=current_partial_length,
                ).videos

                # 滑动窗口拼接
                if init_frames != 0:
                    new_sample[:, :, -overlap_video_length:] = (
                        new_sample[:, :, -overlap_video_length:] * (1 - mix_ratio) +
                        sample[:, :, :overlap_video_length] * mix_ratio
                    )
                    new_sample = torch.cat([new_sample, sample[:, :, overlap_video_length:]], dim=2)
                    sample = new_sample
                else:
                    new_sample = sample

                if last_frames >= video_length:
                    break

                # 用最后几帧作为下一段的参考图像
                current_ref_img = [
                    Image.fromarray(
                        (sample[0, :, i].transpose(0, 1).transpose(1, 2) * 255).cpu().numpy().astype(np.uint8)
                    ) for i in range(-overlap_video_length, 0)
                ]

                init_frames += current_partial_length - overlap_video_length
                last_frames = init_frames + partial_video_length

                # 清理
                del input_video, input_video_mask, partial_audio_embeds
                torch.cuda.empty_cache()

            # 9. 保存视频
            print(f"[DH-V3-Service] 保存视频...")
            video_no_audio_path = os.path.join(task_dir, "avatar_video_noaudio.mp4")
            save_videos_grid(new_sample[:, :, :video_length], video_no_audio_path, fps=fps)

            # 10. 添加音频
            print(f"[DH-V3-Service] 添加音频轨道...")
            video_clip = VideoFileClip(video_no_audio_path)
            audio_clip_trimmed = audio_clip.subclipped(0, video_length / fps)
            video_clip = video_clip.with_audio(audio_clip_trimmed)
            video_clip.write_videofile(avatar_video_path, codec="libx264", audio_codec="aac", threads=2, logger=None)

            # 清理临时文件
            if os.path.exists(video_no_audio_path):
                os.remove(video_no_audio_path)

            # 清理张量
            del new_sample, sample, audio_embeds, ip_mask
            torch.cuda.empty_cache()

            print(f"[DH-V3-Service] ✅ EchoMimicV3 生成完成: {avatar_video_path}")

        except Exception as e:
            print(f"[DH-V3-Service] ❌ EchoMimicV3 推理失败: {e}")
            traceback.print_exc()
            Path(avatar_video_path).touch()
            is_mock = True
        finally:
            model_manager.is_generating = False
    else:
        print(f"[DH-V3-Service] ⚠️ EchoMimicV3 未加载，生成占位文件")
        Path(avatar_video_path).touch()
        is_mock = True

    # ── RobustVideoMatting 抠图 ──
    if model_manager and not isinstance(model_manager.rvm_model, dict) and os.path.getsize(avatar_video_path) > 0:
        try:
            print(f"[DH-V3-Service] 🎨 开始 RVM 视频抠图...")
            rvm = model_manager.rvm_model
            device = model_manager._device

            cap = cv2.VideoCapture(avatar_video_path)
            fps = cap.get(cv2.CAP_PROP_FPS) or 25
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
            print(f"[DH-V3-Service] ✅ RVM 抠图完成: {alpha_matte_path}")
        except Exception as e:
            print(f"[DH-V3-Service] ❌ RVM 抠图失败: {e}")
            Path(alpha_matte_path).touch()
            is_mock = True
    else:
        print(f"[DH-V3-Service] ⚠️ RVM 未加载或视频为空，跳过抠图")
        if not os.path.exists(alpha_matte_path):
            Path(alpha_matte_path).touch()
        is_mock = True

    elapsed = time.time() - t0
    print(f"[DH-V3-Service] {'Mock' if is_mock else '真实'}模式，总耗时: {elapsed:.1f}s")

    return jsonify({
        "task_id": task_id,
        "avatar_video": avatar_video_path,
        "alpha_matte": alpha_matte_path,
        "avatar_video_url": None,
        "alpha_matte_url": None,
        "duration_seconds": elapsed,
        "text_prompt": text_prompt,
        "mock": is_mock,
    })


# ─── 姿态列表（V3 不使用姿态，但保持 API 兼容） ───

@app.route("/api/poses", methods=["GET"])
def api_poses():
    """
    GET /api/poses
    V3 不使用姿态输入。返回空列表以保持 API 兼容。
    """
    return jsonify({
        "poses": {},
        "default": None,
        "note": "EchoMimicV3 不需要姿态输入，手势由模型自动生成",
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


# ================= 🚀 启动入口 =================

_start_time = time.time()


def main():
    global model_manager, _start_time

    parser = argparse.ArgumentParser(
        description="EchoMimicV3 数字人 GPU 服务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python digital_human_service_v3.py                      # 默认 GPU 0, 端口 9891
  python digital_human_service_v3.py --port 9892 --gpu 1  # GPU 1, 端口 9892
  python digital_human_service_v3.py --idle-timeout 600   # 空闲 10 分钟后卸载模型
        """,
    )
    parser.add_argument("--port", type=int, default=9891, help="服务端口号 (默认 9891)")
    parser.add_argument("--gpu", type=int, default=0, help="使用的 GPU 编号 (默认 0)")
    parser.add_argument("--idle-timeout", type=int, default=300, help="模型空闲超时秒数，超时后自动卸载 (默认 300)")
    parser.add_argument("--work-dir", type=str, default=None, help="工作目录路径 (默认 data/digital_human_v3)")
    args = parser.parse_args()

    # ── 设置 GPU ──
    os.environ["CUDA_VISIBLE_DEVICES"] = str(args.gpu)
    print(f"[DH-V3-Service] 🎮 CUDA_VISIBLE_DEVICES={args.gpu}")

    # ── 设置工作目录 ──
    global WORK_DIR
    if args.work_dir:
        WORK_DIR = args.work_dir
    _ensure_work_dirs()
    print(f"[DH-V3-Service] 📂 工作目录: {WORK_DIR}")

    # ── 初始化模型管理器 ──
    model_manager = GPUModelManager(idle_timeout=args.idle_timeout, gpu_id=args.gpu)

    # ── 启动服务 ──
    _start_time = time.time()

    print("=" * 56)
    print("  EchoMimicV3 Digital Human GPU Service")
    print(f"  Port:          {args.port}")
    print(f"  GPU:           {args.gpu}")
    print(f"  Idle Timeout:  {args.idle_timeout}s")
    print(f"  Work Dir:      {WORK_DIR}")
    print(f"  Resolution:    768x768")
    print(f"  FPS:           25")
    print(f"  Mode:          ✅ REAL (真实模型推理)")
    print("=" * 56)

    # 使用 waitress 生产级服务器
    try:
        from waitress import serve as waitress_serve
        print(f"[DH-V3-Service] 🚀 Waitress 服务器启动: http://0.0.0.0:{args.port}")
        waitress_serve(app, host="0.0.0.0", port=args.port)
    except ImportError:
        print("[DH-V3-Service] ⚠️ waitress 未安装，回退至 Flask 开发服务器")
        print("[DH-V3-Service]    建议安装: pip install waitress")
        app.run(host="0.0.0.0", port=args.port, debug=False)


if __name__ == "__main__":
    main()
