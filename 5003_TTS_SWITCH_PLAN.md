# 5003 系统语音克隆「本地 / 云端 CosyVoice 切换」实施计划

> **适用范围**：仅限 **5003 数字人生产系统**（及可选同步至 5004 演示版 UI），**5001 / 5002 原有逻辑与界面零改动、零影响**。  
> **状态**：方案定稿，待确认实施。

---

## 一、需求定稿

1. **5003 页面支持运行时切换语音克隆引擎**：
   - **本地 CosyVoice**（默认选中）：走局域网多实例 GPU 集群（`9880–9885`），免费、多实例并行。
   - **云端百炼 CosyVoice**：走阿里云 DashScope（`cosyvoice-v3.5-plus`），音质稳定、单任务顺序流式合成。
2. **创建新音色时「本地 + 云端同时注册」**：
   - 用户在 5003 点击「创建新音色」上传参考音频后，服务端同步完成：
     1. 转换并归档标准 16kHz 单声道 WAV（`static/uploads/voice_{local_id}_std.wav`）；
     2. 向本地 CosyVoice 活跃实例集群（`9880–9885`）注册 `cosyvoice_speaker_id`；
     3. 同时上传临时直链并向阿里云百炼注册 `dashscope_voice_id`；
     4. 双端 ID 一次性写入 `user_voices` 表，后续在本地与云端间任意切换均实现**秒级复用、零等待迁移**。
   - **部分失败容错策略**：
     - 若**双端均成功**：正常入库并提示「音色已同步注册至本地与云端」。
     - 若**仅一端成功、另一端失败**（例如本地集群维护中或外网临时波动）：仍成功入库（保存已成功的 ID 与归档 WAV），并在返回消息中明确提示未成功的一端；后续切换到未注册的一端时，自动触发引擎已有的懒迁移 / 多实例同步逻辑完成补注册自愈。
     - 若**双端均失败**：清理临时文件并返回报错，不写入脏记录。
3. **严格端口隔离**：
   - 通过开关 `ALLOW_TTS_PROVIDER_SWITCH = DIGITAL_HUMAN_ENABLED and bool(DASHSCOPE_API_KEY)` 控制：
     - **5001 / 5002**：开关恒为 `False`，前端不渲染切换栏，后端忽略前端传入的 `tts_provider`，`POST /api/voices/create` 保持原单端注册逻辑。
     - **5003**：开关为 `True`，前端显示切换栏（默认选中本地），音色创建执行双端同时注册。

---

## 二、分模块改造设计

### 2.1 核心引擎任务级 `tts_provider` 支持 — `ppt2video_engine.py`

当前 `ppt2video_engine.py` 直接读取模块级全局变量 `TTS_PROVIDER`，需改造为支持**单次任务级覆盖**：

1. **函数签名扩展（向后兼容，默认值 `None` 回退全局 `TTS_PROVIDER`）**：
   - `run_generation(..., tts_provider=None)`
   - `generate_video_task(..., tts_provider=None)`
   - `text_to_speech_wrapper(..., tts_provider=None)`
2. **任务内 3 处分支改造**：
   - 统一计算 `effective_provider = (tts_provider or TTS_PROVIDER).lower()`。
   - **实例探测与并发数**：
     - `effective_provider == "dashscope"` → `max_tts_concurrent = 1`（规避百炼同 Voice ID 并发 530 冲突）；
     - `effective_provider == "cosyvoice"` → 动态扫描本地 `9880–9885` 实例，按可用实例数并发。
   - **音色就绪与兜底自愈**：
     - `effective_provider == "dashscope"` → 优先读 `dashscope_voice_id` 秒级复用；缺失时从归档 WAV 自动懒迁移至百炼并回写数据库；
     - `effective_provider == "cosyvoice"` → 校验 `cosyvoice_speaker_id` 在所有活跃实例上存在；缺失时从归档 WAV 自动分发同步。
   - **单句路由 `text_to_speech_wrapper()`**：
     - 系统默认 Edge 音色（含 `Neural`）继续走 Edge TTS；
     - 自定义克隆音色按 `effective_provider` 路由至 `_generate_dashscope()` 或 `_generate_cosyvoice()`。

### 2.2 后端路由与双端同时注册 — `app.py`（及 `app_demo.py`）

1. **开关与首页渲染 `GET /`**：
   - 定义 `ALLOW_TTS_PROVIDER_SWITCH = DIGITAL_HUMAN_ENABLED and bool(DASHSCOPE_API_KEY)`。
   - 模板上下文新增：
     - `allow_tts_switch=ALLOW_TTS_PROVIDER_SWITCH`
     - `default_tts_provider="cosyvoice"`（默认选中本地）
     - `dashscope_model=DASHSCOPE_MODEL`（用于前端文案展示模型名）
2. **视频生成 `POST /`**：
   - 仅当 `ALLOW_TTS_PROVIDER_SWITCH` 为 `True` 时读取表单 `tts_provider`，做白名单校验 `('cosyvoice', 'dashscope')`，非法或缺失时回退 `'cosyvoice'`。
   - **云端模式临时克隆拦截**：若 `req_provider == 'dashscope'` 且 `selected_voice == 'zero_shot'`，返回 `400` 友好提示（阿里云百炼要求先建档再合成，请选用「我的音色」或先点击「创建新音色」）。
   - 将 `tts_provider=req_provider` 透传给 `run_generation(...)`，并在日志与任务摘要中记录本次使用的 `tts_provider`。
