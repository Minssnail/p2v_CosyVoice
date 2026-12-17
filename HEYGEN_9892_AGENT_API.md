# HeyGen 9892 数字人服务 API 文档（面向 Coding Agents）

> **适用对象**：Gemini CLI、OpenAI Codex、Claude Code、Antigravity 等具备终端/脚本调用能力的智能体。  
> **服务定位**：封装 HeyGen 云端数字人渲染 + 本地自动透明抠像（默认云端 `webm` 拆轨，异常自动降级 `mp4 + 本地 GPU RVM`），对外输出可直接叠加的 **`avatar_video.mp4`（彩色轨）+ `alpha_matte.mp4`（Alpha 灰度蒙版轨）**。

---

## 0. 智能体调用红线（Agent Rules）

1. **严禁直连云端或读取密钥**：所有调用一律走局域网 9892 HTTP 服务（`http://10.255.1.115:9892`），**不要直接访问 HeyGen 云端或尝试获取服务端的 API Key**。
2. **真实扣费前先确认**：9892 对接真实 HeyGen 预付钱包（`plan_tier=wallet`）：
   - 同一张新照片首次上传建档约 **\$1.00 / 次**（建档后按照片哈希缓存，后续复用 **\$0**）。
   - 视频按输出音频秒数线性计费：
     - `avatar_iv`（**默认推荐**，720p）：约 **\$0.037 / 秒**，支持 `pose` / `text_prompt` / `expressiveness`，人脸保真度高。
     - `heygen-avatar-6-turbo`（**1080p 高清高速版**）：**\$0.050 / 秒**（自动使用 `1080p`），语义驱动动态动作，支持 `pose` / `text_prompt`。
     - `avatar_iii`（720p）：约 **\$0.017 / 秒**，**人脸易变形且不支持姿态动作，除非用户明确指定否则不要选用**。
   - 提交生成前，应先调用 `GET /api/health` 检查 `cloud_reachable == true` 及余额充足，并向用户告知预估费用。
3. **禁止盲目重试已提交任务**：云端提交即开始扣费。若轮询/网络中断，**先调用 `GET /api/recover?dry_run=1` 查台账并取回产物**，不要直接重新 `POST /api/generate`。
4. **优先走异步接口**：单次云端生成耗时约 **50~120 秒**，为避免终端/HTTP 超时，优先使用 `POST /api/generate_async` + `GET /api/task/<task_id>` 轮询。
5. **串行并发限制**：服务端默认 `max_concurrent = 1`，多任务提交会自动排队，请勿并发轰炸。

---

## 1. 基础信息

- **Base URL**：`http://10.255.1.115:9892`
- **认证方式**：内网免鉴权（无需 Header Token）。
- **请求格式**：上传文件接口使用 `multipart/form-data`；查询接口使用 `GET` + Query 参数。
- **响应格式**：统一 `application/json`（文件下载接口返回二进制流）。

---

## 2. 接口总览

