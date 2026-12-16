# -*- coding: utf-8 -*-
"""
MockProvider — 本地伪造 HeyGen 产物（零配额）
==============================================

免费账号只有约 3 条视频配额，不可能拿来反复联调。本 Provider 用 FFmpeg 在本地
合成一段「带 alpha 的 webm」或「绿幕 mp4」，让 9892 之后的所有环节都能真实执行：

    拆分 alpha → 下载 → 合成 PiP → 降级 → 并发闸门 → 配额账本

刻意保留真实链路的特征：异步延迟、容器格式、时长由真实音频驱动、故障可注入。

✅ 能验证：alpha 拆分、composite_pip 叠加、时长对齐、状态机、降级链路、契约一致性
❌ 不能验证：真实抠像边缘质量、口型同步、云端参数校验、水印位置、计费准确性

命令行自测（不需要起 Flask 服务）：
    python -m heygen.provider_mock test/digital_Mins_579.png test/mins5sec.wav out_dir
"""

import os
import time
import uuid
import shutil
import random
import hashlib
import threading

from .provider_base import HeyGenProvider, HeyGenError
from . import media_adapter as media

# 分辨率短边 → 画布尺寸
_SHORT_EDGE = {"720p": 720, "1080p": 1080, "4k": 2160}


class MockProvider(HeyGenProvider):
    """
    本地伪造实现。所有方法签名与 McpProvider / RestProvider 完全一致。

    config 可用键：
        mock_latency               伪造的云端排队秒数（默认 8）
        mock_fail_rate             随机失败率 0.0~1.0，用于验证 502 降级
        mock_force_401             恒定抛 401，用于验证 token 失效分支
        mock_force_quota_exhausted 恒定抛 402，用于验证配额熔断分支
        mock_seed                  随机种子，便于复现
        mock_bob_pixels            上下浮动幅度(px)，让帧内容随时间变化（默认 8）
        work_dir                   工作目录
        plan_tier                  影响 watermarked 标记
    """

    name = "mock"

    def __init__(self, config: dict | None = None):
        cfg = config or {}
        self.cfg = cfg
        self.latency = float(cfg.get("mock_latency", 8))
        self.fail_rate = float(cfg.get("mock_fail_rate", 0.0))
        self.force_401 = bool(cfg.get("mock_force_401", False))
        self.force_quota = bool(cfg.get("mock_force_quota_exhausted", False))
        self.bob = int(cfg.get("mock_bob_pixels", 8))
        self.plan_tier = cfg.get("plan_tier", "free")

        work_dir = cfg.get("work_dir") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "heygen_work")
        self.work_dir = os.path.join(work_dir, "mock")
        os.makedirs(self.work_dir, exist_ok=True)

        self._rand = random.Random(cfg.get("mock_seed"))
        self._lock = threading.Lock()
        self._assets: dict[str, str] = {}   # asset_id  → 本地路径
        self._avatars: dict[str, str] = {}  # avatar_id → 照片路径
        self._voices: dict[str, str] = {}   # voice_id  → 声音名称
        self._jobs: dict[str, dict] = {}    # video_id  → 任务状态

        print(f"[HeyGen-Mock] 🧪 MockProvider 就绪 | 延迟={self.latency}s "
              f"失败率={self.fail_rate} 工作目录={self.work_dir}")
        if self.force_401 or self.force_quota or self.fail_rate > 0:
            print(f"[HeyGen-Mock] ⚠️ 故障注入已开启: "
                  f"401={self.force_401} quota={self.force_quota} fail_rate={self.fail_rate}")

    # ================= 📊 状态 =================

    def health(self) -> dict:
        return {
            "status": "ok",
            "provider": "mock",
            "cloud_reachable": True,
            "plan_tier": self.plan_tier,
            "note": "本地伪造产物，不消耗任何配额；抠像边缘/口型同步不具参考价值",
            "active_jobs": len(self._jobs),
        }

    def get_balance(self) -> dict:
        return {"unit": "credits", "remaining": 9999.0,
                "plan_tier": self.plan_tier, "mock": True}

    # ================= 🧍 形象 =================

    def ensure_avatar(self, photo_path: str, name: str) -> dict:
        if not os.path.isfile(photo_path):
            raise HeyGenError(f"照片文件不存在: {photo_path}",
                              status=400, code="photo_not_found")

        preset = self.cfg.get("preset_avatar_id")
        digest = _sha256_file(photo_path)[:12]
        avatar_id = preset or f"mock_avatar_{digest}"

        with self._lock:
            first_seen = avatar_id not in self._avatars
            self._avatars[avatar_id] = photo_path

        if first_seen:
            print(f"[HeyGen-Mock] 🧍 形象登记: {name} → {avatar_id} "
                  f"({'preset' if preset else 'sha256'})")
        return {
            "avatar_id": avatar_id,
            "supported_api_engines": ["avatar_iii", "avatar_iv", "avatar_v"],
            "matting_supported": True,
            "source": "preset" if preset else ("created" if first_seen else "cache"),
        }

    def get_avatar_look(self, avatar_id: str) -> dict:
        # AvatarRegistry 的 preset_avatar_id 路径直接查这里而不经过 ensure_avatar()
        # （零成本、不打招呼），Mock 因此可能从没见过这个 avatar_id。真实 HeyGen 不会
        # 有这问题（preset 就是真实存在的形象）；这里给 Mock 补一张占位照片自动登记，
        # 保证后续 create_video() 查得到对应素材。
        with self._lock:
            if avatar_id not in self._avatars:
                self._avatars[avatar_id] = self._fallback_photo()
                print(f"[HeyGen-Mock] 🧍 未知 avatar_id 自动登记占位形象: {avatar_id}"
                      "（preset_avatar_id 场景，Mock 没有真实照片）")

        return {
            "id": avatar_id,
            "status": "ready",
            "supported_api_engines": ["avatar_iii", "avatar_iv", "avatar_v"],
            "matting_supported": True,
            "mock": True,
        }

    # ================= 🎙️ 声音克隆 =================

    def clone_voice(self, audio_path: str, name: str) -> str:
        if not os.path.isfile(audio_path):
            raise HeyGenError(f"音频文件不存在: {audio_path}",
                              status=400, code="audio_not_found")
        self._inject_failures()

        digest = _sha256_file(audio_path)[:12]
        voice_id = f"mock_voice_{digest}"
        with self._lock:
            first_seen = voice_id not in self._voices
            self._voices[voice_id] = name
        if first_seen:
            print(f"[HeyGen-Mock] 🎙️ 声音克隆完成: {name} → {voice_id}（零成本，瞬时返回）")
        return voice_id

    # ================= 📦 资产 =================

    def upload_asset(self, path: str, content_type: str) -> str:
        if not os.path.isfile(path):
            raise HeyGenError(f"待上传文件不存在: {path}",
                              status=400, code="asset_not_found")
        asset_id = f"mock_asset_{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._assets[asset_id] = path
        size_kb = os.path.getsize(path) / 1024
        print(f"[HeyGen-Mock] 📦 资产登记: {os.path.basename(path)} "
              f"({size_kb:.0f}KB, {content_type}) → {asset_id}")
        return asset_id

    # ================= 🎬 生成 =================

    def create_video(self, avatar_id: str, audio_asset_id: str | None, **opts) -> str:
        """提交任务后立即返回，真正的渲染发生在 poll_video 里（模拟云端异步）。"""
        self._inject_failures()

        with self._lock:
            photo_path = self._avatars.get(avatar_id)
        if not photo_path:
            raise HeyGenError(f"未知 avatar_id: {avatar_id}",
                              status=400, code="avatar_not_found")

        output_format = opts.get("output_format", "webm")
        if output_format not in ("webm", "mp4"):
            raise HeyGenError(f"不支持的 output_format: {output_format}",
                              status=400, code="bad_output_format")
        # 与真实 API 行为对齐：webm 时不接受 background
        if output_format == "webm" and opts.get("background"):
            raise HeyGenError("outputFormat=webm 时不允许指定 background",
                              status=400, code="background_not_allowed")

        script = opts.get("script")
        voice_id = opts.get("voice_id")
        script_mode = False

        if audio_asset_id:
            with self._lock:
                audio_path = self._assets.get(audio_asset_id)
            if not audio_path:
                raise HeyGenError(f"未知 audio_asset_id: {audio_asset_id}",
                                  status=400, code="asset_not_found")
            duration = media.probe_duration(audio_path)
            if duration <= 0:
                raise HeyGenError(f"无法解析音频时长: {audio_path}",
                                  status=400, code="bad_audio")
        elif script and voice_id:
            with self._lock:
                if voice_id not in self._voices:
                    raise HeyGenError(f"未知 voice_id: {voice_id}",
                                      status=400, code="voice_not_found")
            script_mode = True
            duration = media.estimate_speech_seconds(script)
            audio_path = self._synthesize_script_audio(script, duration)
        else:
            raise HeyGenError(
                "create_video 需要 audio_asset_id，或同时提供 script + voice_id",
                status=400, code="missing_audio_source",
            )

        video_id = f"mock_{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._jobs[video_id] = {
                "video_id": video_id,
                "photo": photo_path,
                "audio": audio_path,
                "duration": duration,
                "output_format": output_format,
                "resolution": opts.get("resolution", "720p"),
                "aspect_ratio": opts.get("aspect_ratio", "9:16"),
                "engine": opts.get("engine", "avatar_iii"),
                "motion_prompt": opts.get("motion_prompt"),
                "script_mode": script_mode,
                "ready_at": time.time() + self.latency,
                "status": "processing",
                "video_url": None,
            }

        mode_label = f"脚本驱动(script+{voice_id})" if script_mode else "音频驱动"
        print(f"[HeyGen-Mock] 🎬 任务已提交: {video_id} | {mode_label} | "
              f"{duration:.1f}s(估) {output_format} {opts.get('resolution', '720p')} "
              f"{opts.get('engine', 'avatar_iii')} | 模拟排队 {self.latency}s")
        return video_id

    def _fallback_photo(self) -> str:
        """preset_avatar_id 场景下 Mock 没有真实照片时用的占位人像底图。"""
        path = os.path.join(self.work_dir, "_preset_placeholder.png")
        if not os.path.isfile(path):
            media.run_ffmpeg(
                ["-f", "lavfi", "-i", "color=c=0xd9c8b4:s=608x810",
                 "-vframes", "1", path],
                label="mock_placeholder_photo",
            )
        return path

    def _synthesize_script_audio(self, script: str, duration: float) -> str:
        """脚本驱动模式没有真实音频，本地合成一段等长静音 WAV 撑起下游时长逻辑。"""
        os.makedirs(self.work_dir, exist_ok=True)
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()[:12]
        out = os.path.join(self.work_dir, f"_script_silence_{digest}.wav")
        if not os.path.isfile(out):
            media.run_ffmpeg(
                ["-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono",
                 "-t", f"{duration:.3f}", "-c:a", "pcm_s16le", out],
                label="synthesize_script_audio",
            )
        return out

    def poll_video(self, video_id: str, timeout: int = 900,
                   poll_interval: int = 5) -> dict:
        with self._lock:
            job = self._jobs.get(video_id)
        if not job:
            raise HeyGenError(f"未知 video_id: {video_id}",
                              status=404, code="video_not_found")

        deadline = time.time() + timeout
        while time.time() < job["ready_at"]:
            if time.time() > deadline:
                raise HeyGenError(f"轮询超时 (>{timeout}s): {video_id}",
                                  status=504, code="poll_timeout")
            time.sleep(min(poll_interval, max(0.2, job["ready_at"] - time.time())))

        if job["status"] != "completed":
            try:
                job["video_url"] = self._render(job)
                job["status"] = "completed"
            except media.MediaError as e:
                job["status"] = "failed"
                raise HeyGenError(f"伪造产物渲染失败: {e}",
                                  status=502, code="mock_render_failed")

        return {
            "status": "completed",
            "video_url": job["video_url"],
            "duration": job["duration"],
            "output_format": job["output_format"],
            "watermarked": self.plan_tier == "free",
            "mock": True,
        }

    def download_video(self, video_url: str, out_path: str) -> str:
        """Mock 产物本就在本地，直接复制到目标路径。"""
        if not os.path.isfile(video_url):
            raise HeyGenError(f"Mock 产物不存在: {video_url}",
                              status=502, code="download_failed")
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        if os.path.abspath(video_url) != os.path.abspath(out_path):
            shutil.copyfile(video_url, out_path)
        print(f"[HeyGen-Mock] ⬇️ 产物就位: {out_path} "
              f"({os.path.getsize(out_path)/1024/1024:.1f}MB)")
        return out_path

    # ================= 🧰 内部 =================

    def _inject_failures(self):
        """按配置注入故障，用于验证 9892 的降级链路。"""
        if self.force_401:
            raise HeyGenError("模拟 OAuth token 失效", status=401, code="token_expired")
        if self.force_quota:
            raise HeyGenError("模拟免费版配额耗尽", status=402,
                              code="free_quota_exhausted")
        if self.fail_rate > 0 and self._rand.random() < self.fail_rate:
            raise HeyGenError("模拟云端生成失败", status=502, code="cloud_error")

    def _canvas(self, resolution: str, aspect_ratio: str) -> tuple[int, int]:
        """按短边分辨率 + 宽高比算出画布尺寸（偶数对齐，编码器要求）。"""
        short = _SHORT_EDGE.get(resolution, 720)
        try:
            a, b = (int(x) for x in aspect_ratio.split(":"))
        except (ValueError, AttributeError):
            a, b = 9, 16
        if a <= b:            # 竖版：短边是宽
            w, h = short, round(short * b / a)
        else:                 # 横版：短边是高
            w, h = round(short * a / b), short
        return _even(w), _even(h)

    def _build_filter(self, photo_cutout: bool, w: int, h: int) -> str:
        """
        构造产出 yuva 流的 filter_complex，输出标签 [v]。

        照片已抠像（alpha 有真实透明区）→ 直接取其 alpha 当蒙版，轮廓最真实
        照片未抠像                      → 用输入 2 的人形轮廓蒙版 PNG

        ⚠️ 判据是「透明像素占比」而不是「有没有 alpha 通道」：很多 PNG 带 alpha
           但整片不透明，误判会产出一个不透明矩形，让 alpha 失效的问题看不出来。
        """
        pad = self.bob * 2
        src_h = h + pad

        if photo_cutout:
            head = (
                f"[0:v]scale={w}:{src_h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{src_h}:(ow-iw)/2:(oh-ih)/2:color=black@0,"
                f"format=yuva420p,split[c0][a0];"
                f"[c0]format=yuv420p[base];"
                f"[a0]alphaextract[mask];"
            )
        else:
            head = (
                f"[0:v]scale={w}:{src_h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{src_h},format=yuv420p[base];"
                f"[2:v]scale={w}:{src_h},format=gray[mask];"
            )

        # alphamerge 后统一做上下浮动，保证彩色轨与蒙版严格同步
        crop = (f"crop={w}:{h}:0:{self.bob}+{self.bob}*sin(2*PI*t)"
                if self.bob > 0 else f"crop={w}:{h}:0:0")
        return head + f"[base][mask]alphamerge,{crop}[v]"

    def _silhouette_mask(self, w: int, h: int) -> str:
        """按画布尺寸缓存一张人形轮廓蒙版 PNG。"""
        path = os.path.join(self.work_dir, f"_silhouette_{w}x{h}.png")
        if not os.path.isfile(path):
            media.make_silhouette_mask(w, h, path)
            print(f"[HeyGen-Mock] 🧑 生成人形轮廓蒙版: {os.path.basename(path)}")
        return path

    def _render(self, job: dict) -> str:
        """真正生成伪造产物。webm → 带 alpha；mp4 → 绿幕（供 chromakey 路径联调）。"""
        out_dir = os.path.join(self.work_dir, job["video_id"])
        os.makedirs(out_dir, exist_ok=True)

        w, h = self._canvas(job["resolution"], job["aspect_ratio"])

        # 判据是「真实透明像素占比」，不是「有没有 alpha 通道」
        transparent = media.alpha_transparent_ratio(job["photo"])
        photo_cutout = transparent >= 0.05
        fc = self._build_filter(photo_cutout, w, h)
        dur = f"{job['duration']:.3f}"

        # 输入 0 = 照片, 1 = 音频, 2 = 人形轮廓蒙版（仅未抠像时需要）
        inputs = ["-loop", "1", "-r", "25", "-i", job["photo"], "-i", job["audio"]]
        if not photo_cutout:
            inputs += ["-loop", "1", "-r", "25", "-i",
                       self._silhouette_mask(w, h + self.bob * 2)]

        t0 = time.time()
        if job["output_format"] == "webm":
            out = os.path.join(out_dir, "avatar.webm")
            # -auto-alt-ref 0 是 libvpx-vp9 输出 alpha 的必要条件，漏掉会静默丢通道
            # -deadline realtime -cpu-used 8 让 VP9 编码快到可用于联调
            args = [*inputs, "-t", dur,
                    "-filter_complex", fc, "-map", "[v]", "-map", "1:a",
                    "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                    "-auto-alt-ref", "0", "-b:v", "2M",
                    "-deadline", "realtime", "-cpu-used", "8",
                    "-c:a", "libopus", "-shortest", out]
        else:
            out = os.path.join(out_dir, "avatar_green.mp4")
            green = job.get("background_color", "0x00FF00")
            fc_green = (fc.replace("[v]", "[fgv]")
                        + f";color={green}:s={w}x{h}:r=25[bg];"
                          f"[bg][fgv]overlay=0:0:format=auto[v]")
            enc = media.pick_video_encoder()
            args = [*inputs, "-t", dur,
                    "-filter_complex", fc_green, "-map", "[v]", "-map", "1:a",
                    *media._enc_args(enc, bitrate="5M", crf=20),
                    "-c:a", "aac", "-b:a", "128k", "-shortest", out]

        try:
            media.run_ffmpeg(args, label="mock_render", timeout=600)
        except media.MediaError as e:
            # 音频编码器缺失是最常见的失败原因，退一步生成无声产物
            if "libopus" in str(e) or "Audio" in str(e) or "aac" in str(e).lower():
                print(f"[HeyGen-Mock] ⚠️ 音频编码失败，改生成无声产物: {e}")
                media.run_ffmpeg(_rebuild_silent(args),
                                 label="mock_render_silent", timeout=600)
            else:
                raise

        elapsed = time.time() - t0
        shape = (f"沿用照片抠像({transparent:.0%} 透明)" if photo_cutout
                 else "人形轮廓蒙版(照片未抠像)")
        print(f"[HeyGen-Mock] 🖼️ 伪造产物生成: {os.path.basename(out)} "
              f"{w}x{h} {job['duration']:.1f}s | {shape} | 耗时 {elapsed:.1f}s")
        return out


