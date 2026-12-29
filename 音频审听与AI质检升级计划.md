# 音频审听与 AI 发音质检升级计划

> **适用范围**：全部视频模式（标准全屏 / 演播室模式 / 数字人讲解，覆盖 `5001–5004` 端口）。  
> **默认策略**：数字人讲解模式**默认开启**「先审听语音」，普通/演播室模式**默认关闭**（可手动勾选）。  
> **状态**：方案定稿，待确认后实施。

---

## 一、背景与核心价值

1. **防数字人费用浪费**：本地 CosyVoice3 语音合成零成本，而 HeyGen 四代/六代数字人按秒外付费；若直接出片后才发现多音字、断词（如「四项目的」）、符号（如 `+`）、邮箱/年份读错，数字人费用已经产生。
2. **省人工听审时间**：一份 15–20 分钟的 PPT 逐页全听耗费精力；引入**本地大模型 AI 初审**，自动标出疑似错读、漏读、多音字与断句异常页，老师只需重点复听异常页即可。
3. **改字不重跑整份 PPT**：在审听工作台修改单页「语音朗读稿」后，仅重合成该页音频（3–15 秒），其余页完全复用，且**不影响屏幕硬字幕原文**。

---

## 二、整体三段式工作流

```text
[首页提交] 上传 PPT + 选音色/语速/语气/停顿/字幕/模式
           └─ 勾选「🎧 先审听语音，确认后再生成视频/数字人」（数字人默认开启）
      │
      ▼
【阶段 1：免费准备 + AI 自动初审】（零数字人费用）
  1. PPT 导出每页高清图
  2. 全页 TTS 语音合成（走本地 CosyVoice 或云端百炼），落盘 review_state.json
  3. 自动运行 AI 语音质检（audio_reviewer.py），生成每页发音质检报告
  4. SSE 完成后自动跳转至「语音审听工作台」/review/<session_id>
      │
      ▼
【阶段 2：人工重点复审工作台 /review/<session_id>】
  ├─ 顶部 AI 质检总览：「共 11 页：9 页 ✅ 通过，2 页 ⚠️ 需复听（第 4、10 页）」+ 一键筛选异常页
  ├─ 每页卡片：缩略图 + 音频播放器 + 数字人出镜角标 + AI 检出问题高亮
  ├─ 双轨讲稿：屏幕字幕稿（原文只读） vs 语音朗读稿（可编辑，支持一键采纳 AI 改写建议）
  ├─ 单页微调：点击「↻ 仅重合成该页语音」→ 几秒重跑该页 TTS 并自动复检
  └─ 底部确认栏：基于真实已合成音频时长精确展示数字人页数、总秒数与预估费用
                 → 点击「✅ 确认语音无误，开始生成视频 / 数字人」
      │
      ▼
【阶段 3：正式出片】
  直接复用已审定音频 → HeyGen 数字人生成（仅勾选页）→ 渲染/换页停顿/硬字幕/合并 → /preview/<output>
```

---

## 三、AI 语音初审架构（双模式可插拔）

### 3.1 内网现有模型实测结论
经实测，当前用于「推荐数字人出场页」的内网 vLLM 服务 `http://10.255.1.118:8000/v1` 托管的是 **`gemma-4-moe-26B`（仅视觉+文本，无 audio tower）**，直接传 `input_audio` 会返回 `400: does not have an audio tower`。

### 3.2 双模式可插拔设计（新建 `audio_reviewer.py`）
通过配置项 `AUDIO_REVIEW_CONFIG["mode"]` 支持两种纯内网、零 API 费用的审听引擎，**业务层与前端完全无感切换**：

| 模式 | 配置值 | 工作原理 | 检出能力 | 部署前提 |
| :--- | :---: | :--- | :--- | :--- |
| **模式 A：原生音频大模型（推荐）** | `native_audio` | 音频波形 → Audio Tower 声学特征 → LLM 主干直接对照原讲稿推理 | 漏字、数字/邮箱、**多音字**、**断句违和**、**电音/破音/语调生硬** | `118`（或内网）部署支持 `input_audio` 的模型（如 `Qwen2.5-Omni-7B`、`Qwen3-Omni` 或带音频塔的 `Gemma-4-E4B`） |
| **模式 B：本地 ASR + `gemma-4-moe`（现成兜底）** | `asr_llm` | 本地 `faster-whisper` / `SenseVoice` 听写音频 → 现有内网 `gemma-4-moe` 语义比对 | 漏字/吞词、数字/年份/邮箱错读、截断/重复（对纯声学电音及被 ASR 脑补的多音字较弱） | 本机 `p2v` 环境安装 `faster-whisper`（约 480MB 离线模型），复用现有 `118` 服务 |