| 方法 | 路径 | 用途 | 耗时特征 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health` | 健康检查、余额、缓存形象数、活跃任务数 | `< 1s` |
| `GET` | `/api/poses` | 查询支持的 6 种姿态预设及当前引擎支持情况 | `< 1s` |
| `POST` | `/api/preprocess` | 仅上传照片建档（命中缓存不扣费，新照片约 \$1） | 缓存 `<1s` / 建档 `30~90s` |
| `POST` | `/api/generate_async` | **【推荐】** 异步提交数字人生成任务，返回 `task_id` | 立即返回 `202` |
| `GET` | `/api/task/<task_id>` | 查询异步任务状态与产物下载地址 | `< 1s` |
| `POST` | `/api/generate` | 同步阻塞生成（支持 `expressiveness` 参数） | `50~120s` |
| `GET` | `/files/<task_id>/<filename>` | 下载产物 `avatar_video.mp4` / `alpha_matte.mp4` | 视文件大小 |
| `GET` / `POST` | `/api/recover` | 取回已扣费但未落地的孤儿云端任务 | `1~30s` |

---

## 3. 核心接口详细说明

### 3.1 健康检查与余额查询

`GET /api/health`

**成功响应 (`200 OK`)**：
```json
{
  "status": "ok",
  "service": "HeyGen Cloud Digital Human Service",
  "provider": "rest",
  "engine": "avatar_iv",
  "cloud_reachable": true,
  "active_tasks": 0,
  "credits_remaining": 81.67,
  "credits_unit": "usd",
  "plan_tier": "wallet",
  "cached_avatars": 3,
  "pending_recoverable": 3
}
```
> 判定可用条件：`status == "ok"` 且 `cloud_reachable == true` 且 `credits_remaining > 5`。

---

### 3.2 查询姿态预设

`GET /api/poses`

**可用 `pose` 枚举值**：
- `neutral`（中性站姿）
- `presenting`（展示姿态，默认）
- `explaining`（讲解姿态）
- `thinking`（思考姿态）
- `pointing`（指示姿态）
- `greeting`（迎宾姿态）

**按引擎自动路由姿态提示词**：
- `avatar_iii`：不支持动作提示（传 `pose` 会被静默忽略）。
- `avatar_iv`：映射为简短姿态提示词（可配合同步接口的 `expressiveness` 控制幅度）。
- `heygen-avatar-6-turbo`：自动路由至六代专属导演级提示词（`MOTION_PROMPTS_V6`），内置**正面眼神交流、手势控制在胸腹画框内不出画、无机械循环**护栏，并针对 `greeting` / `pointing` / `thinking` / `presenting` 做了时间节奏过渡（避免挥手、指点等瞬时动作贯穿整段）。

---

### 3.3 异步生成数字人视频（推荐）

`POST /api/generate_async`  
`Content-Type: multipart/form-data`

**请求字段**：

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `photo` | File | **是** | — | 讲师人物照片（PNG/JPG；已建档照片自动命中缓存不重复扣费） |
| `audio` | File | **是** | — | 驱动音频（WAV/MP3，决定输出视频时长与费用） |
| `engine` | String | 否 | `avatar_iv` | 可选：`avatar_iv`（默认，720p）、`heygen-avatar-6-turbo`（自动 `1080p`）、`avatar_iii`（720p） |
| `pose` | String | 否 | `presenting` | 姿态预设（见 3.2，`avatar_iv` 与 `heygen-avatar-6-turbo` 均生效） |
| `resolution` | String | 否 | 按引擎自动 | 不传时：`avatar_iii`/`avatar_iv` 默认 `720p`，`heygen-avatar-6-turbo` 自动 `1080p` |
| `text_prompt` | String | 否 | `""` | 追加的自然语言动作描述（英文效果最佳，`avatar_iv` 与 `heygen-avatar-6-turbo` 均生效） |
| `purpose` | String | 否 | `""` | 任务用途标识（建议填 `agent:<任务名>`，便于日志追踪与 `/api/recover` 过滤） |

**成功响应 (`202 Accepted`)**：
```json
{
  "task_id": "640c97b06cd5",
  "status": "queued",
  "poll_url": "/api/task/640c97b06cd5"
}
```

---

### 3.4 轮询异步任务状态

`GET /api/task/<task_id>`

**`status` 状态机**：`queued` → `running`（阶段 `uploading` → `submitted` → `polling_cloud` → `downloading` → `transcoding`）→ `completed` | `failed`

**完成响应 (`200 OK`)**：
```json
{
  "task_id": "640c97b06cd5",
  "status": "completed",
  "stage": "done",
  "result": {
    "task_id": "640c97b06cd5",
    "avatar_video": "E:\\p2v_CosyVoice\\heygen_work\\generated\\640c97b06cd5\\avatar_video.mp4",
    "alpha_matte": "E:\\p2v_CosyVoice\\heygen_work\\generated\\640c97b06cd5\\alpha_matte.mp4",
    "avatar_video_url": "/files/640c97b06cd5/avatar_video.mp4",
    "alpha_matte_url": "/files/640c97b06cd5/alpha_matte.mp4",
    "duration_seconds": 14.64,
    "pose": "explaining",
    "engine_used": "avatar_iv",
    "heygen_video_id": "45f4d32d6f1f0549da1f4cd6f2e7b5d6",
    "credits_estimated": 0.5431,
    "watermarked": false,
    "matte_mode": "split",
    "matte_check": {
      "ok": true,
      "reason": "人形白 + 背景黑，形态正常",
      "white_ratio": 0.217
    }
  }
}
```

---

### 3.5 同步生成数字人视频（支持 `expressiveness`）

`POST /api/generate`  
`Content-Type: multipart/form-data`

- 入参与 `/api/generate_async` 一致，**额外支持** `expressiveness`（`high` | `medium` | `low`，仅 `avatar_iv` 生效）。
- 阻塞直到渲染与抠像完成，直接返回上述 `result` JSON（另含 `elapsed` 耗时秒数）。调用时客户端超时请设为 **`>= 300s`**。

---

### 3.6 下载产物与 FFmpeg 透明合成

- 下载彩色轨：`GET http://10.255.1.115:9892/files/<task_id>/avatar_video.mp4`
- 下载蒙版轨：`GET http://10.255.1.115:9892/files/<task_id>/alpha_matte.mp4`（白=前景人物，黑=透明背景）