# ================= 🧩 小工具 =================

def _even(n: int) -> int:
    """编码器要求宽高为偶数。"""
    n = int(n)
    return n if n % 2 == 0 else n + 1


def _sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _rebuild_silent(args: list[str]) -> list[str]:
    """去掉音频映射与音频编码参数，改为无声输出。"""
    out = []
    skip_next = False
    for i, a in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if a == "-map" and i + 1 < len(args) and args[i + 1].endswith(":a"):
            skip_next = True
            continue
        if a in ("-c:a", "-b:a"):
            skip_next = True
            continue
        out.append(a)
    # -an 必须在输出文件之前
    return out[:-1] + ["-an", out[-1]]


# ================= 🖥️ 命令行自测 =================

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(2)

    photo, audio, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
    fmt = sys.argv[4] if len(sys.argv) > 4 else "webm"

    provider = MockProvider({"mock_latency": 1, "work_dir": out_dir,
                             "plan_tier": "free"})
    avatar = provider.ensure_avatar(photo, "selftest")
    asset = provider.upload_asset(audio, "audio/wav")
    vid = provider.create_video(avatar["avatar_id"], asset,
                                output_format=fmt, resolution="720p",
                                aspect_ratio="9:16", engine="avatar_iii")
    info = provider.poll_video(vid, timeout=120, poll_interval=1)

    raw = os.path.join(out_dir, "downloaded" + os.path.splitext(info["video_url"])[1])
    provider.download_video(info["video_url"], raw)

    pair = media.to_matted_pair(raw, os.path.join(out_dir, "pair"), mode="auto")
    check = media.verify_pair(pair["avatar_video"], pair["alpha_matte"])

    print("\n──────── 自测结果 ────────")
    print(f"产物        : {raw}")
    print(f"avatar_video: {pair['avatar_video']}")
    print(f"alpha_matte : {pair['alpha_matte']}")
    print(f"抠像模式    : {pair['mode']}")
    print(f"蒙版自检    : {'✅' if pair.get('matte_check', {}).get('ok') else '❌'} "
          f"{pair.get('matte_check', {}).get('reason')}")
    print(f"配套校验    : {'✅' if check['ok'] else '❌'} {check['reason']}")
    print(f"音频时长    : {media.probe_duration(audio):.2f}s  "
          f"产物时长: {pair['duration_seconds']:.2f}s")

    ok = check["ok"] and pair.get("matte_check", {}).get("ok", False)
    sys.exit(0 if ok else 1)