### 3.3 同音异形字零误报 + 断句/连读增强策略
1. **代码级拼音硬过滤（`pypinyin`，同音字 0 误报）**：
   - 将 ASR 听写稿与原讲稿做字符对齐后，对每一处差异计算普通话带声调拼音；
   - 凡拼音完全一致（如 `得 de` = `的 de`、`会 huì` = `慧 huì`、`五` = `5`、`在 zài` = `再 zài`），**在代码层直接剔除“错读字”标记**，仅对异音字（如 `展 zhǎn` ≠ `点 diǎn`）触发错读告警。
2. **字级停顿与声学能量包络（断句/连读精检）**：
   - 提取 ASR 词级/字级毫秒时间戳，并结合 10ms 帧音频能量包络检测亚词级微停顿（`>= 40ms`）；
   - 将真实停顿标注（如 `[停顿120ms]`）与并列顿号（`、`）结构一并送入 `gemma-4-moe`，精准区分“同音异形字”与“并列连读 / 词边界切错”（如 `四、项目的`、`知，会做的`）。
3. **长音频切片与并发策略**：
   - 单页超过 `45` 秒的长音频，在 `native_audio` 模式下按 `segment_timings` 分段分别送检再汇总；
   - 复用 `ThreadPoolExecutor(max_workers=4)` 并发审校，避免打满 vLLM；
   - **容错降级**：若 `118` 大模型或 ASR 不可达/超时，单页标记 `status="unchecked"`，仍允许人工试听与正常出片。

### 3.4 统一质检报告 JSON 结构
```json
{
  "page_num": 10,
  "status": "warn",
  "summary": "发现 1 处疑似断词/吞字",
  "asr_text": "（asr_llm 模式下附带听写原文）",
  "issues": [
    {
      "type": "prosody",
      "original": "四项目的：",
      "heard": "四项目的（连读成项目）",
      "reason": "易被误切分为“四/项目/的”，建议加顿号强制断词",
      "suggestion": "四项、目的："
    }
  ],
  "suggested_tts_text": "……本课程有四项、目的：……"
}
```

---

## 四、分模块代码改造设计

### 4.1 新建 `audio_reviewer.py`
- `audit_slide_audio(audio_path, display_text, tts_text, segment_files=None, cfg=None) -> dict`
- `audit_all_slides(slides_list, cfg=None, progress_cb=None) -> list[dict]`
- 内部按 `cfg["mode"]` 分发至 `_audit_native_audio()` 或 `_audit_asr_plus_llm()`。

### 4.2 引擎拆分 — `ppt2video_engine.py`
将原 `generate_video_task()` 拆为清晰的两段，原有 `run_generation()` 保持 100% 向后兼容：
1. **`prepare_audio_for_review(...)`**：
   - 执行阶段 1（PPT 导出）+ 阶段 2（全页 TTS，保留每页 `audio_i.wav` 与 `segment_timings`）；
   - 将图片、音频、任务全部参数（`video_mode`、`studio_bg`、`enable_subtitles`、`slide_pause`、`tts_speed`、`tts_style`、`dh_pages`、`pip_layout`、`dh_engine`、`gen_params` 等）持久化到 `static/outputs/review/<session_id>/review_state.json`；
   - 自动调用 `audio_reviewer.audit_all_slides()` 将 AI 质检报告写入 `review_state.json`；
   - 更新 SSE 进度 `done=True, redirect="/review/<session_id>"`。
2. **`regenerate_single_slide_audio(session_id, page_num, new_tts_text, tts_speed=None, tts_style=None)`**：
   - 仅对该页重跑 TTS，覆盖 `audio_<page_num>.wav` 并刷新该页 `segment_timings` 与音频时长；
   - 自动触发单页 `audit_slide_audio()` 更新该页 AI 质检结果并返回前端。
3. **`resume_from_review(session_id, updated_dh_pages=None)`**：
   - 读取 `review_state.json`，**直接复用已审定的图片与音频**（跳过 PPT 导出与 TTS）；
   - 执行阶段 3（HeyGen 数字人生成，仅勾选页）→ 阶段 4（渲染 + 换页停顿 + 硬字幕）→ 阶段 5（合并 + `recompose` 留档 + 写入 `video_assets`）。