下载到本地后，使用 FFmpeg `alphamerge` 即可叠加到任意 16:9 背景视频/图片上：

```bash
ffmpeg -y \
  -i bg_video.mp4 \
  -i avatar_video.mp4 \
  -i alpha_matte.mp4 \
  -i audio.wav \
  -filter_complex "[1:v][2:v]alphamerge,scale=-1:540[fg];[0:v][fg]overlay=W-w-20:H-h:shortest=1[v]" \
  -map "[v]" -map 3:a -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest output.mp4
```

---

### 3.7 孤儿任务取回（防重复扣费）

`GET /api/recover?dry_run=1&purpose_prefix=agent:`（仅查看待取回清单）  
`POST /api/recover?purpose_prefix=agent:`（从云端拉回已付费完成的产物）

---

## 4. 错误码与处理策略

| HTTP 状态码 | 典型 `code` | 原因 | Agent 建议动作 |
| :--- | :--- | :--- | :--- |
| `400` | `bad_audio` / `photo_not_found` | 缺少文件或音频损坏 | 检查入参文件路径与格式，不要重试原请求 |
| `402` | `insufficient_credits` | 钱包余额触发硬熔断（≤ \$5） | 立即停止并告知用户充值 |
| `404` | `task_not_found` | `task_id` 不存在或服务曾重启 | 查 `/api/recover?dry_run=1` 确认是否已在云端生成 |
| `502` / `504` | `cloud_error` / `poll_timeout` | 云端渲染异常或超时 | 先查 `/api/recover`，确认失败后再决定是否重试 |

---

## 5. 可直接执行的调用示例

### 5.1 curl（Linux / macOS / Git Bash / Windows `curl.exe`）

```bash
# 1. 健康检查
curl -s http://10.255.1.115:9892/api/health

# 2. 异步提交（示例 A：默认推荐 avatar_iv 720p；示例 B：高清六代 heygen-avatar-6-turbo 自动 1080p）
curl -s -X POST http://10.255.1.115:9892/api/generate_async \
  -F "photo=@teacher.png" \
  -F "audio=@narration.wav" \
  -F "engine=avatar_iv" \
  -F "pose=explaining" \
  -F "purpose=agent:demo"

# 若需 1080p 高清与更自然的语义动作，改为 -F "engine=heygen-avatar-6-turbo"（自动启用 1080p）

# 3. 轮询状态（替换 <task_id>）
curl -s http://10.255.1.115:9892/api/task/<task_id>

# 4. 下载产物
curl -L -o avatar_video.mp4 http://10.255.1.115:9892/files/<task_id>/avatar_video.mp4
curl -L -o alpha_matte.mp4  http://10.255.1.115:9892/files/<task_id>/alpha_matte.mp4
```