3. **音色双端同时注册 `POST /api/voices/create`**：
   - 抽离两个独立辅助函数：
     - `_register_voice_local(local_id, archived_wav_path, prompt_text) -> (ok_count, total_count, errors)`
     - `_register_voice_dashscope(archived_wav_path) -> (dashscope_voice_id, error_msg)`
   - 当 `ALLOW_TTS_PROVIDER_SWITCH` 为 `True`（5003）：
     - 使用线程池（`concurrent.futures.ThreadPoolExecutor(max_workers=2)`）**并行**执行本地集群注册与云端百炼注册，缩短用户等待时间；
     - 任一端成功即写入数据库 `db.add_voice(user_id, voice_name, local_id, prompt_text, dashscope_voice_id=dash_id)`，返回双端注册详情（`local_ok`、`cloud_ok` 与清晰提示文案）；
     - 双端均失败时清理临时/归档 WAV 并返回 `500` 错误。
   - 当 `ALLOW_TTS_PROVIDER_SWITCH` 为 `False`（5001 / 5002）：保持原单端注册行为完全不变。
4. **音色删除 `DELETE /api/voices/<id>`**：
   - 核验现有删除逻辑已同时清理本地 CosyVoice 实例、百炼云端 `dashscope_voice_id` 与本地归档 WAV，无需大改（确保双端残留均被清干净）。
5. **5004 演示版兼容 `app_demo.py`**：
   - 传入 `allow_tts_switch=True`、`default_tts_provider="cosyvoice"`，让演示版界面与 5003 保持一致，但仍只做本地模拟，不触发真实云端注册或扣费。

### 2.3 前端切换 UI 与交互联动 — `templates/index.html`

仅在 `{% if allow_tts_switch %}` 条件下渲染（5001 / 5002 完全不可见）：

1. **语音克隆引擎切换栏**（置于「2. 选择配音角色」标题正下方）：
   - 采用二选一分段卡片/胶囊，默认选中 **本地 CosyVoice**：
     - **🖥️ 本地 CosyVoice**（默认 · 免费 · 局域网 GPU 多实例并发）
     - **☁️ 云端百炼 CosyVoice**（阿里云 `cosyvoice-v3.5-plus` · 音质稳定 · 按量计费）
   - 通过 `<input type="radio" name="tts_provider" value="cosyvoice|dashscope">` 随主表单直接提交。
2. **「临时克隆」卡片联动**：
   - 切至 **云端百炼** 时：自动隐藏/置灰「临时克隆（不保存音色）」卡片及参考音频展开区；若当前正选中 `zero_shot`，自动切换选中第一个「我的音色」或系统默认音色，并显示一行提示「云端模式请直接使用「我的音色」或点击「创建新音色」」。
   - 切回 **本地 CosyVoice** 时：恢复「临时克隆」卡片可用。
3. **「创建新音色」弹窗文案更新**：
   - 在 5003 弹窗中明确标注提示：「将自动同步注册至**本地 CosyVoice**与**云端百炼**，后续切换引擎可直接复用，无需重复录音」。
   - 注册完成后弹窗 Toast 反馈双端同步结果（如「音色已同步注册至本地与云端」或单端降级提示）。

---

## 三、数据库与配置影响评估

- **数据库（`data/p2v.db`）**：**无需修改表结构**。现有 `user_voices` 表已同时包含 `cosyvoice_speaker_id` 与 `dashscope_voice_id` 字段。
- **配置文件（`config_local.py`）**：**无需新增配置项**，直接复用已配置的 `COSYVOICE_SERVERS`、`DASHSCOPE_API_KEY` 与 `DASHSCOPE_MODEL`。
- **底层服务（`9880–9885`、`9892`）**：**无需任何改动与重启**。

---

## 四、测试与验收清单

| 编号 | 测试项 | 预期结果 |
| :--- | :--- | :--- |
| **T1** | 5001 / 5002 隔离回归 | 页面不显示语音引擎切换栏；原有生成与音色创建行为 100% 不变 |
| **T2** | 5003 默认状态 | 打开 5003 首页，切换栏默认选中「本地 CosyVoice」，「临时克隆」正常可用 |
| **T3** | 5003 创建新音色（双端同时注册） | 上传参考录音后，并行注册到本地集群与云端百炼，`user_voices` 同时写入 `cosyvoice_speaker_id` 与 `dashscope_voice_id` |
| **T4** | 双端部分失败容错 | 模拟单端不可达时仍可正常入库并给出准确提示；后续切换时自动补同步 |
| **T5** | 5003 本地生成任务 | 选中「本地 CosyVoice」提交 PPT，日志打印 `CosyVoice 多实例并发模式`，走 `9880–9885` 合成 |
| **T6** | 5003 云端生成任务 | 切换「云端百炼」提交 PPT，日志打印 `阿里云百炼 (DashScope) 声音复刻模式`，直接复用 `dashscope_voice_id` 合成（老音色自动触发懒迁移） |
| **T7** | 云端模式临时克隆拦截 | 切换「云端百炼」时前端自动隐藏「临时克隆」；直接 POST `tts_provider=dashscope&voice=zero_shot` 返回 400 拦截 |
| **T8** | 音色删除双端清理 | 删除双端注册过的音色时，本地实例、百炼云端与归档 WAV 均被清理 |

---

## 五、零影响上线步骤

1. **沙箱验证**：在临时沙箱环境运行 T1–T8 自动化校验（不动线上进程与生产数据库）。
2. **最小范围滚动重启**：
   - 确认 5003 / 5004 无进行中的生成任务后，仅依次平滑重启 **5003** 与 **5004**（各耗时 2–3 秒）；
   - **5001、5002、9880–9885 语音集群、9892 数字人服务全程不重启、零影响**。
3. **线上烟雾测试**：在 5003 网页端验证切换 UI、默认选中本地、以及单次本地/云端音色合成切换。