### 4.3 后端路由 — `app.py`（及 `app_demo.py` 兼容）
1. `POST /`：读取 `review_audio_first`（`0/1`），为 `1` 时启动 `prepare_audio_for_review()` 后台线程，SSE 完成后前端跳转 `/review/<session_id>`。
2. `GET /review/<session_id>`：鉴权校验归属用户，渲染 `templates/review.html`（载入 `review_state.json`）。
3. `GET /static/review/<session_id>/<path:subpath>`：鉴权提供审听缩略图与每页音频流（支持 Range 拖动播放）。
4. `POST /api/review/<session_id>/regen_slide`：单页语音重合成 + 自动单页 AI 复检，返回新音频 URL、新时长与新质检结果。
5. `POST /api/review/<session_id>/audit`：支持手动重新触发全量或单页 AI 质检。
6. `POST /api/review/<session_id>/confirm`：用户确认无误后启动 `resume_from_review()`，沿用现有 `/api/progress/<session_id>` SSE 推送数字人与渲染进度，完成后跳转 `/preview/<output>`。

### 4.4 前端界面
1. **`templates/index.html`**：
   - 在提交按钮上方新增开关卡片：**「🎧 先审听语音，确认发音无误后再生成视频/数字人」**；
   - 联动逻辑：切换视频模式为 `presenter`（数字人讲解）时自动勾选，切换为 `studio` / `default` 时默认不勾选（用户随时可手动覆盖）。
2. **新建 `templates/review.html`**：
   - **顶部 AI 初审摘要条**：统计 `通过 / 疑似异常 / 错误` 页数，提供「全部页面 / 仅看异常页 / 仅看数字人页」一键筛选；
   - **逐页审听卡片**：左侧 PPT 缩略图 + 页码 + 数字人标记，右侧内嵌 `<audio controls>` + AI 问题列表（高亮原文与听写差异）+ 可编辑「语音朗读稿」+「✨ 采纳 AI 建议」与「↻ 仅重合成该页语音」按钮；
   - **底部吸底确认栏**：显示精确统计（如 `数字人出镜 4 页 · 实测音频 192.4 秒 · 预计费用 $7.14`）+「✅ 确认语音无误，开始生成视频/数字人」按钮与实时进度弹窗。

---

## 五、配置项设计（`config_local.example.py`）

```python
AUDIO_REVIEW_CONFIG = {
    "enabled": True,
    # "native_audio"（原生音频大模型，推荐） | "asr_llm"（本地 faster-whisper + gemma-4-moe）
    "mode": "native_audio",
    # 原生音频模型配置（OpenAI 兼容接口，支持 input_audio）
    "audio_llm_endpoint": "http://10.255.1.118:8000/v1",
    "audio_llm_model": "Qwen2.5-Omni-7B",
    # asr_llm 模式下的本地 Whisper 配置
    "whisper_model": "small",      # tiny | base | small | medium
    "whisper_device": "auto",      # cuda | cpu | auto
    "timeout": 90,
    "max_workers": 4,
}
```

---

## 六、测试验收清单与零影响上线

| 编号 | 测试项 | 预期结果 |
| :--- | :--- | :--- |
| **T1** | 首页开关默认状态 | 选「演播室/标准全屏」默认关闭；切「数字人讲解」自动开启，手动取消可一键直出 |
| **T2** | 阶段 1 零数字人扣费 | 开启先审听提交数字人任务，只跑 PPT 导出 + TTS + AI 初审，不调用 `9892` |
| **T3** | AI 初审报告准确度 | 故意植入漏字、`+` 号、多音字与错误邮箱，AI 准确标出异常页并给出可采纳建议 |
| **T4** | 单页修改重合成 | 修改第 10 页朗读稿并点击重合成，仅第 10 页重跑 TTS（< 15s），屏幕硬字幕仍保持原文 |
| **T5** | 精确费用计算 | 审听页底部展示的数字人时长与实际音频时长误差为 0，修改单页音频后实时重算 |
| **T6** | 确认出片复用音频 | 点击确认后跳过 TTS 阶段，直接复用审定音频完成数字人/渲染/硬字幕/停顿/合片 |
| **T7** | AI 不可用降级 | 模拟 `118` 服务断开，仍正常进入审听页供人工试听与确认出片，无报错中断 |
| **T8** | 非数字人模式审听 | 演播室/全屏模式手动勾选先审听，同样支持审听改词后再渲染出片 |

**零影响上线**：不改动数据库表结构，不重启 `9880–9885` 与 `9892`，沙箱跑通 T1–T8 后仅平滑重启 `5001–5004` Web 进程。