### 5.2 Python 完整脚本（推荐 Agent 直接复用）

```python
import os
import time
import requests

BASE_URL = os.environ.get("DH_9892_URL", "http://10.255.1.115:9892")


def check_health() -> dict:
    r = requests.get(f"{BASE_URL}/api/health", timeout=10)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "ok" or not data.get("cloud_reachable"):
        raise RuntimeError(f"9892 服务不可用: {data}")
    return data


def generate_avatar(photo_path: str, audio_path: str, out_dir: str,
                    *, engine: str = "avatar_iv", pose: str = "explaining",
                    resolution: str = "720p", purpose: str = "agent:task") -> dict:
    check_health()

    with open(photo_path, "rb") as fp, open(audio_path, "rb") as fa:
        resp = requests.post(
            f"{BASE_URL}/api/generate_async",
            files={"photo": fp, "audio": fa},
            data={
                "engine": engine,
                "pose": pose,
                "resolution": resolution,
                "purpose": purpose,
            },
            timeout=30,
        )
    resp.raise_for_status()
    task_id = resp.json()["task_id"]

    # 轮询直到完成
    for _ in range(120):
        st = requests.get(f"{BASE_URL}/api/task/{task_id}", timeout=15).json()
        if st.get("status") == "completed":
            res = st["result"]
            os.makedirs(out_dir, exist_ok=True)
            out_video = os.path.join(out_dir, f"{task_id}_avatar.mp4")
            out_matte = os.path.join(out_dir, f"{task_id}_matte.mp4")
            for url_key, dst in [("avatar_video_url", out_video), ("alpha_matte_url", out_matte)]:
                if res.get(url_key):
                    with requests.get(f"{BASE_URL}{res[url_key]}", stream=True, timeout=60) as dl:
                        dl.raise_for_status()
                        with open(dst, "wb") as f:
                            for chunk in dl.iter_content(1 << 16):
                                f.write(chunk)
            return {"task_id": task_id, "avatar_video": out_video,
                    "alpha_matte": out_matte, "meta": res}
        if st.get("status") == "failed":
            raise RuntimeError(f"生成失败: {st.get('error')}")
        time.sleep(5)

    raise TimeoutError(f"任务 {task_id} 超时，请调用 /api/recover 检查云端状态")
```

---

## 6. 与语音克隆服务（CosyVoice `9880–9885`）串联使用

9892 服务需要传入驱动音频 `audio`（默认禁用 HeyGen 云端声音克隆 `allow_voice_cloning=false`）。当智能体只有**讲稿文本**时，标准链路是先调用同局域网的 **CosyVoice 多实例语音克隆集群** 免费合成 `narration.wav`，再把音频送给 9892 生成数字人：

```text
讲稿文本 + (已注册 speaker_id 或 5~10s 参考音频)
   │
   ▼  ① CosyVoice 集群 (http://10.255.1.115:9880 ~ 9885，本地 GPU 免费)
      POST /api/tts/zero_shot  ──▶  narration.wav
   │
   ▼  ② 9892 数字人服务 (http://10.255.1.115:9892，按音频秒数计费)
      POST /api/generate_async (photo + narration.wav) ──▶ 轮询 /api/task/<task_id>
      ──▶ avatar_video.mp4 + alpha_matte.mp4
   │
   ▼  ③ FFmpeg alphamerge 透明叠底 + 混入 narration.wav ──▶ 最终成片
```

> **为什么先调本地 CosyVoice 再调 9892？**
> - 本地 CosyVoice 集群免费且 6 实例并发（`9880–9885`），可反复调整文稿/语速直到满意，不消耗 HeyGen 余额；
> - 拿到 `narration.wav` 后即可精确测得音频时长，在提交 9892 前准确估算费用。

### 6.1 CosyVoice 常用接口（Base URL：`http://10.255.1.115:9880`，`9880–9885` 均等价）

| 方法 | 路径 | 用途与关键字段（`multipart/form-data`） |
| :--- | :--- | :--- |
| `GET` | `/api/health` | 检查实例健康状态（返回 `status="ok"`, `device="cuda"`） |
| `GET` | `/api/speakers` | 列出当前已注册的音色 ID 列表（`speakers`） |
| `POST` | `/api/speakers/register` | 注册可复用音色：`speaker_id`、`prompt_text`（参考音频原话）、`prompt_wav`（≥16kHz, ≤30s WAV）。*注：如需跨实例并发，需向 `9880–9885` 各实例同步注册* |
| `POST` | `/api/tts/zero_shot` | **【主力】** 克隆语音合成，直接返回 `audio/wav` 音频流：<br>• **方式 A（已注册音色）**：`tts_text` + `speaker_id`（可选 `speed=1.0`、`seed=0`）<br>• **方式 B（临时零样本）**：`tts_text` + `prompt_wav` + `prompt_text` |
| `POST` | `/api/tts/cross_lingual` | 跨语种克隆：`tts_text` + `prompt_wav`（无需 `prompt_text`），返回 `audio/wav` |

### 6.2 端到端串联示例（文稿 → 克隆语音 → 9892 数字人）

#### curl 快速体验
```bash
# Step 1: 查看已有注册音色
curl -s http://10.255.1.115:9880/api/speakers

# Step 2: 用已注册音色合成讲稿 WAV（或改传 -F "prompt_wav=@ref.wav" -F "prompt_text=参考原话"）
curl -s -X POST http://10.255.1.115:9880/api/tts/zero_shot \
  -F "tts_text=大家好，今天我们来学习人工智能应用基础。" \
  -F "speaker_id=<已注册的speaker_id>" \
  -F "speed=1.0" \
  -o narration.wav

# Step 3: 将生成的 narration.wav 送入 9892 生成数字人
curl -s -X POST http://10.255.1.115:9892/api/generate_async \
  -F "photo=@teacher.png" \
  -F "audio=@narration.wav" \
  -F "engine=avatar_iv" \
  -F "pose=explaining" \
  -F "purpose=agent:tts_to_dh"
```

#### Python 端到端串联函数
```python
import requests

TTS_URLS = [f"http://10.255.1.115:{p}" for p in range(9880, 9886)]


def pick_live_tts_url() -> str:
    """挑选一个当前健康的 CosyVoice 实例。"""
    for url in TTS_URLS:
        try:
            r = requests.get(f"{url}/api/health", timeout=3)
            if r.ok and r.json().get("status") == "ok":
                return url
        except requests.RequestException:
            continue
    raise RuntimeError("未发现可用的 CosyVoice 实例 (9880-9885)")


def synthesize_voice(tts_text: str, out_wav: str, *,
                     speaker_id: str = "", prompt_wav: str = "",
                     prompt_text: str = "", speed: float = 1.0) -> str:
    """调用本地 CosyVoice 生成 WAV 音频（支持已注册 speaker_id 或临时参考音频）。"""
    tts_url = pick_live_tts_url()
    data = {"tts_text": tts_text, "speed": str(speed)}
    files = None

    if speaker_id:
        data["speaker_id"] = speaker_id
        r = requests.post(f"{tts_url}/api/tts/zero_shot", data=data, timeout=180)
    elif prompt_wav:
        data["prompt_text"] = prompt_text
        with open(prompt_wav, "rb") as f:
            r = requests.post(f"{tts_url}/api/tts/zero_shot",
                              data=data, files={"prompt_wav": f}, timeout=180)
    else:
        raise ValueError("必须提供 speaker_id 或 prompt_wav")

    r.raise_for_status()
    with open(out_wav, "wb") as f:
        f.write(r.content)
    return out_wav


# 完整串联：文稿 → 免费克隆语音 → 9892 异步生成数字人
# wav = synthesize_voice("大家好，欢迎来到本节微课。", "narration.wav", speaker_id="u1_xxxx")
# res = generate_avatar("teacher.png", wav, "./out", engine="avatar_iv", pose="explaining")
```

